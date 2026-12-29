"""The keeper's side of a recovery: when to start ``maint recover``, what its line means, and the clear (UNATTENDED-PLAN 3.7,
4.1 to 4.3).

The job looks; this module decides, parks and clears. A latch is cleared only through ``GuardEngine.clear_checked``, under
``latch.mode = "recover"``, for a line whose every check passed, and ``clear_checked`` writes the evidence first. No tool and
no socket op reaches this code. All of it runs on the keeper's main loop. With ``KeeperParts.start_job`` None nothing here
does anything. Log lines name the id, a code word and a count.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from threeds_mcp.run.unknowns import LedgerError, UnknownLedger
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, needs_person, read_entries
from threeds_mcp.server.latchlog import HistoryUnreadable, read_history
from threeds_mcp.unattended import maint
from threeds_mcp.unattended.freeze import read_note
from threeds_mcp.unattended.jobs import Job
from threeds_mcp.unattended.park import ParkRecord, clear_park, read_park, unpark_due, write_park
from threeds_mcp.unattended.policy import Policy, PolicyError, allows, covers
from threeds_mcp.unattended.recover import RESTARTING
from threeds_mcp.unattended.restartbound import last_counted

if TYPE_CHECKING:
    from threeds_mcp.guard import GuardEngine
    from threeds_mcp.unattended.keeper import Keeper, _WatchedSend

JOB = "recover"
RETRY_S = 600.0  # after a failed try; all waits here are on the sleep clock
LOCK_HELD_S = 60.0
NEUTRAL_WAIT_S = 3.0  # how long the job waits for a neutral packet to leave
FRESH_S = 60.0  # an older pass is not acted on
HELD_BACK_S = 3600.0  # this long without the console being reachable from here and the owner hears
FAILED_TRIES = 6
_TRY_UNDER = ("latched_wait", "recover_failed", "app_open", "console_silent")  # other parks wait for hands
_ENDED_BY_COUNT = ("console_silent", "app_open", "recover_failed")
_EVIDENCE = ("classes", "checks", "started", "ended", "ledger_ids")
# What a try shows when the neutral of this Mac did not leave: it ends before anything is asked of the console.
_NOTHING_LEFT = {("neutral", "no"), ("restart", "not sent"), ("title", "not read"), ("file", "not read")}
_CODE_WORD = re.compile(r"[A-Za-z_]{1,40}")  # only such a word of a job's line is logged


def _in_words(line: dict[str, Any] | None) -> str:
    """A failed try for the log: the outcome and the reason of its line, each only when it is a code word; for no line,
    ``no line``."""
    if line is None:
        return "no line"
    words = (line["outcome"], line.get("reason"))
    return " ".join(word for word in words if isinstance(word, str) and _CODE_WORD.fullmatch(word))


def _park_after(line: dict[str, Any] | None) -> str:
    """The park after too many failed tries, from the last one's line. ``recover_failed`` tells the owner to turn the console
    off and on, so it is given only where that can help."""
    checks = [] if line is None else [check for check in line["checks"] if isinstance(check, dict)]
    bad = [check for check in checks if check.get("ok") is not True]
    values = {(str(check.get("name")), str(check.get("value"))) for check in bad}
    if ("neutral", "no") in values and values <= _NOTHING_LEFT:
        return "console_silent"  # the Mac's own packets failed, so nothing was asked of the console: it may be frozen
    # Each of these waits for a person who looks: a class that no restart serves; a part of a write that was read after the
    # restart and is not good; no restart was tried; every check passed and the clear itself failed.
    other = any(check.get("class") not in RESTARTING for check in bad)
    torn = any(check.get("name") in ("title", "file") and check.get("value") != "not read" for check in bad)
    tried = any(check.get("name") == "restart" and check.get("value") not in ("not sent", "none") for check in checks)
    passed = line is not None and line["outcome"] == maint.PASS
    return "latched_wait" if other or torn or not tried or passed else "recover_failed"


@dataclass
class _Console:
    """What the recovery remembers of one console; in memory only."""

    job: Job | None = None
    host: str = ""  # the console's all of this is about
    foreign: bool = False  # the job was started for another host
    due: float = 0.0  # no new try before this
    fails: int = 0  # failed tries in a row
    person: frozenset[str] | None = None  # the serials a job answered ``needs_person`` for
    held_since: float | None = None  # not reachable from here since
    busy_since: float | None = None  # every job since then answered ``lock_held``
    asked: tuple[float, _WatchedSend] | None = None  # when neutral was asked for, and of which sender


class Recovery:
    """One per ``Keeper``; it outlives a step aside and a rebuild, and asks the keeper for its engine at every look."""

    def __init__(self, keeper: Keeper) -> None:
        self._keeper = keeper
        self._consoles: dict[str, _Console] = {}
        self._next_look = 0.0

    def serves(self, ident: str) -> bool:
        """True when a latch of ``ident`` is this module's to decide: there is a way to start a job, and the installed policy
        loads, says ``recover``, covers the console, gives full control of it and allows at least one clear a day."""
        return self._policy(ident) is not None

    def _policy(self, ident: str) -> Policy | None:
        """The installed policy, read now, when it lets the recovery serve ``ident``; else None."""
        parts = self._keeper.parts
        if parts.start_job is None:
            return None
        try:
            policy = parts.load()
            served = (policy.latch.mode == "recover" and policy.latch.max_recoveries_per_day > 0
                      and covers(policy, ident, parts.consoles())
                      and allows(policy, ident, "full_control"))  # only the consoles the proofs were made for  # fmt: skip
        except PolicyError:
            return None
        except Exception as exc:  # noqa: BLE001 - a file mid-change: as without a recovery, and look again
            self._keeper._log_once(f"the recovery could not read the policy ({type(exc).__name__})")
            return None
        return policy if served else None

    def busy(self, ident: str) -> bool:
        """True while a job of ``ident`` has not been taken, whichever host it was started for."""
        state = self._consoles.get(ident)
        return state is not None and state.job is not None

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
                self._keeper._log_once(f"the recovery of {member.console_id} failed (error {exc.errno})")

    def _look_at(self, member: GuardEngine, now: float) -> None:
        parts, ident = self._keeper.parts, member.console_id
        state = self._consoles.setdefault(ident, _Console())
        folder = parts.folder(ident)
        asked, state.asked = state.asked, None  # a look that ends early asks for neutral anew
        if state.host != member.host:  # another console behind the id: nothing remembered is about it, nor a job that runs
            state = self._consoles[ident] = _Console(job=state.job, host=member.host, foreign=state.job is not None)
        if state.job is not None:
            if state.job.running():
                return
            job, state.job = state.job, None
            foreign, state.foreign = state.foreign, False
            if not foreign:  # else the line is not about this console
                self._take(member, folder, state, job, now)
        if not member.latch_state()[0]:
            state.fails, state.due, state.held_since, state.busy_since = 0, 0.0, None, None
            return
        policy = self._policy(ident)
        if policy is None:
            state.held_since = None
            return
        if self._keeper.rebuild_due or now < state.due:  # rebuild: a job would meet a closed socket
            return
        record = read_park(folder)
        if record is not None:
            if record.reason == "recover_cap":
                if not (unpark_due(record, now=parts.wall()) and self._unpark(folder, ident, record)):
                    return
            elif record.reason not in _TRY_UNDER:
                return
        entries = [entry for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE) for entry in read_entries(folder / name) or []]
        if not entries:
            return
        if any(needs_person(entry) for entry in entries) or frozenset(entry.serial for entry in entries) == state.person:
            self._park(folder, ident, "latched_wait")
            return
        assert self._keeper.engine is not None and self._keeper.engine.rules is not None
        if self._keeper.engine.rules.reachable(ident, member.host):  # away from home: no try
            if state.held_since is None:
                state.held_since = now
            elif now - state.held_since >= HELD_BACK_S:
                self._park(folder, ident, "latched_wait")
            return
        state.held_since = None
        try:
            done = self._clears_today(folder)
        except HistoryUnreadable:
            self._park(folder, ident, "latched_wait")
            state.due = now + RETRY_S
            return
        if done >= policy.latch.max_recoveries_per_day:
            self._park(folder, ident, "recover_cap")
            return
        self._ask_or_start(member, folder, state, asked, now)

    def _ask_or_start(self, member: GuardEngine, folder: Path, state: _Console,
                      asked: tuple[float, _WatchedSend] | None, now: float) -> None:
        """First ask for neutral; start the job once a neutral left after that, or ``NEUTRAL_WAIT_S`` later without one."""
        ident = member.console_id
        watched = self._keeper._watched[ident]
        if asked is None or asked[1] is not watched:  # a rebuild or a step aside made a new sender
            watched.neutral_at = None
            if member.neutral_if_idle():  # False: a play runs
                state.asked = (now, watched)
            return
        neutral = watched.neutral_at is not None
        if not neutral and now - asked[0] < NEUTRAL_WAIT_S:
            state.asked = asked
            return
        parts = self._keeper.parts
        assert parts.start_job is not None
        try:
            process = parts.start_job(JOB, ident, neutral)
        except OSError as exc:
            self._keeper._log_once(f"the check of {ident} could not be started (error {exc.errno})")
            self._failed(folder, ident, state, None, now)
            return
        state.job = Job(process, parts.clock, parts.sleep_clock, job=JOB, console_id=ident)

    def _take(self, member: GuardEngine, folder: Path, state: _Console, job: Job, now: float) -> None:
        """What the line of an ended job means. The park that stands comes first, then the one the line asks for."""
        ident, line = member.console_id, job.line
        if line is not None and line["outcome"] == maint.LOCK_HELD:  # somebody holds the console: no try
            state.due = now + LOCK_HELD_S
            if state.busy_since is None:
                state.busy_since = now
            elif now - state.busy_since >= HELD_BACK_S:
                self._park(folder, ident, "latched_wait")
            return
        state.busy_since = None
        if line is None:
            self._failed(folder, ident, state, None, now)
            return
        self._end_park_by_count(folder, ident, state, line["boot_count"])
        person = line.get("reason") == "needs_person"
        if line["park"]:
            # A stopped app's park is ended by a person's start alone. The count of an old restart note would make our own
            # late restart look like one (UN-REVIEW-E, E9), so here the line's count is the only one.
            count = line["boot_count"] if line["park"] == "debugger_stopped" else self._count(folder, line)
            self._park(folder, ident, line["park"], boot_count=count)
        elif person:
            self._park(folder, ident, "latched_wait")
        if person:
            state.person = frozenset(serial for serial in line["serials"] if isinstance(serial, str))
        if line["outcome"] == maint.PASS and self._clear(member, folder, job, line):
            state.fails, state.due = 0, 0.0
            return
        self._failed(folder, ident, state, line, now)

    def _clear(self, member: GuardEngine, folder: Path, job: Job, line: dict[str, Any]) -> bool:
        """One try to clear for a ``pass`` line; True when the latch is gone. Any "no" changes nothing."""
        parts, ident = self._keeper.parts, member.console_id
        ended = job.ended_at
        if job.slept() or ended is None or parts.sleep_clock() - ended >= FRESH_S:
            return False
        serials = line["serials"]
        if not line["checks"] or not serials or not all(isinstance(serial, str) for serial in serials):
            return False
        try:
            done = self._clears_today(folder)
        except HistoryUnreadable:
            return False
        assert self._keeper.engine is not None and self._keeper.engine.rules is not None
        if self._keeper.engine.rules.reachable(ident, member.host):
            return False
        policy = self._policy(ident)  # read again: it may have changed while the job ran
        if policy is None or done >= policy.latch.max_recoveries_per_day:
            return False
        evidence = {name: line.get(name) for name in _EVIDENCE}
        if not member.clear_checked(serials, evidence):
            return False
        from threeds_mcp.unattended.keeper import log  # late: the keeper imports this module

        log(f"the latch of {ident} was cleared after its checks passed ({done + 1} today)")
        if line["ledger_ids"]:  # only now: an unknown call stays listed until its latch is gone
            try:
                UnknownLedger(folder).recover(line["ledger_ids"], evidence)
            except LedgerError:
                self._keeper._log_once(f"the unknown calls of {ident} stay listed (ledger_error)")
        record = read_park(folder)
        if record is not None and unpark_due(record, boot_count=line["boot_count"], check_passed=True, latched=False,
                                             now=parts.wall()):  # fmt: skip
            self._unpark(folder, ident, record)
        return True

    def _failed(self, folder: Path, ident: str, state: _Console, line: dict[str, Any] | None, now: float) -> None:
        """Count a failed try; the next is ``RETRY_S`` later. From the ``FAILED_TRIES``th in a row the console is parked."""
        from threeds_mcp.unattended.keeper import log  # late: the keeper imports this module

        state.due = now + RETRY_S
        state.fails += 1
        log(f"the check of {ident} did not clear the latch ({state.fails} in a row; {_in_words(line)})")
        if state.fails < FAILED_TRIES:
            return
        reason = _park_after(line)
        if reason == "recover_failed":
            self._park(folder, ident, reason, boot_count=self._count(folder, line))
        else:
            self._park(folder, ident, reason)

    @staticmethod
    def _count(folder: Path, line: dict[str, Any] | None) -> int | None:
        """The boot count a park gets: the line's, else the one our restart note holds (from before that restart)."""
        if line is not None and line["boot_count"] is not None:
            return line["boot_count"]
        note = read_note(folder)
        return None if note is None else note.boot_count

    def _end_park_by_count(self, folder: Path, ident: str, state: _Console, count: int | None) -> None:
        """Remove a park that the console's answer, with its boot ``count``, ends; the failed tries then count from 0."""
        record = read_park(folder)
        if count is None or record is None or record.reason not in _ENDED_BY_COUNT:
            return
        count = without_our_restart(folder, record.reason, count)
        if unpark_due(record, boot_count=count) and self._unpark(folder, ident, record):
            state.fails = 0

    def _clears_today(self, folder: Path) -> int:
        """The machine's clears dated today or later (a clock set back gives no new ones). Raises ``HistoryUnreadable``."""
        today = date.fromtimestamp(self._keeper.parts.wall())
        return sum(1 for event in read_history(folder)
                   if event.get("event") == "clear" and event.get("by") == "maint_recover"
                   and _on_or_after(event.get("t"), today))  # fmt: skip

    def _park(self, folder: Path, ident: str, reason: str, *, boot_count: int | None = None) -> None:
        try:
            standing = write_park(folder, reason, clock=self._keeper.parts.wall, boot_count=boot_count)
        except OSError as exc:
            self._keeper._log_once(f"the park of {ident} could not be written (error {exc.errno})")
            return
        self._forget_park(ident)
        self._keeper._log_once(f"{ident} is parked: {standing.reason}")

    def _unpark(self, folder: Path, ident: str, record: ParkRecord) -> bool:
        try:
            removed = clear_park(folder, only=record)
        except OSError as exc:
            self._keeper._log_once(f"the park of {ident} could not be removed (error {exc.errno})")
            return False
        self._forget_park(ident)
        return removed

    def _forget_park(self, ident: str) -> None:
        """The keeper no longer holds this console's park as written, so that it parks it again when the policy says so."""
        self._keeper._parked.discard(ident)

    def terminate_all(self) -> None:
        """Send every child the signal to end and do not wait; no result of them is used from now on."""
        for state in self._consoles.values():
            if state.job is not None:
                state.job.terminate()

    def end_all(self) -> None:
        """End every child and forget it; no failed try. They are waited for side by side, so all take as long as one."""
        jobs = [state.job for state in self._consoles.values() if state.job is not None]
        for job in jobs:
            job.terminate()
        waits = [threading.Thread(target=job.end, name="maint-end") for job in jobs]
        for wait in waits:
            wait.start()
        for wait in waits:
            wait.join()
        for state in self._consoles.values():
            state.job, state.asked = None, None


def without_our_restart(folder: Path, reason: str, count: int) -> int:
    """``count``, less one when it is our own last restart come late: under ``recover_failed``, a count one above the one
    before that restart says nothing of a person."""
    if reason == "recover_failed" and (last := last_counted(folder)) is not None and count == last + 1:
        return count - 1
    return count


def _on_or_after(stamp: object, today: date) -> bool:
    """True when the epoch seconds ``stamp`` fall on ``today`` or later, and when they cannot be read as a date."""
    try:
        return date.fromtimestamp(stamp) >= today  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError, OSError):
        return True
