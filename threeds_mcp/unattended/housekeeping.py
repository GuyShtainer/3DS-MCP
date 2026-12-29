"""When the keeper runs its two short jobs beside ``recover`` (UNATTENDED-PLAN 3.1, 4.2).

``maint disarm``: a server that was killed leaves its record in the console's lock file and may leave input or the debugger
switched on by the link. When the same record stands for ``IDLE_OFF_S``, with no play and nobody holding the lock, the job
switches off what the link switched on. While that is owed, an empty ``disarm-owed`` lies in the console's folder, so that a
keeper that starts anew still does it. ``maint unpark-check``: a parked console that no recovery try looks at gets one
read-only STATUS every ``PARK_LOOK_S``, so that a person's start of it ends the park by itself. Nothing here clears a latch, restarts or presses anything. All of it runs on the
keeper's main loop, after the recovery's look. With ``KeeperParts.start_job`` None nothing here does anything. Log lines
name the id, a code word and a count.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from threeds_mcp.config import DISARM_FAILED_FILE
from threeds_mcp.server.gate import module_update_latch
from threeds_mcp.server.machinelock import LOCK_FILE, MachineLock
from threeds_mcp.unattended import maint
from threeds_mcp.unattended.jobs import Job
from threeds_mcp.unattended.park import ParkRecord, note_boot_count, read_park, unpark_due
from threeds_mcp.unattended.recovery import without_our_restart

if TYPE_CHECKING:
    from threeds_mcp.guard import GuardEngine
    from threeds_mcp.unattended.keeper import Keeper

IDLE_OFF_S = 600.0  # a dead server's record that stood this long; all waits here are on the sleep clock
READ_S = 60.0  # how often a console's lock file is read
RETRY_S = 600.0  # after a ``disarm`` that did not get through
TRIES = 6
PARK_LOOK_S = 600.0  # between two looks at a parked console
BUSY_S = 60.0  # after a look that could not be made
OWED_FILE = "disarm-owed"  # in the console's folder while its timer is armed
_STARTS_END_IT = ("debugger_stopped", "boot_paused")  # no recovery try looks at these
_TRIED = ("console_silent", "app_open", "recover_failed")  # the recovery's tries end these on a console it serves


@dataclass
class _Console:
    """What is remembered of one console; in memory, but for ``armed``, which ``OWED_FILE`` keeps."""

    host: str = ""  # the console's all of this is about
    job: Job | None = None
    name: str = ""  # of the job that runs
    foreign: bool = False  # the job was started for another host
    read_due: float = 0.0  # the next read of the lock file
    record: bytes = b""  # the lock file at the last read
    keeper_job: bool = False  # a job of this keeper ran since that read
    armed: bool = False  # the timer runs
    owed: bool = False  # ``OWED_FILE`` is there, as far as this keeper knows
    since: float = 0.0  # and has run from here
    tries: int = 0  # ``disarm`` runs that did not get through
    park: tuple[str, float] | None = None  # (reason, since) of the park seen
    park_due: float = 0.0  # its next look
    asked_park: tuple[str, float] | None = None  # the park the running ``unpark-check`` was started for


class Housekeeping:
    """One per ``Keeper``; it outlives a step aside and a rebuild, and asks the keeper for its engine at every look."""

    def __init__(self, keeper: Keeper) -> None:
        self._keeper = keeper
        self._consoles: dict[str, _Console] = {}
        self._next_look = 0.0

    def look(self) -> None:
        """Every ``LATCH_LOOK_S``: take the line of each job that ended, and start a job where one is due."""
        from threeds_mcp.unattended.keeper import LATCH_LOOK_S  # late: the keeper imports this module

        engine = self._keeper.engine
        if self._keeper.parts.start_job is None or engine is None:
            return
        now = self._keeper.parts.sleep_clock()
        if now < self._next_look:
            return
        self._next_look = now + LATCH_LOOK_S
        for member in engine.all_engines():
            try:
                self._look_at(member, now)
            except OSError as exc:
                self._keeper._log_once(f"the housekeeping of {member.console_id} failed (error {exc.errno})")

    def _look_at(self, member: GuardEngine, now: float) -> None:
        ident = member.console_id
        folder = self._keeper.parts.folder(ident)
        state = self._consoles.get(ident)
        if state is None:  # the first look: a keeper before this one may still owe a switch-off
            owed = (folder / OWED_FILE).exists()
            state = self._consoles[ident] = _Console(host=member.host, armed=owed, owed=owed, since=now)
        if state.host != member.host:  # maybe another console behind the id: nothing remembered is about it, nor a job that runs
            # A switch-off still owed stays owed: the lock file may be empty by now, and ``disarm`` asks for the STATUS first.
            state = self._consoles[ident] = _Console(host=member.host, job=state.job, name=state.name,
                                                     foreign=state.job is not None, armed=state.owed, since=now,
                                                     owed=state.owed)  # fmt: skip
        if state.job is not None:
            state.keeper_job = True
            if state.job.running():
                return
            job, state.job = state.job, None
            foreign, state.foreign = state.foreign, False
            if not foreign:  # else the line is not about this console
                self._take(member, folder, state, job, now)
        if self._keeper.recovery.busy(ident):  # its child writes the lock file and empties it: neither says anything
            state.keeper_job = True
            return
        self._disarm(member, folder, state, now)
        if state.job is None:
            self._unpark_check(member, folder, state, now)
        self._keep_owed(folder, state)  # last: an ``OSError`` here costs nothing else and is tried again

    def _keep_owed(self, folder: Path, state: _Console) -> None:
        """Let ``OWED_FILE`` follow ``state.armed``. Raises ``OSError``."""
        if state.armed == state.owed:
            return
        if state.armed:
            (folder / OWED_FILE).touch(mode=0o600)
        else:
            (folder / OWED_FILE).unlink(missing_ok=True)
        state.owed = state.armed

    def _disarm(self, member: GuardEngine, folder: Path, state: _Console, now: float) -> None:
        """Read the lock file and start ``disarm`` when a dead server's record stood long enough."""
        if now < state.read_due:
            return
        state.read_due = now + READ_S
        record = _lock_bytes(folder)
        playing = bool(member.status()["ids"][member.console_id]["playing"])
        if record and record != state.record:  # a record that is new, or that a live server renewed
            state.armed, state.since, state.tries = True, now, 0
        elif not record and state.record and not state.keeper_job:  # a server ended and said so: it switched off itself
            state.armed = False
        state.record, state.keeper_job = record, False
        if (folder / DISARM_FAILED_FILE).exists():  # that server said it could not: the switch-off is still owed
            state.armed, state.since, state.tries = True, now, 0
            (folder / DISARM_FAILED_FILE).unlink(missing_ok=True)
        if playing:
            state.since = now
        if not state.armed:
            return
        if now < state.since + IDLE_OFF_S:
            state.read_due = min(state.read_due, state.since + IDLE_OFF_S)
            return
        if not MachineLock(folder).unheld():  # somebody holds it, also under a pid that looks dead
            state.since = now
            return
        if not self._may_start(member) or member.latch_state()[0]:  # a latched console belongs to the recovery
            return
        self._start(maint.DISARM, member.console_id, state)

    def _unpark_check(self, member: GuardEngine, folder: Path, state: _Console, now: float) -> None:
        """Start ``unpark-check`` for a park no recovery try looks at: at once, then every ``PARK_LOOK_S``."""
        record = read_park(folder)
        if record is None:
            state.park = None
            return
        if (record.reason, record.since) != state.park:
            state.park, state.park_due = (record.reason, record.since), now
        if now < state.park_due:
            return
        if record.reason == "module_update_open":  # the console's own ledger says it; no job
            state.park_due = now + PARK_LOOK_S
            if module_update_latch(folder) is None:
                self._keeper.recovery._unpark(folder, member.console_id, record)
            return
        if not self._looked_at(member, record):
            return
        if not self._may_start(member):
            state.park_due = now + BUSY_S
            return
        state.park_due = now + PARK_LOOK_S
        state.asked_park = state.park
        self._start(maint.UNPARK_CHECK, member.console_id, state)

    def _looked_at(self, member: GuardEngine, record: ParkRecord) -> bool:
        """True when this park is the job's to look at, and not a recovery try's or the latch's."""
        if record.reason in _STARTS_END_IT:
            return True
        if not member.latch_state()[0]:
            return record.reason == "console_silent"
        return record.reason in _TRIED and not self._keeper.recovery.serves(member.console_id)

    def _seen(self, ident: str, folder: Path, asked: tuple[str, float] | None, count: int) -> None:
        """The console answered with boot ``count``: end the park when that says a person was there, else remember the
        first count of a park that has none."""
        record = read_park(folder)
        if record is None or (record.reason, record.since) != asked:
            return
        if unpark_due(record, boot_count=without_our_restart(folder, record.reason, count)):
            self._keeper.recovery._unpark(folder, ident, record)
        elif record.boot_count is None:
            note_boot_count(folder, record, count)

    def _may_start(self, member: GuardEngine) -> bool:
        """True when a job may speak to the console now: reachable from here, and no rebuild is due."""
        engine = self._keeper.engine
        assert engine is not None and engine.rules is not None
        return not self._keeper.rebuild_due and not engine.rules.reachable(member.console_id, member.host)

    def _start(self, name: str, ident: str, state: _Console) -> None:
        parts = self._keeper.parts
        assert parts.start_job is not None
        try:
            process = parts.start_job(name, ident, None)
        except OSError as exc:
            self._keeper._log_once(f"{name} of {ident} could not be started (error {exc.errno})")
            return  # still due: the next read tries again
        state.name = name
        state.job = Job(process, parts.clock, parts.sleep_clock, job=name, console_id=ident)

    def _take(self, member: GuardEngine, folder: Path, state: _Console, job: Job, now: float) -> None:
        """What the line of an ended job means."""
        ident, line = member.console_id, job.line
        if state.name == maint.UNPARK_CHECK:
            if line is not None and line["outcome"] == maint.LOCK_HELD:  # no look was made
                state.park_due = now + BUSY_S
            elif line is not None and line["outcome"] == maint.SEEN and line["boot_count"] is not None:
                self._seen(ident, folder, state.asked_park, line["boot_count"])
            return
        # Not news: the record of a job that was cut off (it has no line), and the one that was there before a job that never
        # took the lock. Any other record there now is a server's, and is read as new.
        current = _lock_bytes(folder)
        state.record = current if line is None or current == state.record else b""
        outcome = None if line is None else line["outcome"]
        if outcome == maint.UNPROVEN:  # the job could not write the latch; the engine holds it and writes it again
            member.set_latch("keeper: DISARM could not be proven", cls="other")
            state.armed, state.tries = False, 0
            return
        if outcome in (maint.DONE, maint.NONE, maint.LATCHED):
            state.armed, state.tries = False, 0
            return
        if outcome == maint.LOCK_HELD:  # the holder may be a command that switches nothing off: ask again when it was idle as long
            state.since, state.tries = now, 0
            return
        # Again in ``RETRY_S``, though the file is empty now.
        state.since, state.tries = now + RETRY_S - IDLE_OFF_S, state.tries + 1
        state.read_due = now + READ_S
        if state.tries >= TRIES:
            state.armed, state.tries = False, 0
            self._keeper._log_once(f"disarm of {ident} did not get through {TRIES} times; no more tries")

    def terminate_all(self) -> None:
        """Send every child the signal to end and do not wait; no result of them is used from now on."""
        for state in self._consoles.values():
            if state.job is not None:
                state.job.terminate()

    def end_all(self) -> None:
        """End every child and forget it. They are waited for side by side, so all take as long as one."""
        running = [state.job for state in self._consoles.values() if state.job is not None]
        for job in running:
            job.terminate()
        waits = [threading.Thread(target=job.end, name="maint-end") for job in running]
        for wait in waits:
            wait.start()
        for wait in waits:
            wait.join()
        for state in self._consoles.values():
            state.job = None


def _lock_bytes(folder: Path) -> bytes:
    """The console's lock file as it is now; ``b""`` when there is none. Raises ``OSError``."""
    try:
        return (folder / LOCK_FILE).read_bytes()
    except FileNotFoundError:
        return b""
