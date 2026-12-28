"""What the Mac reads and says about a module update (AUTO-UPDATE-PLAN 4.4, 6.3, 7.2, 8.2; item mcp-344, lane AU4c).

The first part is pure functions, no link and no file: ``classify`` turns one STATUS and the ledger's open row into a ``View``, ``old_runs_cause``
says how the old module came to run again, and ``end_of`` is the one table of what the Mac says and writes on the ledger for
each view. ``--settle`` (``settlecmd``) and the update run of AU4c2 both call ``end_of``, so the words are the same everywhere.

The second part (``run_flow``, AU4c2) is the update run itself: apply, restart, health check, commit and watch, on a ``Link``.

Only ``running_sha4`` with the trial state NONE says which module runs. Nothing else ever does: not the build number alone, not
the result byte, not the file ``/3ds-mcp/link/update-result``.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum

from threeds_mcp.config import ONE_CONSOLE_ID
from threeds_mcp.guardapp import words
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import CAP_TRIAL_UPDATE, LinkError, ResultKind, Settled, settle_connect_error
from threeds_mcp.link.frames import Status, TrialResult, TrialState
from threeds_mcp.link.fsops import DRAIN_PATH, FsOps, settle_by_stat
from threeds_mcp.rosalina import guards, install
from threeds_mcp.rosalina.ledger import UNREAD, BuildRow, Ledger, LedgerError, LedgerStore, OpenRow
from threeds_mcp.server import latchfiles
from threeds_mcp.server.consolehold import TerminalClosed, signals_held

LOG = logging.getLogger(__name__)

RESULT_FILE = "/3ds-mcp/link/update-result"
RESULT_FILE_CAP = 16
FLAG_REBOOT_OWED = 1 << 4  # STATUS byte 152 bit 4
TRIAL_BOOTS_OK = 1
STUCK_TWO_COPIES = 6  # STATUS byte 139: two copies of the module were found

# ledger steps (``LedgerStep.action``)
KEEP_OPEN = "keep_open"
SUCCESS = "success"
CLEAR_OPEN = "clear_open"
ROLLBACK = "rollback"
STUCK_STOP = "stuck"


class View(str, Enum):
    """What one STATUS says about an open update. ``SILENT`` and ``UNSETTLED`` are never returned by ``classify``: the caller uses
    them when no STATUS came, or when the check after a possible lost apply got no answer."""

    UNREADABLE = "unreadable"
    STUCK = "stuck"
    ESCAPED = "escaped"
    RESTART_OWED = "restart_owed"
    APPLYING = "applying"
    NOT_RESTARTED = "not_restarted"
    TRIAL = "trial"
    TRIAL_BAD = "trial_bad"
    OLD_RUNS = "old_runs"
    NEW_RUNS = "new_runs"
    FOREIGN = "foreign"
    SILENT = "silent"
    UNSETTLED = "unsettled"  # never returned by ``classify``: the caller uses it when the stat-then-STATUS check (m1, m2) got no answer


@dataclass(frozen=True)
class LedgerStep:
    """The ledger change an end asks for: ``action`` is one of the constants above; ``cause`` for a rollback, ``reason`` for a stuck."""

    action: str
    cause: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class End:
    """What the Mac says: ``kind`` is OK, FAILED or UNKNOWN (never REFUSED here), ``code`` the short name, ``text`` the sentence."""

    kind: ResultKind
    code: str
    text: str
    ledger: LedgerStep


def _sha4(hex8: str) -> bytes:
    return bytes.fromhex(hex8[:8])


def classify(status: Status, open_row: OpenRow | None) -> View:
    """The first matching row of the table in AU4c step 1. With no ``open_row`` nothing says which build is old or new, so a
    module that runs is ``foreign``; the states that need no sha (stuck, escaped, restart owed, applying) still read as themselves,
    because the module sends a zero sha while it applies and when it could not hash itself. Only the states that say which module
    runs (NONE, PENDING, APPLIED) need ``running_sha4``."""
    if status.trial_state is None:
        return View.UNREADABLE
    state = status.trial_state
    if state == TrialState.STUCK:
        return View.STUCK
    if state == TrialState.ESCAPED:
        return View.ESCAPED
    if state in (TrialState.ROLLED_BACK, TrialState.ROLLBACK_OWED) or (status.trial_flags or 0) & FLAG_REBOOT_OWED:
        return View.RESTART_OWED
    if state == TrialState.APPLYING:
        return View.APPLYING
    if status.running_sha4 is None:
        return View.UNREADABLE
    if open_row is None:
        return View.FOREIGN
    runs_old = status.running_sha4 == _sha4(open_row.old_sha4)
    runs_new = status.running_sha4 == _sha4(open_row.new.sha256)
    if state == TrialState.APPLIED and runs_old:
        return View.NOT_RESTARTED
    if state == TrialState.PENDING:
        if runs_new and status.build == open_row.new.build and status.trial_boots == TRIAL_BOOTS_OK:
            return View.TRIAL
        return View.TRIAL_BAD
    if state == TrialState.NONE and runs_old:
        return View.OLD_RUNS
    if state == TrialState.NONE and runs_new and status.build == open_row.new.build:
        return View.NEW_RUNS
    return View.FOREIGN


# ---- how the old module came to run ----

_CAUSE_OF_RESULT = {int(TrialResult.ROLLED_BACK_TIMER): "timer", int(TrialResult.ROLLED_BACK_BOOTS): "boots",
                    int(TrialResult.ROLLED_BACK_PAGE): "page"}
_NOT_APPLIED_RESULTS = (int(TrialResult.NOT_APPLIED), int(TrialResult.STALE_DROPPED))
NOT_APPLIED = "not_applied"
UNKNOWN_CAUSE = "unknown"


def _cause_of_digit(digit: int) -> str | None:
    if digit in _CAUSE_OF_RESULT:
        return _CAUSE_OF_RESULT[digit]
    return NOT_APPLIED if digit in _NOT_APPLIED_RESULTS else None


def needs_result_file(status: Status, open_row: OpenRow) -> bool:
    """True when ``old_runs_cause`` would look at the file's digit: the console restarted since the apply and byte 137 is 0.
    The caller reads the file only then."""
    return status.boot_count != open_row.boot_count and status.trial_result == int(TrialResult.NONE)


def old_runs_cause(status: Status, file_digit: int | None, open_row: OpenRow) -> str:
    """How the old module came to run: ``timer``, ``boots``, ``page``, ``not_applied`` or ``unknown`` (AU4c step 2, first match).

    Byte 137 lives in RAM and is 0 after one more restart. The file keeps its digit across updates, so an old digit proves
    nothing: it counts only when it was read now, differs from ``open_row.result_file`` and that was not ``UNREAD``.
    ``file_digit`` is None when the file was not read, was missing or could not be read. A byte 137 equal to the one stored before the
    apply (``open_row.before_trial_result``) is no evidence either: a restart of the link, not of the console, keeps it."""
    if status.boot_count == open_row.boot_count:
        return NOT_APPLIED  # no restart since: nothing ran
    result = status.trial_result
    if result is not None and result != int(TrialResult.NONE):
        if open_row.before_trial_result is not None and result == open_row.before_trial_result:
            return UNKNOWN_CAUSE  # a link restart in the same boot: byte 137 still holds an earlier trial's result (m3)
        return _cause_of_digit(result) or UNKNOWN_CAUSE
    if result == int(TrialResult.NONE) and file_digit is not None and open_row.result_file != UNREAD and file_digit != open_row.result_file:
        return _cause_of_digit(file_digit) or UNKNOWN_CAUSE
    return UNKNOWN_CAUSE


def parse_result_file(data: bytes) -> int | None:
    """The one digit 0 to 7 of the update-result file, or None when it holds anything else."""
    text = data.decode("ascii", errors="replace").strip()
    return int(text) if len(text) == 1 and text in "01234567" else None


# ---- what the Mac says ----

_STUCK_REASONS = {1: "a count could not be written", 2: "a file step failed", 3: "a read-back did not match",
                  4: "no good copy of the module was found", 5: "a step failed", 6: "two copies of the module were found",
                  7: "the update record on the console is damaged"}
_CAUSE_WORDS = {"timer": "the 3-minute timer ran out", "boots": "the console restarted during the trial", "page": "someone chose Go back"}
_LATER = "wait 5 minutes, then `--settle`"
_APPLYING = ("the console is replacing files now; do not turn it off. Wait 5 minutes, then `--settle`")
_UNREAD = ("the console answers but does not say which module runs; try `--settle` again. If it stays like this, run "
           "`rosalina check --sd`")
_SILENT = ("nobody knows yet which module runs. If the screen is frozen or shows an error, hold POWER until it is off, then turn it on; "
           "wait 5 minutes; then `--settle`")


def stuck_reason_words(status: Status) -> str:
    """The console's STUCK reason (byte 139) in words."""
    return _STUCK_REASONS.get(status.stuck_reason or 0, "the reason is not known")


def _keep(kind: ResultKind, code: str, text: str) -> End:
    return End(kind, code, text, LedgerStep(KEEP_OPEN))


def _old_runs(status: Status, file_digit: int | None, open_row: OpenRow, failed_check: str | None) -> End:
    cause = old_runs_cause(status, file_digit, open_row)
    old_build = open_row.old.build
    if cause == NOT_APPLIED:
        return End(ResultKind.FAILED, "not_applied", "nothing was replaced; the old module runs.", LedgerStep(CLEAR_OPEN))
    if cause == UNKNOWN_CAUSE:
        text = f"the old module, build {old_build}, runs; how it got there is not known. Nothing to do."
        return End(ResultKind.FAILED, "old_module_runs", text, LedgerStep(ROLLBACK, cause=cause))
    text = (f"the new module did not pass; the console went back by itself. Build {old_build} runs. Nothing to do. "
            f"Cause: {_CAUSE_WORDS[cause]}.")
    if failed_check:
        text += f" The check that failed: {failed_check}."
    return End(ResultKind.FAILED, "rolled_back", text, LedgerStep(ROLLBACK, cause=cause))


def end_of(view: View, status: Status | None, file_digit: int | None, open_row: OpenRow, *, failed_check: str | None = None) -> End:
    """What the Mac says and writes on the ledger for ``view`` (AU4c step 3). ``status`` may be None only for ``View.SILENT``.
    ``failed_check`` is the update run's own words for the check that failed, when it knows one."""
    if view is View.NEW_RUNS:
        assert status is not None
        kept = " (someone kept it on the MCP page)" if status.trial_result == int(TrialResult.KEPT_BY_PAGE) else ""
        return End(ResultKind.OK, "updated", f"build {open_row.new.build} runs and is kept{kept}.", LedgerStep(SUCCESS))
    if view is View.OLD_RUNS:
        assert status is not None
        return _old_runs(status, file_digit, open_row, failed_check)
    if view is View.RESTART_OWED:
        return _keep(ResultKind.FAILED, "restart_owed",
                     "the console has decided to go back but has not restarted, so the new module still runs. Close any app and restart "
                     "the console: hold POWER until it is off, then turn it on. Then `--settle`.")
    if view is View.NOT_RESTARTED:
        return _keep(ResultKind.FAILED, "restart_owed_new",
                     "the new module is in place and starts at the next restart. With nobody to confirm it then, it goes back by itself "
                     "in about 3 minutes. Restart, wait 5 minutes, then `--settle`.")
    if view is View.STUCK and status is not None and status.stuck_reason == STUCK_TWO_COPIES:
        # Keep and Go back have nothing to act on (no record on the card), and a restart clears the state; no stop flag (m6)
        return _keep(ResultKind.FAILED, "trial_stuck_copies",
                     "the console found two copies of the module and changes nothing by itself. Restart the console: hold POWER until it "
                     "is off, then turn it on. Then `--settle`.")
    if view is View.STUCK:
        assert status is not None
        reason = stuck_reason_words(status)
        text = (f"the console could not finish and changes nothing more by itself ({reason}). At the console open the MCP page: A Keep "
                "this module, or X Go back. If neither works, take the card out and run `rosalina check --sd`. Never run the install "
                "first. Updates are stopped until `--clear-stop`.")
        return End(ResultKind.FAILED, "trial_stuck", text, LedgerStep(STUCK_STOP, reason=f"the console could not finish an update ({reason})"))
    if view is View.ESCAPED:
        return _keep(ResultKind.FAILED, "trial_escaped",
                     "L+Y was held at start. Choose on the MCP page (A keeps, X goes back) before the next restart; after a restart "
                     "without L+Y the console decides by itself.")
    if view is View.FOREIGN:
        return _keep(ResultKind.UNKNOWN, "other_module",
                     "the console runs a module that is neither the old nor the new one; run `rosalina check --sd`. When you know which "
                     "build it is, run `3ds-mcp rosalina update --record-running --set NAME` (NAME is that build's set).")
    if view is View.APPLYING:
        return _keep(ResultKind.UNKNOWN, "unsettled", f"{_APPLYING}.")
    if view is View.UNREADABLE:
        return _keep(ResultKind.UNKNOWN, "state_unread", f"{_UNREAD}.")
    if view in (View.TRIAL, View.TRIAL_BAD, View.UNSETTLED):
        return _keep(ResultKind.UNKNOWN, "unsettled", f"the update is not finished; {_LATER}.")
    return _keep(ResultKind.UNKNOWN, "silent", f"{_SILENT}.")


# ---- the ledger and the digit file, shared by ``--settle`` and the update run ----

def write_end(store: LedgerStore, end: End, open_row: OpenRow, now: float) -> None:
    """Put the ledger change an end asks for on disk (``LedgerError`` or ``OSError`` when it cannot be)."""
    step = end.ledger
    if step.action == SUCCESS:
        store.record_success(open_row.new, now)
    elif step.action == CLEAR_OPEN:
        store.clear_open()
    elif step.action == ROLLBACK:
        store.record_rollback(step.cause or UNKNOWN_CAUSE, now, open_row.sitting)
    elif step.action == STUCK_STOP:
        store.record_stuck(step.reason or "the console could not finish an update", now)


def answered_busy(got: Settled) -> bool:
    """True only for the console's own ERR BUSY: it did nothing. A lost reply, a timeout or a closed connection is never this."""
    return got.kind is ResultKind.FAILED and got.code == "busy" and got.proof == "console_reply"


def again_if_busy(clock: link.Clock, call: Callable[[], Settled], end: float | None = None) -> Settled:
    """``call()``; while the console ANSWERED BUSY (e.g. a read still closing) ask again on ``clock``, for ``BUSY_WAIT_S`` or until
    ``end``. Any other answer, and no answer, is returned at once. For reads, the drain ``stat`` and the health checks only: never
    for SELF_UPDATE or a restart, and UPDATE_APPLY and UPDATE_COMMIT have their own single resend."""
    limit = clock.now() + BUSY_WAIT_S if end is None else min(clock.now() + BUSY_WAIT_S, end)
    while True:
        got = call()
        if not answered_busy(got) or clock.now() + BUSY_POLL_S > limit:
            return got
        clock.sleep(BUSY_POLL_S)


def _get_result_file(fs: FsOps) -> Settled:
    """The update-result file; a BUSY is asked again, so it is not taken for "no digit"."""
    return again_if_busy(fs.link.clock, lambda: fs.get(RESULT_FILE, RESULT_FILE_CAP))


def read_digit_file(fs: FsOps) -> int | str | None:
    """The digit of the console's update-result file for a ledger row: None when the file is missing, ``UNREAD`` when it cannot be
    read or holds anything but one digit."""
    got = _get_result_file(fs)
    if got.kind is ResultKind.OK and isinstance(got.value, bytes):
        digit = parse_result_file(got.value)
        return UNREAD if digit is None else digit
    return None if got.code == "not_found" else UNREAD


def result_digit_for(fs: FsOps, status: Status, view: View, open_row: OpenRow) -> int | None:
    """The digit ``old_runs_cause`` may use: read only when the module that runs is the old one and the cause needs the file.
    A failed read is "no digit", never UNKNOWN."""
    if view is not View.OLD_RUNS or not needs_result_file(status, open_row):
        return None
    got = _get_result_file(fs)
    if got.kind is ResultKind.OK and isinstance(got.value, bytes):
        return parse_result_file(got.value)
    return None


# ---- the update run (AUTO-UPDATE-PLAN 6.3, 4.7, 8.2; item mcp-344, lane AU4c2) ----
#
# One caller: the command ``3ds-mcp rosalina update --apply`` (``updatecmds.run_apply``), which wants a Terminal and typed digits. That
# check stops accidents, not an agent that sets out to pass it; the lock is the auto-update switch on the console (off by default, turned
# on only by a real press on its MCP page). Nothing here is a tool, a job or a caller under ``threeds_mcp/server/``.

RUN_CAP_S = 1700.0  # without the wait for the typed answer
STAGE_S = 120.0
APPLY_S = 60.0
RESTART_RETRY_S = 120.0  # how long a restart that the console refuses is asked for again
RESTART_ASK_EVERY_S = 10.0
TRIAL_BOOT_WAIT_S = 30.0  # a fresh PENDING that still shows 0 boots: the count is read again for this long
HEALTH_S = 120.0
BUSY_WAIT_S = 20.0  # a call the console answered BUSY (nothing done) is asked again for this long
BUSY_POLL_S = 1.0
WATCH_S = 660.0  # 300 s trial + 2 restarts of 120 s + 120 s
WATCH_MORE_S = 300.0  # when nothing answered at WATCH_S
POLL_S = 5.0
OWED_WAIT_BY_ITSELF_S = 45.0  # ROLLBACK_OWED: the module asks for its own restart every 30 s
OWED_WAIT_S = 20.0  # ROLLED_BACK or flag bit 4: it does not
TITLE_RETRY_S = 60.0  # the restart answered ``running_title`` and STATUS does not show the title (an auto build never does)
HEALTH_FILE = "/3ds-mcp/au-health.tmp"
HEALTH_BYTE = b"\x5a"
TRIAL_NOT_APPLIED_DETAILS = (1, 2, 3, 5)  # ERR TRIAL detail: trial_open, no_trial, trial_ended, key_mismatch
TRIAL_DUPLICATE = 4
DISARM_CHECK = "the input disarm"
SCREEN_SIZES = {"top": ((400, 240), (800, 240)), "bottom": ((320, 240),)}
LATCH_NOTE = f"The server is latched: after the check, clear it (click {words.UNLOCK_BUTTON}, or `3ds-mcp guard`, then c)."


@dataclass(frozen=True)
class Outcome:
    """What the update run says: ``kind`` is OK, REFUSED (nothing was sent), FAILED or UNKNOWN; ``code`` a short name; ``text`` the sentence."""

    kind: ResultKind
    code: str
    text: str


def _not_written(exc: Exception) -> str:
    return f"But the record on this Mac could not be written ({exc.__class__.__name__}); run `--settle` again."


class _Owed:
    """The watch's memory of a restart the console owes: the boot count it was first seen at, and what was sent."""

    def __init__(self) -> None:
        self.boot: int | None = None
        self.since = 0.0
        self.sent = False
        self.title_at: float | None = None
        self.resent = False


class _Stop(Exception):
    """Inside the run: the run ends with this outcome."""

    def __init__(self, outcome: Outcome) -> None:
        super().__init__(outcome.code)
        self.outcome = outcome


def run_flow(
    lk: link.Link,
    build: install.Build,
    ledger: LedgerStore,
    *,
    sitting: bool,
    no_commit: bool,
    confirm: Callable[[BuildRow, BuildRow], bool],
    say: Callable[[str], object],
    now: Callable[[], float],
    console_id: str = ONE_CONSOLE_ID,
) -> Outcome:
    """Stage, apply, restart, check, commit and watch one module update, and say what became of it.

    ``lk`` must carry a neutral step (``link.Link(target, neutral_step=...)``): the restart and the input disarm need it. ``ledger`` is the
    console's own store (its folder also takes the UNKNOWN latch). ``confirm(old, new)`` is asked once, after every check and before
    any frame that changes the console. ``sitting`` skips the two counts and marks the rows; ``no_commit`` (a sitting) runs the check and
    sends no commit, so the console goes back by itself. All waits are on ``lk.clock``. An UNKNOWN writes the latch record and
    never clears one; the apply is sent once more only when the console answered BUSY, the commit at most twice, and a restart is
    never sent after an UNKNOWN apply."""
    return _Run(lk, build, ledger, sitting, no_commit, confirm, say, now, console_id).run()


class _Run:
    def __init__(self, lk, build, store, sitting, no_commit, confirm, say, now, console_id) -> None:  # noqa: ANN001
        self.lk, self.build, self.store = lk, build, store
        self.sitting, self.no_commit, self.confirm, self.say, self.now = sitting, no_commit, confirm, say, now
        self.console_id = console_id
        self.fs = FsOps(lk)
        self.clock = lk.clock
        self.sha4 = bytes.fromhex(build.sha256[:8])
        self.open_row: OpenRow | None = None
        self.level = 0  # 0 nothing sent, 1 SELF_UPDATE may have gone, 2 UPDATE_APPLY may have gone
        self.started = 0.0
        self.restart_unknown = False  # the restart of step 6 ended UNKNOWN: send no other
        self.failed_check: str | None = None
        self.trial_boot: int | None = None  # the boot count of the first TRIAL status: the commit is for that start only
        self.latched: str | None = None  # the latch sentence of a health check that ended UNKNOWN while the run goes on

    # ---- small helpers ----
    def run(self) -> Outcome:
        out = self._run_to_an_end()
        if self.latched is None or self.latched in out.text:
            return out
        return replace(out, text=f"{out.text} {self.latched}")

    def _run_to_an_end(self) -> Outcome:
        try:
            return self._run()
        except _Stop as stop:
            return stop.outcome
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - from the first byte of 0x52 on, anything ends UNKNOWN with `open` kept
            LOG.warning("the update run broke off: %s", type(exc).__name__)
            what = type(exc).__name__ if not isinstance(exc, KeyboardInterrupt) else "Ctrl-C"
            if isinstance(exc, TerminalClosed):
                what = "a closed Terminal or a stop signal"
            if self.level == 0:
                return Outcome(ResultKind.FAILED, "interrupted", f"the run broke off ({what}) before anything was sent.")
            then = ("the update record is kept open. Wait 5 minutes, then `--settle`." if self._record_open()
                    else "no update record was opened; check the console, then clear the latch.")
            return self._unknown("interrupted", f"the run broke off ({what}) after a change may have been sent; {then}")

    def _record_open(self) -> bool:
        """Does the ledger hold an open update? A ledger that cannot be read counts as yes: `--settle` then says more."""
        if self.open_row is not None:
            return True
        try:
            return self.store.read().open is not None
        except (LedgerError, OSError):
            return True

    def _unknown(self, code: str, text: str) -> Outcome:
        note = self._latch(code)
        return Outcome(ResultKind.UNKNOWN, code, f"{text} {note}")

    def _latch(self, code: str) -> str:
        """Write the latch record; the sentence that says so, or that it could not be written."""
        try:
            with signals_held():  # a second Ctrl-C must not cut the write short
                latchfiles.write_pending(f"rosalina update: {code}", self.store.directory, console_id=self.console_id)
            return LATCH_NOTE
        except OSError as exc:
            return f"The latch record could not be written ({exc.__class__.__name__}); latch the server by hand."

    def _of_end(self, end: End) -> Outcome:
        if end.kind is ResultKind.UNKNOWN:
            return self._unknown(end.code, end.text)
        return Outcome(end.kind, end.code, end.text)

    def _of_settled(self, settled: Settled, text: str) -> Outcome:
        if settled.kind is ResultKind.UNKNOWN:
            return self._unknown(settled.code, f"{text} ({settled.message})")
        return Outcome(settled.kind, settled.code, text)

    def _status(self) -> Status | None:
        got = self.fs.status()
        return got.value if got.kind is ResultKind.OK else None  # type: ignore[return-value]

    def _elapsed(self) -> float:
        return self.clock.now() - self.started

    def _check_cap(self) -> None:
        if self._elapsed() >= RUN_CAP_S:
            raise _Stop(self._unknown("unsettled", f"the update did not finish within {RUN_CAP_S:g} seconds; the update record is kept "
                                                   f"open; {_LATER}."))

    def _view(self, status: Status | None) -> View:
        if status is None:
            return View.SILENT
        return classify(status, self.open_row)  # state 7 with a zero sha reads APPLYING there

    def _write_end(self, end: End, view: View) -> Outcome:
        assert self.open_row is not None
        try:
            write_end(self.store, end, self.open_row, self.now())
        except (LedgerError, OSError) as exc:
            if view is View.NEW_RUNS:  # the module runs, but the run did not finish its work: not "updated"
                return Outcome(ResultKind.FAILED, "ledger", f"{end.text} {_not_written(exc)}")
            out = self._of_end(end)
            return replace(out, text=f"{out.text} {_not_written(exc)}")
        return self._of_end(end)

    # ---- the run ----
    def _run(self) -> Outcome:
        ledger = self._read_ledger()
        if ledger.open is not None:
            self._settle_first(ledger.open)
            ledger = self._read_ledger()
        manifest = self.build.manifest or {}
        refusal = guards.check_build(self.build.manifest, self.build.build_number) or guards.check_ledger(ledger, manifest, self.now(), self.sitting)
        if refusal is not None:
            return Outcome(ResultKind.REFUSED, refusal.code, refusal.text)
        status = self._guarded_status(ledger)
        assert ledger.running is not None
        new = BuildRow(self.build.build_number, self.build.sha256, str(manifest["frozen_key"]).lower(),
                       install.manifest_set(manifest) or "release", self.now())
        if not self.confirm(ledger.running, new):
            return Outcome(ResultKind.REFUSED, "not_confirmed", "not confirmed; nothing was sent.")
        status = self._guarded_status(ledger)  # read again: the console went on while the person read and typed
        self.started = self.clock.now()
        self._stage()
        self._keep_awake_before()
        before = self._open(ledger.running, new, status.running_sha4)
        self.level = 2
        self._apply(before)
        if not self._restart():
            return self._watch(self.clock.now())
        return self._after_restart()

    def _guarded_status(self, ledger: Ledger) -> Status:
        """A fresh STATUS that passes the guards of plan 6.3 step 2; else the run stops here, before anything is sent."""
        try:
            client = self.lk.client()
        except LinkError as exc:
            settled = settle_connect_error(exc)
            raise _Stop(Outcome(settled.kind, settled.code, f"{settled.message} Nothing was sent.")) from exc
        has_cap = client.hello is not None and bool(client.hello.caps & CAP_TRIAL_UPDATE)
        status = self._status()
        if status is None:
            raise _Stop(Outcome(ResultKind.REFUSED, "status_unreadable", "the console's state could not be read; nothing was sent."))
        refusal = guards.check_status(status, has_cap, ledger, self.build.build_number, self.build.sha256)
        if refusal is not None:
            raise _Stop(Outcome(ResultKind.REFUSED, refusal.code, refusal.text))
        return status

    def _read_ledger(self) -> Ledger:
        try:
            return self.store.read()
        except LedgerError as exc:
            raise _Stop(Outcome(ResultKind.REFUSED, "ledger", f"{exc}. Nothing was sent.")) from exc

    def _settle_first(self, open_row: OpenRow) -> None:
        """An update was left open: one STATUS and ``end_of``, as ``--settle`` does. Only an old or the new module goes on."""
        self.open_row = open_row
        status = self._status()
        view = self._view(status)
        digit = None if status is None else result_digit_for(self.fs, status, view, open_row)
        if status is not None and view is View.OLD_RUNS and old_runs_cause(status, digit, open_row) == NOT_APPLIED:
            status, view, digit = self._after_a_stat()  # the run sends a file next
        end = end_of(view, status, digit, open_row)
        try:
            write_end(self.store, end, open_row, self.now())
        except (LedgerError, OSError) as exc:
            raise _Stop(Outcome(ResultKind.FAILED, "ledger", f"{end.text} But the record on this Mac could not be written "
                                                              f"({exc.__class__.__name__}); nothing was sent.")) from exc
        if view not in (View.OLD_RUNS, View.NEW_RUNS):
            raise _Stop(self._of_end(end))
        self.say(f"an earlier update was settled first: {end.text}")
        self.open_row = None

    def _after_a_stat(self) -> tuple[Status | None, View, int | None]:
        """For an end that would read ``not_applied``: one STATUS is not enough, an apply still queued on the console would be called
        harmless (m1). A ``stat`` the worker answers only after it, then STATUS judged again; ``UNSETTLED`` when none came."""
        assert self.open_row is not None
        status = settle_by_stat(self.lk)
        if status is None:
            return None, View.UNSETTLED, None
        view = self._view(status)
        return status, view, result_digit_for(self.fs, status, view, self.open_row)

    # ---- steps 3 to 5 ----
    def _stage(self) -> None:
        self.level = 1
        self.say("staging the new module on the console ...")
        self._drain()  # a read of this run may still be closing (BUSY); SELF_UPDATE itself is never sent again
        staged = self.fs.self_update(self.build.data, self.build.build_number, budget_s=STAGE_S)
        if staged.kind is not ResultKind.OK:
            if staged.kind is ResultKind.FAILED and staged.code == "low_memory":
                raise _Stop(Outcome(ResultKind.FAILED, "low_memory", "the console has no room to stage it: shut the Rosalina menu and "
                                                                       "run again. Nothing was replaced."))
            raise _Stop(self._of_settled(staged, f"the console did not stage the module ({staged.code}); nothing was replaced"))
        status = self._status_retried()
        if status is None:
            raise _Stop(Outcome(ResultKind.FAILED, "status_unreadable", "the console's state could not be read after the module was "
                                                                         "sent; nothing was replaced."))
        if not status.staged_update or status.staged_sha4 != self.sha4:
            raise _Stop(Outcome(ResultKind.FAILED, "not_staged", "the console does not offer the module just sent (STATUS says nothing "
                                                                  "is staged, or another file); nothing was replaced."))

    def _keep_awake_before(self) -> None:
        kept = self.lk.keep_awake(30)
        if kept.kind is ResultKind.REFUSED:  # REFUSED means nothing was sent, and the stage already went out
            kept = replace(kept, kind=ResultKind.FAILED)
        if kept.kind is not ResultKind.OK:
            raise _Stop(self._of_settled(kept, "the console could not be kept awake; nothing was replaced, the file is only staged"))

    def _open(self, old: BuildRow, new: BuildRow, running: bytes | None) -> Status:
        digit = read_digit_file(self.fs)
        before = self._status()
        if before is None or running is None:
            raise _Stop(Outcome(ResultKind.FAILED, "status_unreadable", "the console's state could not be read; nothing was replaced."))
        if before.running_sha4 != running:  # the guards passed for another module than the one that runs now
            raise _Stop(Outcome(ResultKind.FAILED, "other_module", "the module on the console changed while the new one was sent; "
                                                                   "nothing was replaced."))
        try:
            self.store.open_update(new=new, old=old, old_sha4=before.running_sha4.hex(), now=self.now(), step="apply", sitting=self.sitting,
                                   boot_count=before.boot_count, result_file=digit,
                                   before_trial_result=before.trial_result)
            self.open_row = self.store.read().open
        except (LedgerError, OSError) as exc:
            raise _Stop(Outcome(ResultKind.FAILED, "ledger", f"the update record could not be written ({exc.__class__.__name__}); "
                                                              "nothing was replaced.")) from exc
        return before

    def _clear_open(self, text: str, code: str, kind: ResultKind = ResultKind.FAILED) -> Outcome:
        try:
            self.store.clear_open()
        except (LedgerError, OSError) as exc:
            text = f"{text} {_not_written(exc)}"
        self.open_row = None
        return Outcome(kind, code, text)

    def _apply(self, before: Status) -> None:
        assert self.open_row is not None
        self.say("applying: the console will restart by itself; close any app, leave the console alone ...")
        key8 = guards.key_bytes(self.build.manifest or {})

        def send() -> Settled:
            return self.fs.update_apply(self.sha4, key8, before, APPLY_S)

        self._drain()
        got = send()
        if answered_busy(got):
            # Safe to send once more: every BUSY the module gives UPDATE_APPLY comes before it begins anything (cmd_fs.c:
            # transfer_busy, claim_req and the queue at dispatch, and the swap and bulk check of exec_update_apply, all ahead of
            # upd_applying and trial_apply). A second BUSY is final. No other answer, and no lost reply, is followed by a second send.
            self._drain()
            got = send()
        if got.kind is ResultKind.OK:
            return
        if got.kind is ResultKind.UNKNOWN:
            raise _Stop(self._unknown(got.code, "UPDATE_APPLY went out and what became of it is not known; no restart was sent. "
                                                f"The update record is kept open; {_LATER}."))
        nothing = "nothing was replaced; the old module runs."
        if got.proof == "nothing_sent":  # the frame never left the Mac: that is proof, no restart and no rollback row
            raise _Stop(self._clear_open(f"UPDATE_APPLY was not sent; {nothing}", got.code))
        if got.code == "trial_stuck":
            status = self._status()
            view = self._view(status)
            if status is not None and view is View.STUCK:
                raise _Stop(self._write_end(end_of(view, status, None, self.open_row), view))
            raise _Stop(self._unknown("trial_stuck", f"the console reported the trial STUCK; STATUS could not confirm. {_LATER}."))
        if got.code in ("not_applied", "policy", "busy") or (got.code == "trial" and got.detail in TRIAL_NOT_APPLIED_DETAILS):
            raise _Stop(self._clear_open(f"{nothing} ({got.code})", got.code))
        if got.code == "running_title":
            raise _Stop(self._clear_open("an app is open, or the console could not tell; nothing was replaced. Close it and try again.",
                                         got.code))
        if got.code == "trial" and got.detail == TRIAL_DUPLICATE:
            raise _Stop(self._clear_open(f"{nothing} The console now shows the update as STUCK until it restarts: restart the console "
                                         "before the next try.", got.code))
        self._judge_apply(got.code, nothing)

    def _judge_apply(self, code: str, nothing: str) -> None:
        """UPDATE_APPLY answered a code that does not say whether it ran, so STATUS decides. Returns only when the console shows
        the apply in place (go on to the restart); every other view ends the run, and none of those ends sends a restart."""
        assert self.open_row is not None
        status = self._status_retried()
        view = self._view(status)
        if view is View.OLD_RUNS and status is not None and status.boot_count == self.open_row.boot_count:
            status = settle_by_stat(self.lk)  # an apply still queued on the console would be called harmless (m1)
            view = self._view(status)
            if view is View.OLD_RUNS and status is not None and status.boot_count == self.open_row.boot_count:
                raise _Stop(self._clear_open(f"{nothing} ({code})", "not_applied"))
        if view is View.NOT_RESTARTED:
            return
        if view is View.STUCK and status is not None:
            raise _Stop(self._write_end(end_of(view, status, None, self.open_row), view))
        raise _Stop(self._unknown("apply_unsettled", f"UPDATE_APPLY answered an error ({code}) and the console does not show what "
                                                     f"became of it; no restart was sent. The update record is kept open; {_LATER}."))

    def _status_retried(self) -> Status | None:
        """STATUS, asked up to three times, ``POLL_S`` apart; None when none came."""
        for attempt in range(3):
            if attempt:
                self.clock.sleep(POLL_S)
            status = self._status()
            if status is not None:
                return status
        return None

    # ---- step 6: the restart ----
    def _restart(self) -> bool:
        """Ask for the restart. True when the console restarted. False when the watch is to go on (the restart ended UNKNOWN, which
        sends nothing more, or it was refused and STATUS does not show the apply untouched). A console that did not take the
        restart and still shows the apply untouched ends the run FAILED ``restart_not_taken`` with `open` kept."""
        assert self.open_row is not None
        window_end: float | None = None
        said_title = False
        retried_lost = False
        self.say("restarting the console ...")
        while True:
            got = self.lk.reboot(force=False)
            if got.kind is ResultKind.OK:
                return True
            if got.kind is ResultKind.UNKNOWN:
                self.restart_unknown = True
                return False
            if got.code in ("running_title", "busy"):  # the console's own answer: nothing happened. Ask again every 10 s.
                said_title = said_title or got.code == "running_title"
                window_end = self.clock.now() + RESTART_RETRY_S if window_end is None else window_end
                if self.clock.now() + RESTART_ASK_EVERY_S > window_end:
                    break
                if got.code == "running_title":
                    self.say("an app is open: close it; the restart is asked for again.")
                self.clock.sleep(RESTART_ASK_EVERY_S)
                continue
            if got.code == "not_received" and not retried_lost:  # the request never arrived: one more, never a third
                retried_lost = True
                continue
            break
        status = self._status()
        if status is not None and status.trial_state == TrialState.APPLIED and status.running_sha4 == bytes.fromhex(self.open_row.old_sha4) \
                and status.boot_count == self.open_row.boot_count:
            app = " An app is open: close it first." if said_title else ""
            raise _Stop(Outcome(ResultKind.FAILED, "restart_not_taken",
                                "the new module is in place but the restart was not taken. Restart the console by hand, wait 5 "
                                f"minutes, then `--settle`.{app}"))
        return False

    # ---- steps 7 and 8 ----
    def _after_restart(self) -> Outcome:
        t_restart = self.clock.now()
        status = self._read_until(t_restart + RESTART_RETRY_S)
        if status is None:
            return self._watch(t_restart)
        view = self._view(status)
        waited = self.clock.now()
        while view is View.TRIAL_BAD and self._boots_not_counted(status) and self.clock.now() - waited < TRIAL_BOOT_WAIT_S:
            # a fresh PENDING can read 0 boots for a moment; it is not an end, the count is read again
            self.clock.sleep(POLL_S)
            status = self._status() or status
            view = self._view(status)
        if view is not View.TRIAL:
            return self._watch(t_restart)
        assert status is not None
        self.trial_boot = status.boot_count
        self.say("the new module runs on trial; checking it ...")
        self.failed_check = self._health(self.clock.now())
        if self.failed_check is not None:
            self.say(f"a check failed ({self.failed_check}); no commit is sent, the console goes back by itself.")
            return self._watch(t_restart)
        if self.no_commit:
            self.say("the checks passed; no commit is sent (--no-commit), the console goes back by itself.")
            return self._watch(t_restart)
        return self._commit(t_restart)

    def _boots_not_counted(self, status: Status) -> bool:
        assert self.open_row is not None
        return status.running_sha4 == bytes.fromhex(self.open_row.new.sha256[:8]) and status.build == self.open_row.new.build \
            and status.trial_boots == 0

    def _read_until(self, end: float) -> Status | None:
        """STATUS, asked again every 5 s (it connects again as needed) until ``end``."""
        while True:
            self._check_cap()
            status = self._status()
            if status is not None:
                return status
            if self.clock.now() + POLL_S > end:
                return None
            self.clock.sleep(POLL_S)

    def _health(self, began: float) -> str | None:
        """The health check of plan 6.3 step 7, 120 s from the first answer after the restart. None when all pass, else the first that
        did not (in words)."""
        end = began + HEALTH_S

        def ok(got: Settled) -> bool:
            return got.kind is ResultKind.OK

        checks: list[tuple[str, Callable[[], Settled], Callable[[Settled], bool]]] = [
            ("the console's state read", self.fs.status, lambda got: ok(got) and self._view(got.value) is View.TRIAL),
            ("keep-awake after the restart", lambda: self.lk.keep_awake(30), ok),
            ("the screenshot", lambda: self.lk.read_only(frames.ROLE_CONTROL, lambda c: c.shot(3)), self._shot_ok),
            ("the test file write", lambda: self.fs.write(HEALTH_FILE, HEALTH_BYTE), ok),
            ("the test file read", lambda: self.fs.get(HEALTH_FILE, 16), lambda got: got.value == HEALTH_BYTE),
            ("the test file hash", lambda: self.fs.hash(HEALTH_FILE), self._hash_ok),
            ("the test file delete", lambda: self.fs.delete(HEALTH_FILE), ok),
            ("the test file gone", lambda: self.fs.stat(HEALTH_FILE), lambda got: got.code == "not_found"),
            ("the input arm", lambda: self.lk.arm(1), ok),
            (DISARM_CHECK, lambda: self.lk.arm(1, disarm=True), ok),
            ("the ping", lambda: self.lk.read_only(frames.ROLE_CONTROL, lambda c: c.ping()), ok),
        ]
        for name, call, passed in checks:
            if self.clock.now() > end:
                return "the checks ran out of time (120 s)"
            try:
                got = again_if_busy(self.clock, call, end)  # BUSY: the console did nothing, so asking again is safe
                if passed(got):
                    continue
                if name == DISARM_CHECK and got.kind is ResultKind.FAILED:
                    got = again_if_busy(self.clock, call, end)  # once more: input must not stay armed
                if got.kind is ResultKind.UNKNOWN:  # never sent again; the console may have acted, so the server latches
                    self.latched = self._latch(got.code)
            except LinkError:
                pass
            return name
        return None

    def _shot_ok(self, got: Settled) -> bool:
        if got.kind is not ResultKind.OK:
            return False
        pixels = got.value.pixels  # type: ignore[attr-defined]
        return all(name in pixels and (pixels[name].width, pixels[name].height) in sizes for name, sizes in SCREEN_SIZES.items())

    def _hash_ok(self, got: Settled) -> bool:
        return got.kind is ResultKind.OK and got.value == (hashlib.sha256(HEALTH_BYTE).hexdigest(), len(HEALTH_BYTE))

    def _drain(self) -> None:
        """One ``stat`` of ``DRAIN_PATH`` before a frame the module answers BUSY to while a transfer is open: asked again while it
        answers BUSY, at most ``BUSY_WAIT_S``. Its answer is not looked at; the frame that follows has its own."""
        again_if_busy(self.clock, lambda: self.fs.stat(DRAIN_PATH))

    # ---- the commit ----
    def _commit(self, t_restart: float) -> Outcome:
        self.say("the checks passed; keeping the new module ...")
        for attempt in range(2):  # a lost request that STATUS shows PENDING, or an answered BUSY, is sent once more; never a third
            status = self._status_retried()
            if self._view(status) is not View.TRIAL or status is None or status.boot_count != self.trial_boot:
                return self._watch(t_restart)  # not the start that was checked (or nothing answers): no commit
            self._drain()
            got = self.fs.update_commit(self.sha4)
            # An answered BUSY is safe to send once more: exec_update_commit never answers it, so it comes from the dispatch, before
            # any work (cmd_fs.c transfer_busy, claim_req). No other answer and no other loss is.
            lost = got.kind is ResultKind.FAILED and got.code == "not_committed"
            if not ((lost or answered_busy(got)) and attempt == 0):
                break
        self.lk.close_role(frames.ROLE_CONTROL)  # a new session: only a fresh read counts
        status = self._status()
        view = self._view(status)
        if view is View.NEW_RUNS:
            assert status is not None and self.open_row is not None
            return self._write_end(end_of(view, status, None, self.open_row), view)
        return self._watch(t_restart)

    # ---- step 9: the watch ----
    def _watch(self, t_restart: float) -> Outcome:
        """No commit from here on. STATUS every 5 s until 660 s after the restart (300 s more when nothing answered); an end by ``end_of``."""
        assert self.open_row is not None
        end = t_restart + WATCH_S
        extended = False
        owed = _Owed()
        while True:
            self._check_cap()
            status = self._status()
            view = self._view(status)
            digit = None if status is None else result_digit_for(self.fs, status, view, self.open_row)
            if status is not None and view is View.OLD_RUNS and old_runs_cause(status, digit, self.open_row) == NOT_APPLIED:
                status, view, digit = self._after_a_stat()
            if status is not None and view in (View.OLD_RUNS, View.NEW_RUNS, View.STUCK, View.ESCAPED, View.FOREIGN):
                return self._write_end(end_of(view, status, digit, self.open_row, failed_check=self.failed_check), view)
            if view is View.RESTART_OWED and status is not None:
                self._owed_step(status, owed)
            if self.clock.now() >= end:
                if status is None and not extended:
                    end += WATCH_MORE_S
                    extended = True
                else:
                    assert self.open_row is not None
                    return self._of_end(end_of(view, status, None, self.open_row))  # an end that keeps `open`: no ledger change
            self.clock.sleep(POLL_S)

    def _owed_step(self, status: Status, owed: _Owed) -> None:
        """The console decided to go back and has not restarted. In ROLLBACK_OWED the module asks for its own restart every 30 s, so wait
        45 s; in ROLLED_BACK or with flag bit 4 it does not, so wait 20 s. Then one REBOOT (none after an UNKNOWN restart). When that
        answered ``running_title``: say so, and send one more when STATUS shows no title any more, or after 60 s when it shows none at all."""
        now = self.clock.now()
        if owed.boot != status.boot_count:
            owed.boot, owed.since, owed.sent, owed.title_at, owed.resent = status.boot_count, now, False, None, False
        if self.restart_unknown:
            return
        by_itself = status.trial_state == TrialState.ROLLBACK_OWED and not (status.trial_flags or 0) & FLAG_REBOOT_OWED
        if not owed.sent and now - owed.since >= (OWED_WAIT_BY_ITSELF_S if by_itself else OWED_WAIT_S):
            owed.sent = True
            self._ask_restart(owed, now)
        elif owed.title_at is not None and not owed.resent:
            title = status.running_title
            if (title is not None and not title) or (title is None and now - owed.title_at >= TITLE_RETRY_S):
                owed.resent = True
                self._ask_restart(owed, now)

    def _ask_restart(self, owed: _Owed, now: float) -> None:
        got = self.lk.reboot(force=False)
        if got.kind is ResultKind.UNKNOWN:
            self.restart_unknown = True
        elif got.kind is not ResultKind.OK and got.code == "running_title":
            self.say("the console asked for a restart and an app is open: close the app.")
            owed.title_at = now
