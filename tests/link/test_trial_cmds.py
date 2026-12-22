"""AU4a: UPDATE_APPLY (0x52) and UPDATE_COMMIT (0x53) on the Mac side, against a scripted console that says what each row of the
plan's STATUS table needs (AUTO-UPDATE-PLAN 4.10, 6.2). A fast clock (real time times ``SCALE``), throwaway keys only. Neither frame
may ever be counted twice: every test asserts how many times the console received it."""

import pytest

from tests.link.scripted import Conn, ScriptedConsole, status_payload
from tests.link.waitclock import WaitClock
from threeds_mcp.link import client as link
from threeds_mcp.link import detect, frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import TrialResult as R
from threeds_mcp.link.frames import TrialState as S
from threeds_mcp.link.fsops import FsOps

KEY = bytes(range(10, 42))
SCALE = 20.0  # a 30 s connect window is 1.5 s real: 200 failed the connect under a Mac load of 50+ (measured while writing this)
CAPS = 3 | 1 << 16  # a console with the trial update bit
RUNNING = bytes.fromhex("aabbccdd")  # the sha4 of the build that runs now
NEW = bytes.fromhex("a1b2c3d4")  # the sha4 of the staged build
OTHER = bytes.fromhex("0badf00d")
MODULE_KEY = bytes.fromhex("1122334455667788")
BOOT = 5


def st(state: S | int, *, result: int = 0, boot: int = BOOT, staged: bytes | None = NEW, old: bytes = bytes(4), running: bytes = RUNNING) -> bytes:
    """A 154-byte STATUS payload with the trial fields named. The module sends a zero running sha while it applies (STATE 7), so this
    does too (AU4 review, "tests that prove too little" 3)."""
    if state == S.APPLYING:
        running = bytes(4)
    tail = {"staged_update": 1, "staged_sha4": staged} if staged else {"staged_update": 0}
    trial = {"trial_state": int(state), "trial_result": result, "old_sha4": old, "running_sha4": running}
    return status_payload(boot=boot, tail=tail, trial=trial)


def read(payload: bytes) -> frames.Status:
    return frames.decode_status(payload, trial=True)


class Trial:
    """The console's side. ``rows`` are the STATUS payloads, one per read (the last one repeats); a ``stat`` that is answered
    (OK or not_found) switches them to ``after_stat``. ``apply`` and ``commit`` say what the frame gets: ``drop`` (the
    connection ends: a lost reply), ``ok``, or ``("err", code, detail)``."""

    def __init__(self, *, rows=None, after_stat=None, apply="drop", commit="drop", stat=("ok",), status_down=False, bulk_refused_after_apply=False):
        self.rows = list(rows or [st(S.NONE)])
        self.bulk_refused_after_apply = bulk_refused_after_apply
        self.after_stat = after_stat
        self.apply, self.commit, self.stat_script, self.status_down = apply, commit, list(stat), status_down
        self.applies: list[bytes] = []
        self.commits: list[bytes] = []
        self.stats = 0
        self.seen: list[tuple[int, int]] = []  # (role, frame type) of every frame the console read, in order

    def after_the_loss(self, frame_type: int) -> list[tuple[int, int]]:
        """What the console read after the (single) frame of ``frame_type`` that went unanswered."""
        at = [i for i, (_, kind) in enumerate(self.seen) if kind == frame_type]
        assert len(at) == 1, self.seen
        return self.seen[at[0] + 1:]

    def answer(self, conn: Conn, how) -> None:
        if how == "drop":
            raise ConnectionError
        if how == "ok":
            conn.ok()
        else:
            conn.err(how[1], how[2])

    def status(self, conn: Conn, _frame) -> None:
        if self.status_down:
            raise ConnectionError
        conn.ok(self.rows[0] if len(self.rows) == 1 else self.rows.pop(0))

    def stat_(self, conn: Conn, _frame) -> None:
        self.stats += 1
        how = self.stat_script[0] if len(self.stat_script) == 1 else self.stat_script.pop(0)
        if how[0] == "drop":
            raise ConnectionError
        if how[0] == "busy":
            conn.err(frames.ErrorCode.BUSY, 0)
            return
        if how[0] == "err":
            conn.err(how[1], 0)
            return
        if self.after_stat is not None:
            self.rows = list(self.after_stat)
        if how[0] == "not_found":
            conn.err(frames.ErrorCode.NOT_FOUND, 0)
        else:
            conn.ok(bytes(20))

    def scenario(self, conn: Conn) -> None:
        if self.bulk_refused_after_apply and self.applies and conn.role == frames.ROLE_BULK:
            raise ConnectionError  # the new bulk session cannot be had
        read_frame = conn.read_frame

        def spy():
            frame = read_frame()
            self.seen.append((conn.role, frame.type))
            return frame

        conn.read_frame = spy

        def apply(c, f):
            self.applies.append(f.payload)
            self.answer(c, self.apply)

        def commit(c, f):
            self.commits.append(f.payload)
            self.answer(c, self.commit)

        conn.serve({frames.T_STATUS: self.status, frames.T_FS_STAT: self.stat_, frames.T_UPDATE_APPLY: apply,
                    frames.T_UPDATE_COMMIT: commit})


@pytest.fixture
def make():
    made: list[ScriptedConsole] = []
    links: list[link.Link] = []

    def build(model: Trial, caps: int = CAPS):
        console = ScriptedConsole(KEY, model.scenario, caps=caps)
        made.append(console)
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=5.0, neutral_step=lambda: 3)
        links.append(lk)
        return console, FsOps(lk)

    yield build
    for lk in links:
        lk.close()
    for console in made:
        console.stop()


def before_status(**kw) -> frames.Status:
    return read(st(S.NONE, **kw))


def apply(ops: FsOps, before: frames.Status | None = None, budget_s: float = 60.0):
    return ops.update_apply(NEW, MODULE_KEY, before or before_status(), budget_s=budget_s)


# ---------------------------------------------------------------------------------------------------- a3: each error is FAILED
@pytest.mark.parametrize(("how", "code", "detail"), [
    (("err", frames.ErrorCode.TRIAL, 1), "trial", 1),  # TRIAL_OPEN
    (("err", frames.ErrorCode.IO, 0x103), "trial_stuck", 0x103),  # a step failed and the state is now STUCK
])
def test_a_console_error_on_apply_is_failed_and_never_latches(make, how, code, detail):
    model = Trial(apply=how)
    console, ops = make(model)
    result = apply(ops)
    assert result.kind is ResultKind.FAILED and result.code == code and result.detail == detail and not result.latches, result
    assert model.applies == [NEW + MODULE_KEY] and model.stats == 0  # sent once, and not "settled" by anything else


def test_a_console_error_on_commit_is_failed_and_never_latches(make):
    model = Trial(commit=("err", frames.ErrorCode.TRIAL, 3))
    console, ops = make(model)
    result = ops.update_commit(NEW)
    assert result.kind is ResultKind.FAILED and result.code == "trial" and result.detail == 3 and not result.latches, result
    assert model.commits == [NEW]


def test_an_empty_ok_is_ok(make):
    model = Trial(apply="ok", commit="ok")
    console, ops = make(model)
    assert apply(ops).kind is ResultKind.OK and ops.update_commit(NEW).kind is ResultKind.OK
    assert model.applies == [NEW + MODULE_KEY] and model.commits == [NEW]


# ---------------------------------------------------------------------------------------------------- refusals: nothing is sent
@pytest.mark.parametrize("before", [
    read(st(S.PENDING)),  # a trial is already open
    read(st(S.NONE, running=bytes(4))),  # the console's own hash failed: nothing to compare the old build with
    frames.decode_status(status_payload()),  # a console without the bit: no trial state at all
], ids=["trial open", "running unknown", "no trial fields"])
def test_apply_is_refused_with_nothing_sent_unless_the_trial_state_is_none(make, before):
    model = Trial()
    console, ops = make(model)
    result = apply(ops, before)
    assert result.kind is ResultKind.REFUSED and not result.latches, result
    assert console.connections == [] and model.applies == []


def test_a_key_of_zeros_is_refused_with_nothing_sent(make):
    model = Trial()
    console, ops = make(model)
    result = ops.update_apply(NEW, bytes(8), before_status())
    assert result.kind is ResultKind.REFUSED and result.code == "bad_request" and console.connections == []


def test_no_budget_sends_nothing(make):
    budget_s = 0.0
    model = Trial()
    console, ops = make(model)
    for result in (apply(ops, budget_s=budget_s), ops.update_commit(NEW, budget_s=budget_s)):
        assert result.kind is ResultKind.REFUSED and result.code == "no_budget", result
    assert console.connections == []


# ---------------------------------------------------------------------------------------------------- a4: a lost reply to 0x52
APPLIED_OVER_RUNNING = st(S.APPLIED, old=RUNNING, staged=None)
LOST_APPLY_ROWS = [
    ("restarted", [st(S.NONE, boot=BOOT + 1)], ResultKind.UNKNOWN, "restarted"),
    ("applying then applied", [st(S.APPLYING), APPLIED_OVER_RUNNING], ResultKind.OK, "ok"),
    ("applied over the running build", [APPLIED_OVER_RUNNING], ResultKind.OK, "ok"),
    ("applied over another build", [st(S.APPLIED, old=OTHER, staged=None)], ResultKind.UNKNOWN, "apply_unsettled"),
    ("none and result 5", [st(S.NONE, result=R.NOT_APPLIED)], ResultKind.FAILED, "not_applied"),
    ("stuck", [st(S.STUCK)], ResultKind.FAILED, "trial_stuck"),
    ("pending", [st(S.PENDING)], ResultKind.UNKNOWN, "apply_unsettled"),
    ("none and the stage is another file", [st(S.NONE, staged=OTHER)], ResultKind.UNKNOWN, "apply_unsettled"),
]


@pytest.mark.parametrize(("rows", "kind", "code"), [row[1:] for row in LOST_APPLY_ROWS], ids=[row[0] for row in LOST_APPLY_ROWS])
def test_a_lost_apply_reply_is_settled_by_each_row_of_the_status_table(make, rows, kind, code):
    model = Trial(rows=rows)
    console, ops = make(model)
    result = apply(ops)
    assert result.kind is kind and result.code == code and result.latches is (kind is ResultKind.UNKNOWN), result
    assert len(model.applies) == 1  # never sent again
    assert console.roles.count(frames.ROLE_BULK) == 2  # a fresh bulk session first: its AUTH ends the old one
    assert model.after_the_loss(frames.T_UPDATE_APPLY)[0] == (frames.ROLE_BULK, frames.T_PING)  # ... and a PING on it before any STATUS
    assert model.stats == 0  # no row above is the "NONE with the stage in place" row: no drain check


def test_a_lost_apply_reply_with_no_status_ever_is_unknown(make):
    model = Trial(status_down=True)
    console, ops = make(model)
    result = apply(ops, budget_s=20.0)
    assert result.kind is ResultKind.UNKNOWN and result.code == "apply_unsettled" and result.latches, result
    assert len(model.applies) == 1


# ---------------------------------------------------------------------------------------------------- a5: a late apply, the drain check
def test_a_none_status_is_not_an_answer_until_the_worker_has_answered_a_stat(make):
    """The apply is still running on the worker: STATUS says NONE, then the stat is answered after it, and STATUS says APPLIED."""
    model = Trial(rows=[st(S.NONE)], after_stat=[APPLIED_OVER_RUNNING])
    console, ops = make(model)
    result = apply(ops)
    assert result.kind is ResultKind.OK and result.proof == "status:applied", result
    assert model.stats == 1 and len(model.applies) == 1


@pytest.mark.parametrize("answer", [("ok",), ("not_found",)])
def test_none_before_and_after_the_stat_is_not_applied(make, answer):
    model = Trial(rows=[st(S.NONE)], after_stat=[st(S.NONE)], stat=[answer])
    console, ops = make(model)
    result = apply(ops)
    assert result.kind is ResultKind.FAILED and result.code == "not_applied" and not result.latches, result
    assert model.stats == 1 and len(model.applies) == 1


def test_a_lost_apply_is_never_settled_from_STATUS_on_the_control_session_alone(make):
    """The old bulk session may still be running the apply; without the new session STATUS settles nothing."""
    model = Trial(rows=[APPLIED_OVER_RUNNING], bulk_refused_after_apply=True)
    console, ops = make(model)
    result = apply(ops, budget_s=20.0)
    assert result.kind is ResultKind.UNKNOWN and result.code == "apply_unsettled" and result.latches, result
    assert len(model.applies) == 1


def test_a_stat_that_is_never_answered_is_unknown(make):
    model = Trial(rows=[st(S.NONE)], stat=[("drop",)])
    console, ops = make(model)
    t0 = ops.link.clock.now()
    result = apply(ops)
    assert ops.link.clock.now() - t0 < 30.0  # at once, not after the whole 60 s budget
    assert result.kind is ResultKind.UNKNOWN and result.code == "apply_unsettled" and result.latches, result
    assert model.stats == 1 and len(model.applies) == 1


def test_a_stat_answered_with_another_error_is_unknown(make):
    model = Trial(rows=[st(S.NONE)], stat=[("err", frames.ErrorCode.PERM_OFF)])
    console, ops = make(model)
    result = apply(ops)
    assert result.kind is ResultKind.UNKNOWN and result.code == "apply_unsettled", result


def test_a_busy_stat_is_asked_again(make):
    model = Trial(rows=[st(S.NONE)], after_stat=[APPLIED_OVER_RUNNING], stat=[("busy",), ("ok",)])
    console, ops = make(model)
    result = apply(ops)
    assert result.kind is ResultKind.OK, result
    assert model.stats == 2 and len(model.applies) == 1


def test_a_result_5_that_was_already_there_before_is_not_this_apply(make):
    """``before`` already showed result 5 (an older failed apply): the same byte now proves nothing, so the drain check runs."""
    model = Trial(rows=[st(S.NONE, result=R.NOT_APPLIED)], after_stat=[APPLIED_OVER_RUNNING])
    console, ops = make(model)
    result = apply(ops, read(st(S.NONE, result=R.NOT_APPLIED)))
    assert result.kind is ResultKind.OK, result
    assert model.stats == 1 and len(model.applies) == 1


# ---------------------------------------------------------------------------------------------------- a6: a lost reply to 0x53
LOST_COMMIT_ROWS = [
    ("committed", st(S.NONE, result=R.COMMITTED, running=NEW, staged=None), ResultKind.OK, "ok"),
    ("none but another build runs", st(S.NONE, running=RUNNING, staged=None), ResultKind.UNKNOWN, "commit_unsettled"),
    ("pending", st(S.PENDING, running=NEW), ResultKind.FAILED, "not_committed"),
    ("rollback owed", st(S.ROLLBACK_OWED, running=NEW), ResultKind.FAILED, "rolled_back"),
    ("rolled back", st(S.ROLLED_BACK, running=RUNNING), ResultKind.FAILED, "rolled_back"),
    ("stuck", st(S.STUCK, running=NEW), ResultKind.FAILED, "trial_stuck"),
    ("applying", st(S.APPLYING, running=NEW), ResultKind.UNKNOWN, "commit_unsettled"),
]


@pytest.mark.parametrize(("row", "kind", "code"), [row[1:] for row in LOST_COMMIT_ROWS], ids=[row[0] for row in LOST_COMMIT_ROWS])
def test_a_lost_commit_reply_is_settled_by_each_row_of_the_status_table(make, row, kind, code):
    model = Trial(rows=[row])
    console, ops = make(model)
    result = ops.update_commit(NEW)
    assert result.kind is kind and result.code == code and result.latches is (kind is ResultKind.UNKNOWN), result
    asked_again = code == "not_committed"  # a pending trial is asked once more after a stat on a new bulk session (m2)
    assert model.commits == [NEW] and console.roles.count(frames.ROLE_BULK) == (3 if asked_again else 2)
    assert model.after_the_loss(frames.T_UPDATE_COMMIT)[0] == (frames.ROLE_BULK, frames.T_PING)
    assert (model.stats == 1) is asked_again
    if kind is ResultKind.OK:
        assert result.value == R.COMMITTED  # the result byte


def test_a_commit_still_queued_that_lands_after_the_first_status_is_seen_by_the_second_read(make):
    """m2: the first STATUS shows PENDING, the worker then runs the queued commit; the stat is answered after it, so the read after it decides."""
    committed = st(S.NONE, result=R.COMMITTED, running=NEW, staged=None)
    model = Trial(rows=[st(S.PENDING, running=NEW)], after_stat=[committed])
    console, ops = make(model)
    result = ops.update_commit(NEW)
    assert result.kind is ResultKind.OK and result.code == "ok" and model.stats == 1 and model.commits == [NEW], result


def test_a_commit_check_whose_stat_gets_no_answer_is_unknown_not_not_committed(make):
    model = Trial(rows=[st(S.PENDING, running=NEW)], stat=[("drop",)])
    console, ops = make(model)
    result = ops.update_commit(NEW, budget_s=20.0)
    assert result.kind is ResultKind.UNKNOWN and result.code == "commit_unsettled" and result.latches, result


def test_settle_by_stat_reads_status_after_the_stat_and_gives_none_when_the_stat_is_not_answered(make):
    from threeds_mcp.link.fsops import settle_by_stat

    after = st(S.APPLIED, old=RUNNING, staged=None)
    model = Trial(rows=[st(S.NONE)], after_stat=[after], stat=[("not_found",)])
    console, ops = make(model)
    got = settle_by_stat(ops.link, 20.0)
    assert got is not None and got.trial_state == S.APPLIED and model.stats == 1
    model = Trial(rows=[st(S.NONE)], stat=[("drop",)])
    console, ops = make(model)
    assert settle_by_stat(ops.link, 5.0) is None


def test_a_lost_commit_reply_with_no_status_ever_is_unknown(make):
    model = Trial(status_down=True)
    console, ops = make(model)
    result = ops.update_commit(NEW, budget_s=20.0)
    assert result.kind is ResultKind.UNKNOWN and result.code == "commit_unsettled" and len(model.commits) == 1


# ---------------------------------------------------------------------------------------------------- the capability bit
def test_status_info_reads_the_trial_bytes_only_for_a_console_with_bit_16(make):
    payload = st(S.PENDING)
    for caps, seen in ((CAPS, S.PENDING), (3, None)):
        model = Trial(rows=[payload])
        console, ops = make(model, caps=caps)
        assert ops.status().value.trial_state == seen


def test_the_capability_bit_is_named():
    assert detect.CAP_NAMES[16] == "trial_update" and detect.CAP_TRIAL == 16 and link.CAP_TRIAL_UPDATE == 1 << 16
