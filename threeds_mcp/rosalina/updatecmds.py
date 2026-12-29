"""``3ds-mcp rosalina update --record-running``, ``--clear-stop`` (AUTO-UPDATE-PLAN 6.3 "Ledger and state", AU4b) and ``--settle`` (AU4c).

``--record-running`` and ``--clear-stop`` change the update ledger (``ledger.py``) and neither sends anything that changes a console:
``--record-running`` makes one STATUS read, ``--clear-stop`` reads no console. Both want a person at a Terminal who types the build's first 8 SHA digits (or ``clear``);
there is no ``--yes`` and no environment switch. What that check is worth: it stops accidents, not an agent that sets out to pass it
(a pseudo-terminal satisfies it, and the ledger is a plain file of the same user). It is not a lock. The real lock is the auto-update
switch on the console, off by default and turned on only by a real press on its MCP page.

``--settle`` (AU4c, plan 8.2) needs no typing: it sends STATUS and at most one file read, says where the open update ended and settles
the ledger (``autoupdate.end_of`` holds the words). It works while the UNKNOWN latch is set and never clears it; every UNKNOWN end of it writes the latch (the rule has no exception).

``--apply`` (AU4c2, plan 4.7) runs the whole update (``autoupdate.run_flow``) after a person at a Terminal typed the new build's first 8
SHA digits. The same caveat holds: this check stops accidents, not an agent; the lock is the auto-update switch on the console. It
refuses (exit 2, nothing sent) without a Terminal, while the UNKNOWN latch is set, and while another process holds the console's lock.
``--apply`` refuses an `o` id (an Old console takes a new build by card only) and the `old` set for any other id;
``--record-running`` refuses a set that does not fit the id (``install.set_family_problem``).
Exit codes of ``--apply``: 0 updated (a fresh read says the new module runs), 1 failed or unknown, 2 refused before any frame that
changes the console went out.

``--apply`` takes only a build the approved list names by its full SHA-256 (``approved.py``). ``--settle`` needs a Terminal too.
A chat's update is ``chatupdate.py``; it uses ``default_link_factory`` here and settles nothing.

All three take the machine lock of the console's own state folder. Exit codes: 0 done (``--settle``: the new module runs, or nothing is
open), 1 the console could not be read (``--settle``: any other end), 2 refused or not a Terminal or the lock is held (nothing was
changed).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp import config
from threeds_mcp.guardapp import words
from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import Status, TrialState
from threeds_mcp.link.fsops import FsOps, settle_by_stat
from threeds_mcp.rosalina import approved, autoupdate, install
from threeds_mcp.rosalina.guards import frozen_complete, frozen_key_ok
from threeds_mcp.rosalina.ledger import BuildRow, Ledger, LedgerError, LedgerStore, OpenRow
from threeds_mcp.server import latchfiles
from threeds_mcp.server.consolehold import stop_signals_raise
from threeds_mcp.server.machinelock import MachineLock

NO_TERMINAL = "needs a person at a Terminal; nothing was changed."
HELD = "another session holds the console; ask it to run n3ds_release. Nothing was changed."


def _locked(console_id: str) -> tuple[MachineLock | None, str | None]:
    """The console's own machine lock, taken; or None and the sentence to print when someone holds it."""
    lock = MachineLock(config.console_state_dir(console_id))
    holder = lock.acquire()
    return (None, HELD) if holder is not None else (lock, None)


def recorded(console_id: str, sha256: str) -> bool:
    """True when this Mac's ledger already says this very file runs there, with no update open."""
    try:
        ledger = LedgerStore(config.console_state_dir(console_id)).read()
    except LedgerError:
        return False  # the record run itself says what is wrong with the file
    return ledger.open is None and ledger.running is not None and ledger.running.sha256 == sha256


def run_record_running(
    out: TextIO,
    err: TextIO,
    *,
    target: link.LinkTarget | None,
    set_name: str | None,
    build_dir: Path | None = None,
    console_id: str | None = None,
    ask: Callable[[str], str] = input,
    is_tty: bool = False,
    link_factory: Callable[[link.LinkTarget], link.Link] = link.Link,
    now: Callable[[], float] = time.time,
) -> int:
    """Check that the console runs the named build, then (after the person types its first 8 SHA digits) put its row, with its frozen
    key, on the ledger. Exit 0 written; 2 nothing changed (no Terminal, lock held, build unusable, the console does not run it)."""
    name = "3ds-mcp rosalina update --record-running"
    cid = console_id or config.ONE_CONSOLE_ID
    if set_name is None:
        print(f"{name}: --set NAME is needed (the set the console runs). Nothing was changed.", file=err)
        return 2
    if not is_tty:
        print(f"{name}: {NO_TERMINAL}", file=err)
        return 2
    if target is None:
        print(f"{name}: no link key is stored; pair first (`3ds-mcp pair`). Nothing was changed.", file=err)
        return 2
    lock, held = _locked(cid)
    if lock is None:
        print(f"{name}: {held}", file=err)
        return 2
    try:
        return _record_running(out, err, name, target, set_name, build_dir, cid, ask, link_factory, now)
    finally:
        lock.release()


def _record_running(out, err, name, target, set_name, build_dir, cid, ask, link_factory, now) -> int:
    try:
        build = install.load_build(build_dir or install.DEFAULT_BUILD_DIR, False, set_name)
    except install.InstallError as exc:
        print(f"{name}: {exc}. Nothing was changed.", file=err)
        return 2
    wrong = install.set_family_problem(cid, install.manifest_set(build.manifest or {}))
    if wrong:
        print(f"{name}: {wrong}. Nothing was changed.", file=err)
        return 2
    key = str((build.manifest or {}).get("frozen_key", "")).lower()
    if not build.build_number or not frozen_key_ok(key):
        print(f"{name}: this build carries no build number or no usable frozen key; build it again. Nothing was changed.", file=err)
        return 2
    if not frozen_complete(build.manifest):
        print(f"{name}: this build's frozen key is incomplete (a frozen file is missing); build it again. Nothing was changed.", file=err)
        return 2
    store = LedgerStore(config.console_state_dir(cid))
    try:
        before = store.read()
    except LedgerError as exc:
        print(f"{name}: {exc}. Nothing was changed.", file=err)
        return 2
    with link_factory(target) as lk:
        read = FsOps(lk).status()
    if read.kind is not ResultKind.OK:
        print(f"{name}: the console's state could not be read ({read.code}); try again. Nothing was changed.", file=err)
        return 1
    status = read.value
    sha4 = bytes.fromhex(build.sha256[:8])
    if status.trial_state != TrialState.NONE or status.running_sha4 != sha4 or status.build != build.build_number:
        print(f"{name}: the console does not run this build (or cannot say which it runs, or a trial is open); nothing was changed.",
              file=err)
        return 2
    typed = ask(f"The console runs build {build.build_number} ({set_name}), sha {build.sha256[:8]}. To record its frozen key on this Mac "
                f"type those 8 digits: ").strip().lower()
    if typed != build.sha256[:8]:
        print(f"{name}: the digits were not typed exactly; nothing was changed.", file=err)
        return 2
    row = BuildRow(build.build_number, build.sha256, key, set_name, now())
    try:
        store.add_running(row, now())
    except (LedgerError, OSError) as exc:
        print(f"{name}: the record could not be written ({exc.__class__.__name__}). Nothing was changed.", file=err)
        return 2
    if before.open is not None:  # the read above and the write are two steps: the file may have changed between them, so say what we saw
        print(f"the open update to build {before.open.new.build} was closed.", file=out)
    print(f"recorded: build {row.build} ({set_name}), sha {build.sha256[:8]}, as the build this Mac knows runs, with its frozen key. "
          f"This is a check against slips, not a lock: the lock is the auto-update switch on the console's MCP page.", file=out)
    return 0


def run_clear_stop(
    out: TextIO,
    err: TextIO,
    *,
    console_id: str | None = None,
    ask: Callable[[str], str] = input,
    is_tty: bool = False,
) -> int:
    """Show why updates are stopped and clear the flag after the person types ``clear``. Reads no console. Exit 0 cleared (or no flag
    was set), 2 nothing changed."""
    name = "3ds-mcp rosalina update --clear-stop"
    cid = console_id or config.ONE_CONSOLE_ID
    if not is_tty:
        print(f"{name}: {NO_TERMINAL}", file=err)
        return 2
    lock, held = _locked(cid)
    if lock is None:
        print(f"{name}: {held}", file=err)
        return 2
    try:
        store = LedgerStore(config.console_state_dir(cid))
        try:
            stop = store.read().stop
        except LedgerError as exc:
            print(f"{name}: {exc}. Nothing was changed.", file=err)
            return 2
        if stop is None:
            print("no stop flag is set; nothing to clear.", file=out)
            return 0
        print(f"updates are stopped: {stop.reason}. Look at the console first. This asks a person; it is not a lock "
              f"(the lock is the auto-update switch on the console).", file=out)
        if ask("Type clear to let updates run again: ").strip().lower() != "clear":
            print(f"{name}: not cleared; the flag is kept.", file=err)
            return 2
        try:
            store.clear_stop()
        except (LedgerError, OSError) as exc:
            print(f"{name}: the record could not be written ({exc.__class__.__name__}). Nothing was changed.", file=err)
            return 2
        print("cleared: updates may run again.", file=out)
        return 0
    finally:
        lock.release()


def _write_end(store: LedgerStore, end: autoupdate.End, open_row: OpenRow, now: float) -> None:
    """Put the ledger change an end asks for on disk (``LedgerError`` or ``OSError`` when it cannot be)."""
    autoupdate.write_end(store, end, open_row, now)


def _no_open_text(status: Status | None, ledger: Ledger) -> str:
    if status is None or status.trial_state is None:
        text = "no update is open on this Mac; the console's update state could not be read."
    else:
        text = f"no update is open on this Mac. The console runs build {status.build}; its update state is {TrialState(status.trial_state).name}."
    if ledger.stop is not None:
        text += f" Updates are stopped: {ledger.stop.reason}. `--clear-stop` lets them run again."
    return text


def run_settle(
    out: TextIO,
    err: TextIO,
    *,
    target: link.LinkTarget | None,
    console_id: str | None = None,
    is_tty: bool = False,
    link_factory: Callable[[link.LinkTarget], link.Link] = link.Link,
    now: Callable[[], float] = time.time,
) -> int:
    """Read the console's STATUS (and, when the cause needs it, the update-result file), say where the open update ended and settle the
    ledger. Exit 0 when the new module runs and is kept, or when no update is open; 1 for every other end and when STATUS cannot be read;
    2 when nothing was read or changed (no Terminal, no link key, lock held, damaged ledger). A pending trial is not settled: it has
    no outcome yet. A chat never settles: the keeper's check or a person here does."""
    name = "3ds-mcp rosalina update --settle"
    cid = console_id or config.ONE_CONSOLE_ID
    if not is_tty:
        print(f"{name}: {NO_TERMINAL}", file=err)
        return 2
    if target is None:
        print(f"{name}: no link key is stored; pair first (`3ds-mcp pair`). Nothing was changed.", file=err)
        return 2
    lock, held = _locked(cid)
    if lock is None:
        print(f"{name}: {held}", file=err)
        return 2
    try:
        return _settle(out, err, name, target, cid, link_factory, now)
    finally:
        lock.release()


def _view_and_digit(fs: FsOps, status: Status | None, open_row: OpenRow) -> tuple[autoupdate.View, int | None]:
    """The view of ``status``, and the result file's digit when ``old_runs_cause`` needs it (a failed read is "no digit", never UNKNOWN)."""
    if status is None:
        return autoupdate.View.SILENT, None
    view = autoupdate.classify(status, open_row)
    return view, autoupdate.result_digit_for(fs, status, view, open_row)


def _latch_unknown(err: TextIO, name: str, end: autoupdate.End, cid: str) -> None:
    """Every UNKNOWN end writes the console's latch (plan 8.2, rules.md); ``--settle`` never clears one. It says how a person does."""
    try:
        latchfiles.write_pending(f"rosalina update --settle: {end.code}", config.console_state_dir(cid), console_id=cid)
    except OSError as exc:
        print(f"{name}: the latch record could not be written ({exc.__class__.__name__}); latch the server by hand.", file=err)
        return
    print("the server is latched. After a later `--settle` gives a clear end, clear it: "
          f"click {words.UNLOCK_BUTTON}, or run `3ds-mcp guard` and press c.", file=err)


def read_open_end(lk: link.Link, open_row: OpenRow | None) -> tuple[Status | None, autoupdate.End | None]:
    """The reading half of ``--settle``, shared with the keeper's check of a dead update: one STATUS and, when the cause needs
    it, the update-result file and one stat. Returns the STATUS (None: not read) and where the open update ended (None: no
    update is open). It changes nothing, on the console or on this Mac."""
    fs = FsOps(lk)
    read = fs.status()
    status = read.value if read.kind is ResultKind.OK else None
    if open_row is None:
        return status, None
    unsettled = False
    view, file_digit = _view_and_digit(fs, status, open_row)
    if view is autoupdate.View.OLD_RUNS and autoupdate.old_runs_cause(status, file_digit, open_row) == autoupdate.NOT_APPLIED:
        # one STATUS is not enough: an apply still queued on the console would be called harmless (m1)
        status = settle_by_stat(lk)
        unsettled = status is None
        if not unsettled:
            view, file_digit = _view_and_digit(fs, status, open_row)
    return status, autoupdate.end_of(autoupdate.View.UNSETTLED if unsettled else view, status, file_digit, open_row)


def _settle(out, err, name, target, cid, link_factory, now) -> int:
    store = LedgerStore(config.console_state_dir(cid))
    try:
        ledger = store.read()
    except LedgerError as exc:
        print(f"{name}: {exc}. Nothing was changed.", file=err)
        return 2
    open_row = ledger.open
    with link_factory(target) as lk:
        status, end = read_open_end(lk, open_row)
    if open_row is None or end is None:
        print(_no_open_text(status, ledger), file=out)
        return 0 if status is not None else 1
    print(f"{end.kind.value} {end.code}: {end.text}", file=out if end.kind is ResultKind.OK else err)
    if end.kind is ResultKind.UNKNOWN:
        _latch_unknown(err, name, end, cid)
    try:
        _write_end(store, end, open_row, now())
    except (LedgerError, OSError) as exc:
        print(f"{name}: what the console did is said above, but the record on this Mac could not be written "
              f"({exc.__class__.__name__}); run --settle again.", file=err)
        return 1
    return 0 if end.kind is ResultKind.OK else 1


def default_link_factory(target: link.LinkTarget) -> link.Link:
    """A link with the real neutral step (the restart and the input disarm need it)."""
    from threeds_mcp.link.neutral import udp_neutral_step

    return link.Link(target, neutral_step=udp_neutral_step(target.host))


def run_apply(
    out: TextIO,
    err: TextIO,
    *,
    target: link.LinkTarget | None,
    set_name: str | None,
    build_dir: Path | None = None,
    console_id: str | None = None,
    sitting: bool = False,
    no_commit: bool = False,
    ask: Callable[[str], str] = input,
    is_tty: bool = False,
    link_factory: Callable[[link.LinkTarget], link.Link] = default_link_factory,
    now: Callable[[], float] = time.time,
) -> int:
    """Run one module update to the end. Exit 0 updated; 1 failed or unknown (the words say which, and what to do); 2 nothing was sent."""
    name = "3ds-mcp rosalina update --apply"
    cid = console_id or config.ONE_CONSOLE_ID
    by_card = install.self_update_problem(cid)
    if by_card:
        print(f"{name}: {by_card}. Nothing was sent.", file=err)
        return 2
    if no_commit and not sitting:
        print(f"{name}: --no-commit is only for --sitting. Nothing was sent.", file=err)
        return 2
    if not is_tty:
        print(f"{name}: needs a person at a Terminal; nothing was sent.", file=err)
        return 2
    if target is None:
        print(f"{name}: no link key is stored; pair first (`3ds-mcp pair`). Nothing was sent.", file=err)
        return 2
    lock, held = _locked(cid)
    if lock is None:
        print(f"{name}: {held.replace('Nothing was changed.', 'Nothing was sent.')}", file=err)
        return 2
    try:
        latch = latchfiles.read_latch(config.console_state_dir(cid))  # under the lock: a run that just ended has written its own
        if latch is not None:
            print(f"{name}: a past update or restart ended without a known result ({latch}). Check the console, then use "
                  f"`3ds-mcp rosalina update --settle` and clear the latch (click {words.UNLOCK_BUTTON}, or `3ds-mcp guard`, then c). Nothing was sent.", file=err)
            return 2
        with stop_signals_raise():  # a closed Terminal ends like Ctrl-C: UNKNOWN, latch, the update record kept
            return _apply(out, err, name, target, set_name, build_dir, cid, sitting, no_commit, ask, link_factory, now)
    finally:
        lock.release()


def _apply(out, err, name, target, set_name, build_dir, cid, sitting, no_commit, ask, link_factory, now) -> int:
    try:
        build = install.load_build(build_dir or install.DEFAULT_BUILD_DIR, False, set_name)
    except install.InstallError as exc:
        print(f"{name}: {exc}. Nothing was sent.", file=err)
        return 2
    wrong = install.set_family_problem(cid, install.manifest_set(build.manifest or {}))
    if wrong:
        print(f"{name}: {wrong}. Nothing was sent.", file=err)
        return 2
    try:
        listed = approved.by_sha(build.sha256)
    except approved.ApprovedError as exc:
        print(f"{name}: {exc}. Nothing was sent.", file=err)
        return 2
    if listed is None or listed.build != build.build_number:
        print(f"{name}: this build is not on the list of approved builds ({approved.APPROVED_FILE.name}). Nothing was sent.", file=err)
        return 2
    store = LedgerStore(config.console_state_dir(cid))

    def confirm(old: BuildRow, new: BuildRow) -> bool:
        print(f"console {cid}: update the module from build {old.build} ({old.set}) to build {new.build} ({new.set}).\n"
              f"If the check fails the console goes back by itself.\n"
              f"Close any app first; lid open, on the charger, and leave the console alone until this ends.", file=out)
        typed = ask(f"To go on type the new build's first 8 SHA digits ({new.sha256[:8]}): ").strip().lower()
        if typed != new.sha256[:8].lower():
            print(f"{name}: the digits were not typed exactly; nothing was sent.", file=err)
            return False
        return True

    with link_factory(target) as lk:
        outcome = autoupdate.run_flow(lk, build, store, sitting=sitting, no_commit=no_commit, confirm=confirm,
                                      say=lambda text: print(text, file=out), now=now, console_id=cid)
    with contextlib.suppress(OSError):  # a closed Terminal: the run is over and its latch, when due, is written
        if outcome.kind is ResultKind.OK:
            print(outcome.text, file=out)
        else:
            print(f"{name}: {outcome.code}: {outcome.text}", file=err)
    if outcome.kind is ResultKind.OK:
        return 0
    return 2 if outcome.kind is ResultKind.REFUSED else 1
