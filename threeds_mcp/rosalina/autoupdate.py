"""What the Mac reads and says about a module update (AUTO-UPDATE-PLAN 4.4, 6.3, 7.2, 8.2; item mcp-344, lane AU4c).

Pure functions, no link and no file: ``classify`` turns one STATUS and the ledger's open row into a ``View``, ``old_runs_cause``
says how the old module came to run again, and ``end_of`` is the one table of what the Mac says and writes on the ledger for
each view. ``--settle`` (``settlecmd``) and the update run of AU4c2 both call ``end_of``, so the words are the same everywhere.

Only ``running_sha4`` with the trial state NONE says which module runs. Nothing else ever does: not the build number alone, not
the result byte, not the file ``/3ds-mcp/link/update-result``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import Status, TrialResult, TrialState
from threeds_mcp.rosalina.ledger import UNREAD, OpenRow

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
