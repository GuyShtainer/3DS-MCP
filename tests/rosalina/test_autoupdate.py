"""AU4c: ``classify``, ``old_runs_cause`` and ``end_of`` (c1, c3, c4, c5). Statuses are made by hand; no console, no clock."""

import re
import struct

import pytest

from tests.link.scripted import status_payload
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import TrialState as S
from threeds_mcp.rosalina import autoupdate as A
from threeds_mcp.rosalina.ledger import UNREAD, BuildRow, OpenRow

NEW = BuildRow(267, "cd" * 32, "11" * 32, "auto-pack", 1.0)
OLD = BuildRow(266, "ef" * 32, "22" * 32, "auto-pack", 0.5)
NEW4, OLD4 = bytes.fromhex("cdcdcdcd"), bytes.fromhex("efefefef")


def opened(*, boot=7, result_file=None, sitting=False, before_result=None):
    return OpenRow("efefefef", NEW, OLD, 10.0, "apply", sitting, boot, result_file, before_result)


def st(state=S.NONE, *, running=OLD4, build=266, boot=8, result=0, boots=0, flags=0, stuck=0):
    """A STATUS of a console with the trial fields. ``state`` None: the console does not carry them."""
    trial = None if state is None else {"trial_state": int(state), "trial_result": result, "trial_boots": boots, "stuck_reason": stuck,
                                        "running_sha4": running, "trial_flags": flags}
    payload = bytearray(status_payload(boot=boot, trial=trial))
    struct.pack_into("<H", payload, 0, build)
    return frames.decode_status(bytes(payload), trial=state is not None)


# c1
@pytest.mark.parametrize("status, view", [
    (st(None), A.View.UNREADABLE),
    (st(S.NONE, running=bytes(4)), A.View.UNREADABLE),
    (st(0xFF), A.View.UNREADABLE),  # byte 136 holds "not read"
    (st(S.NONE, running=bytes(4), build=266), A.View.UNREADABLE),  # NONE and PENDING with a zero sha stay unreadable
    (st(S.PENDING, running=bytes(4)), A.View.UNREADABLE),
    # the module sends a zero sha while it applies and when it could not hash itself: these states need no sha (AU4 review M1)
    (st(S.STUCK, running=bytes(4)), A.View.STUCK),
    (st(S.ESCAPED, running=bytes(4)), A.View.ESCAPED),
    (st(S.ROLLED_BACK, running=bytes(4)), A.View.RESTART_OWED),
    (st(S.ROLLBACK_OWED, running=bytes(4)), A.View.RESTART_OWED),
    (st(S.NONE, running=bytes(4), flags=1 << 4), A.View.RESTART_OWED),
    (st(S.ROLLBACK_OWED, running=NEW4, build=267), A.View.RESTART_OWED),
    (st(S.NONE, flags=1 << 4), A.View.RESTART_OWED),  # flag bit 4 beats "old runs"
    (st(S.PENDING, running=NEW4, build=267, boots=1, flags=1 << 4), A.View.RESTART_OWED),
    (st(S.APPLYING, running=bytes(4)), A.View.APPLYING),
    (st(S.APPLIED), A.View.NOT_RESTARTED),
    (st(S.APPLIED, running=NEW4, build=267), A.View.FOREIGN),
    (st(S.PENDING, running=NEW4, build=267, boots=1), A.View.TRIAL),
    (st(S.PENDING, running=NEW4, build=267, boots=2), A.View.TRIAL_BAD),
    (st(S.PENDING, running=NEW4, build=266, boots=1), A.View.TRIAL_BAD),
    (st(S.PENDING, running=OLD4, build=266, boots=1), A.View.TRIAL_BAD),
    (st(S.NONE), A.View.OLD_RUNS),
    (st(S.NONE, running=OLD4, build=999), A.View.OLD_RUNS),  # only the sha says which module runs
    (st(S.NONE, running=NEW4, build=267), A.View.NEW_RUNS),
    (st(S.NONE, running=NEW4, build=266), A.View.FOREIGN),
    (st(S.NONE, running=bytes.fromhex("01020304")), A.View.FOREIGN),
])
def test_classify_takes_the_first_matching_row(status, view):
    assert A.classify(status, opened()) is view


def test_without_an_open_row_a_running_module_is_foreign_and_the_states_that_need_no_sha_still_read():
    assert A.classify(st(S.NONE), None) is A.View.FOREIGN
    assert A.classify(st(S.STUCK, running=bytes(4)), None) is A.View.STUCK
    assert A.classify(st(S.APPLYING, running=bytes(4)), None) is A.View.APPLYING


# c3
@pytest.mark.parametrize("file_digit, result_file", [(2, 2), (2, UNREAD), (None, None)], ids=["same old digit", "stored unread", "file missing"])
def test_an_old_digit_is_not_a_cause(file_digit, result_file):
    row = opened(result_file=result_file)
    status = st(boot=8)  # the console restarted since; byte 137 is 0
    assert A.old_runs_cause(status, file_digit, row) == "unknown"
    end = A.end_of(A.View.OLD_RUNS, status, file_digit, row)
    assert (end.kind, end.code) == (ResultKind.FAILED, "old_module_runs")
    assert end.ledger == A.LedgerStep(A.ROLLBACK, cause="unknown")  # the row is still added: the stop rule must not weaken
    assert "went back" not in end.text and "build 266" in end.text


# c4
@pytest.mark.parametrize("status, file_digit, result_file, cause, action", [
    (st(boot=8, result=2), None, None, "timer", A.ROLLBACK),
    (st(boot=8, result=3), None, None, "boots", A.ROLLBACK),
    (st(boot=8, result=4), None, None, "page", A.ROLLBACK),
    (st(boot=8, result=0), 3, None, "boots", A.ROLLBACK),  # a digit read now, against a stored null
    (st(boot=8, result=0), 4, 2, "page", A.ROLLBACK),
    (st(boot=8, result=0), 5, 2, "not_applied", A.CLEAR_OPEN),
    (st(boot=8, result=5), None, None, "not_applied", A.CLEAR_OPEN),
    (st(boot=8, result=6), None, None, "not_applied", A.CLEAR_OPEN),
    (st(boot=7, result=0), 2, 3, "not_applied", A.CLEAR_OPEN),  # the same boot count beats a digit that differs
    (st(boot=7, result=2), None, None, "not_applied", A.CLEAR_OPEN),  # ... and a byte 137 too
    (st(boot=8, result=1), None, None, "unknown", A.ROLLBACK),  # "committed" with the old module running proves nothing
    (st(boot=8, result=0), 7, None, "unknown", A.ROLLBACK),
])
def test_a_proven_cause_and_no_other(status, file_digit, result_file, cause, action):
    row = opened(result_file=result_file)
    assert A.old_runs_cause(status, file_digit, row) == cause
    end = A.end_of(A.View.OLD_RUNS, status, file_digit, row)
    assert end.ledger.action == action and (action != A.ROLLBACK or end.ledger.cause == cause)


def test_the_file_is_wanted_only_after_a_restart_with_byte_137_zero():
    row = opened()
    assert A.needs_result_file(st(boot=8, result=0), row)
    assert not A.needs_result_file(st(boot=7, result=0), row)
    assert not A.needs_result_file(st(boot=8, result=2), row)


@pytest.mark.parametrize("data, digit", [(b"3", 3), (b"3\n", 3), (b"0\n", 0), (b"8", None), (b"", None), (b"12", None), (b"x", None), (b"\xff", None)])
def test_the_result_file_is_one_digit_0_to_7(data, digit):
    assert A.parse_result_file(data) == digit


# c5
FAILED, UNKNOWN, OK = ResultKind.FAILED, ResultKind.UNKNOWN, ResultKind.OK
DONE = A.LedgerStep(A.SUCCESS)
ROWS = [
    ("new_runs", st(S.NONE, running=NEW4, build=267, result=1), None, OK, "updated", ["build 267 runs and is kept."], DONE),
    ("new_runs", st(S.NONE, running=NEW4, build=267, result=7), None, OK, "updated", ["build 267 runs and is kept", "someone kept it on the MCP page"], DONE),
    ("old_runs", st(boot=8, result=2), None, FAILED, "rolled_back",
     ["the new module did not pass; the console went back by itself. Build 266 runs. Nothing to do.", "Cause: the 3-minute timer ran out"],
     A.LedgerStep(A.ROLLBACK, cause="timer")),
    ("old_runs", st(boot=8, result=3), None, FAILED, "rolled_back", ["Cause: the console restarted during the trial"], A.LedgerStep(A.ROLLBACK, cause="boots")),
    ("old_runs", st(boot=8, result=4), None, FAILED, "rolled_back", ["Cause: someone chose Go back"], A.LedgerStep(A.ROLLBACK, cause="page")),
    ("old_runs", st(boot=7), None, FAILED, "not_applied", ["nothing was replaced; the old module runs"], A.LedgerStep(A.CLEAR_OPEN)),
    ("old_runs", st(boot=8), None, FAILED, "old_module_runs", ["the old module, build 266, runs; how it got there is not known. Nothing to do."],
     A.LedgerStep(A.ROLLBACK, cause="unknown")),
    ("restart_owed", st(S.ROLLED_BACK, running=NEW4, build=267), None, FAILED, "restart_owed",
     ["has not restarted, so the new module still runs", "hold POWER until it is off", "Then `--settle`."], A.LedgerStep(A.KEEP_OPEN)),
    ("not_restarted", st(S.APPLIED), None, FAILED, "restart_owed_new",
     ["starts at the next restart", "goes back by itself in about 3 minutes", "Restart, wait 5 minutes, then `--settle`"], A.LedgerStep(A.KEEP_OPEN)),
    ("stuck", st(S.STUCK, running=bytes(4), build=267, stuck=3), None, FAILED, "trial_stuck",
     ["a read-back did not match", "A Keep this module, or X Go back", "rosalina check --sd", "Never run the install first", "until `--clear-stop`"],
     A.LedgerStep(A.STUCK_STOP, reason="the console could not finish an update (a read-back did not match)")),
    ("stuck", st(S.STUCK, running=bytes(4), stuck=6), None, FAILED, "trial_stuck_copies",
     ["two copies of the module", "Restart the console", "Then `--settle`"], A.LedgerStep(A.KEEP_OPEN)),  # m6: no stop flag, nothing to Keep
    ("escaped", st(S.ESCAPED, running=bytes(4)), None, FAILED, "trial_escaped",
     ["L+Y was held at start", "A keeps, X goes back", "before the next restart", "decides by itself"], A.LedgerStep(A.KEEP_OPEN)),
    ("foreign", st(S.NONE, running=bytes.fromhex("01020304")), None, UNKNOWN, "other_module",
     ["neither the old nor the new one", "rosalina check --sd", "update --record-running --set NAME"], A.LedgerStep(A.KEEP_OPEN)),
    ("trial", st(S.PENDING, running=NEW4, build=267, boots=1), None, UNKNOWN, "unsettled", ["not finished", "wait 5 minutes, then `--settle`"], A.LedgerStep(A.KEEP_OPEN)),
    ("trial_bad", st(S.PENDING, running=NEW4, build=267, boots=2), None, UNKNOWN, "unsettled", ["not finished"], A.LedgerStep(A.KEEP_OPEN)),
    ("applying", st(S.APPLYING, running=bytes(4)), None, UNKNOWN, "unsettled",
     ["replacing files now", "do not turn it off", "Wait 5 minutes, then `--settle`"], A.LedgerStep(A.KEEP_OPEN)),
    ("unreadable", st(None), None, UNKNOWN, "state_unread", ["answers but does not say which module runs", "try `--settle` again", "rosalina check --sd"],
     A.LedgerStep(A.KEEP_OPEN)),
    ("silent", None, None, UNKNOWN, "silent", ["nobody knows yet which module runs"], A.LedgerStep(A.KEEP_OPEN)),
]


@pytest.mark.parametrize("view, status, digit, kind, code, words, step", ROWS, ids=[f"{r[0]}-{r[4]}-{i}" for i, r in enumerate(ROWS)])
def test_every_end_has_its_class_code_words_and_ledger_step(view, status, digit, kind, code, words, step):
    shown = A.View(view)
    if status is not None and shown is not A.View.SILENT:
        assert A.classify(status, opened()) is (A.View.OLD_RUNS if view == "old_runs" else shown)
    end = A.end_of(shown, status, digit, opened())
    assert (end.kind, end.code, end.ledger) == (kind, code, step)
    for word in words:
        assert word in end.text, (word, end.text)
    assert not re.search(r"\d+\.\d+\.\d+\.\d+|/Users|/home|/3ds-mcp|~/", end.text)  # no address, no path of the Mac
    assert end.kind is not ResultKind.REFUSED


def test_the_applying_text_never_says_to_cut_the_power():
    end = A.end_of(A.View.APPLYING, st(S.APPLYING, running=bytes(4)), None, opened())
    assert "hold POWER" not in end.text and "turn it off" in end.text  # "do not turn it off"


def test_a_result_byte_equal_to_the_one_before_the_apply_is_no_evidence():
    """m3: a link restart in the same boot (the boot count went up in the ledger's view) keeps byte 137 of an earlier trial."""
    row = opened(before_result=2)
    assert A.old_runs_cause(st(boot=8, result=2), None, row) == "unknown"
    assert A.old_runs_cause(st(boot=8, result=3), None, row) == "boots"  # a different byte is still a cause
    assert A.old_runs_cause(st(boot=8, result=2), None, opened()) == "timer"  # an old ledger (no stored byte) reads as before


def test_restart_owed_never_says_that_the_old_module_runs():
    end = A.end_of(A.View.RESTART_OWED, st(S.ROLLED_BACK, running=NEW4, build=267), None, opened())
    assert "old module runs" not in end.text and "went back by itself" not in end.text


def test_the_failed_check_is_added_when_the_run_knows_it():
    end = A.end_of(A.View.OLD_RUNS, st(boot=8, result=3), None, opened(), failed_check="the link did not come back")
    assert "The check that failed: the link did not come back." in end.text
    bare = A.end_of(A.View.OLD_RUNS, st(boot=8, result=3), None, opened())
    assert "check that failed" not in bare.text
