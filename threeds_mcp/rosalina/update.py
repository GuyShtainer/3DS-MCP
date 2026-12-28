"""`3ds-mcp rosalina update`: stage a new module build on the console over the link (PLAN 6.4, SELF_UPDATE).

Human-only (never an agent tool). The console stores the file as ``rosalina.cxi.new``, reads it back from its SD card and
checks it, and renames nothing: a person presses A on the console's MCP page to use it from the next boot, or X to discard
it. An `o` id (an Old console) is refused before anything is read or sent, and the `old` set is refused for every other id
(`install.self_update_problem`, `install.set_family_problem`). This command prints the same eight hex digits the page shows
(the first four bytes of the SHA-256) so the person can see that the page offers the file just sent. Exit code: 0 staged and offered, 1 the console did not stage it or the outcome is unknown,
2 a local problem (nothing was sent). The key is never printed.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp.config import ONE_CONSOLE_ID, state_dir
from threeds_mcp.guardapp import words
from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina import install
from threeds_mcp.server import latchfiles
from threeds_mcp.server.consolehold import TerminalClosed, console_hold, signals_held, stop_signals_raise
from threeds_mcp.server.machinelock import MachineLock

TRIAL_TEXT = ("a module update is still being tried on the console; nothing was replaced. Wait for it to end, or open the MCP "
              "page: A keeps this module, X goes back.")
BUSY_TEXT = "the console is busy with another job; an update staged earlier is unchanged; try again."


def run_update(
    out: TextIO,
    err: TextIO,
    *,
    target: link.LinkTarget | None,
    build_dir: Path | None = None,
    set_name: str | None = None,
    link_factory: Callable[[link.LinkTarget], link.Link] = link.Link,
    latch_dir: Path | None = None,
    console_id: str | None = None,
    held_lock: MachineLock | None = None,
) -> int:
    """Check the build file on this Mac, send it as SELF_UPDATE and report. ``latch_dir`` and ``console_id`` are the console's own
    state folder and id (``--console``); None is today's single state folder and ``n1``. The console's machine lock is taken for the
    whole run and nothing is sent at a set latch or a console held elsewhere (exit 2). A caller that already holds the lock passes it as
    ``held_lock``: a second lock in the same process would refuse its own caller."""
    cid = console_id or ONE_CONSOLE_ID
    by_card = install.self_update_problem(cid)
    if by_card:
        print(f"3ds-mcp rosalina update: {by_card}; nothing was sent.", file=err)
        return 2
    if target is None:
        print("3ds-mcp rosalina update: no link key is stored; pair first (`3ds-mcp pair`), or use `rosalina install`.", file=err)
        return 2
    try:
        build = install.load_build(build_dir or install.DEFAULT_BUILD_DIR, False, set_name)
    except install.InstallError as exc:
        print(f"3ds-mcp rosalina update: {exc}; nothing was sent.", file=err)
        return 2
    wrong = install.set_family_problem(cid, install.manifest_set(build.manifest or {}))
    if wrong:
        print(f"3ds-mcp rosalina update: {wrong}; nothing was sent.", file=err)
        return 2
    short = build.sha256[:8]
    number = build.build_number  # from MANIFEST-release.json; the console only shows it (the SHA binds the file)
    label = f"mcp-{number}" if number else "this build"
    with console_hold(latch_dir or state_dir(), held_lock) as refusal:
        if refusal is not None:
            print(f"3ds-mcp rosalina update: {refusal}", file=err)
            if "locked after" in refusal:
                print("3ds-mcp rosalina update: `3ds-mcp rosalina update --settle` works while it is locked and tells what the "
                      "console has.", file=err)
            return 2
        with stop_signals_raise():
            return _stage(out, err, target, build, label, short, number, link_factory, latch_dir, console_id)


def _stage(out, err, target, build, label, short, number, link_factory, latch_dir, console_id) -> int:
    """Send the build and report; the caller holds the console's lock."""
    try:
        with link_factory(target) as lk:
            ops = FsOps(lk)
            _before(err, ops.status())
            settled = ops.self_update(build.data, number)
            after = ops.status() if settled.kind is ResultKind.OK else None
    except KeyboardInterrupt as exc:  # the human cut the settle short; the request may have gone out, so latch (safe side)
        what = "a closed Terminal or a stop signal" if isinstance(exc, TerminalClosed) else "Ctrl-C"
        return _unknown(err, "interrupted", f"the run was interrupted ({what}) while the answer was awaited.", latch_dir, console_id)
    if settled.kind is ResultKind.OK:
        if not _offered(err, after, build.sha256):
            return 1
        print(f"staged: {label}, sha {short}. The console read the file back from its card and checked it; nothing is "
              f"renamed yet. On the console's MCP page press A to use it from the next boot, or X to discard it. The page "
              f"must show \"Update ready: ... sha {short}\". Press A on the MCP page before the console restarts: a reboot "
              f"(power, n3ds_reboot, or closing System Settings) deletes the staged file. Shut the Rosalina menu before "
              f"staging.", file=out)
        return 0
    if settled.kind is ResultKind.REFUSED:
        print(f"3ds-mcp rosalina update: refused ({settled.code}); nothing was sent: {settled.message}", file=err)
        return 2
    if settled.kind is ResultKind.FAILED and settled.code == "low_memory":
        print(f"3ds-mcp rosalina update: the console had no work arena ({settled.code}): shut the Rosalina menu (no arena is "
              f"taken while it is open) and run again. An update staged earlier is unchanged.", file=err)
        return 1
    if settled.kind is ResultKind.FAILED and settled.code == "trial":
        print(f"3ds-mcp rosalina update: {TRIAL_TEXT}", file=err)
        return 1
    if settled.kind is ResultKind.FAILED and settled.code == "busy":
        print(f"3ds-mcp rosalina update: {BUSY_TEXT}", file=err)
        return 1
    if settled.kind is ResultKind.FAILED:
        # the console deletes the staged file only for a module it refused (bad_module) and for an upload that was cut
        deleted = " The staged file is deleted; the installed module is unchanged." if _stage_deleted(settled) else ""
        print(f"3ds-mcp rosalina update: the console did not stage it ({settled.code}): {settled.message}{deleted}", file=err)
        return 1
    return _unknown(err, settled.code, settled.message, latch_dir, console_id)


def _stage_deleted(settled) -> bool:
    """True when the console removed the half or refused file: a ``bad_module`` answer, or an upload that was cut (settled by a
    question about the op, not by an ERR reply). Any other ERR reply leaves an earlier stage as it was."""
    return settled.code == "bad_module" or settled.proof != "console_reply"


def _before(err: TextIO, settled) -> None:
    """The console's state before staging: warn when an app runs (never its title id) and name the boot."""
    status = settled.value if settled.kind is ResultKind.OK else None
    if status is None:
        return
    if status.running_title:  # read and not zero; the id is never printed (privacy)
        print("3ds-mcp rosalina update: An app is running. Close it first: closing System Settings restarts the console, "
              "and any restart deletes a staged update.", file=err)
    print(f"3ds-mcp rosalina update: the console is at boot {status.boot_count}.", file=err)


def _offered(err: TextIO, settled, sha256: str) -> bool:
    """After an OK: True when the console offers the file just sent (or the offer could not be re-read: said, not UNKNOWN)."""
    status = settled.value if settled is not None and settled.kind is ResultKind.OK else None
    if status is None:
        print("3ds-mcp rosalina update: the offer was not re-checked (the status read after the stage failed); the stage "
              "itself was confirmed. Look at the MCP page.", file=err)
        return True
    if status.staged_update is True and status.staged_sha4 == bytes.fromhex(sha256[:8]):
        return True
    print("3ds-mcp rosalina update: the console answered OK but does not offer the file now (STATUS 113/114). Stage it "
          "again, and look at the MCP page.", file=err)
    return False


def _unknown(err: TextIO, code: str, message: str, latch_dir: Path | None = None, console_id: str | None = None) -> int:
    try:  # N10: an UNKNOWN latches the server too; the guard loads this record at its start
        with signals_held():
            latchfiles.write_pending(f"rosalina update: {code}", latch_dir or state_dir(), console_id=console_id or ONE_CONSOLE_ID)
        latched = f"the server is latched: after the check, {words.UNLOCK}."
    except OSError as exc:
        latched = f"the latch record could not be written ({exc.__class__.__name__}); latch the server by hand."
    with contextlib.suppress(OSError):  # a closed Terminal: the latch is already written
        print(f"3ds-mcp rosalina update: UNKNOWN ({code}): {message} Look at the console's MCP page: it shows \"Update ready\" "
              f"only for a file that passed its read-back. {latched}", file=err)
    return 1
