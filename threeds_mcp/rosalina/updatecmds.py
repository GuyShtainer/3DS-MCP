"""``3ds-mcp rosalina update --record-running`` and ``--clear-stop`` (AUTO-UPDATE-PLAN 6.3 "Ledger and state", AU4b).

Both change the update ledger (``ledger.py``) and neither sends anything that changes a console: ``--record-running`` makes one STATUS
read, ``--clear-stop`` reads no console. Both want a person at a Terminal who types the build's first 8 SHA digits (or ``clear``);
there is no ``--yes`` and no environment switch. What that check is worth: it stops accidents, not an agent that sets out to pass it
(a pseudo-terminal satisfies it, and the ledger is a plain file of the same user). It is not a lock. The real lock is the auto-update
switch on the console, off by default and turned on only by a real press on its MCP page.

Both take the machine lock of the console's own state folder. Exit codes: 0 done, 2 refused or not a Terminal or the lock is held
(nothing was changed), 1 the console could not be read.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp import config
from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import TrialState
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina import install
from threeds_mcp.rosalina.guards import frozen_key_ok
from threeds_mcp.rosalina.ledger import BuildRow, LedgerError, LedgerStore
from threeds_mcp.server.machinelock import MachineLock

NO_TERMINAL = "needs a person at a Terminal; nothing was changed."
HELD = "another session holds the console; ask it to run n3ds_release. Nothing was changed."


def _locked(console_id: str) -> tuple[MachineLock | None, str | None]:
    """The console's own machine lock, taken; or None and the sentence to print when someone holds it."""
    lock = MachineLock(config.console_state_dir(console_id))
    holder = lock.acquire()
    return (None, HELD) if holder is not None else (lock, None)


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
    key = str((build.manifest or {}).get("frozen_key", "")).lower()
    if not build.build_number or not frozen_key_ok(key):
        print(f"{name}: this build carries no build number or no usable frozen key; build it again. Nothing was changed.", file=err)
        return 2
    store = LedgerStore(config.console_state_dir(cid))
    try:
        store.read()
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
        store.add_running(row)
    except (LedgerError, OSError) as exc:
        print(f"{name}: the record could not be written ({exc.__class__.__name__}). Nothing was changed.", file=err)
        return 2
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
