"""PLAN 9.3 / PROTOCOL.md 11: the settle rules, against a scripted console that says what each row needs, with a fast clock
(real time times ``SCALE``), so the 60 s rules take about a second. Throwaway keys only."""

import struct
import time

import pytest

from tests.link.waitclock import WaitClock
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from tests.link.scripted import Conn, ScriptedConsole, status_payload

KEY = bytes(range(10, 42))
SCALE = 200.0
OPQ = frames.T_OP_QUERY


@pytest.fixture
def make():
    made: list[ScriptedConsole] = []
    links: list[link.Link] = []

    def build(scenario, **kw):
        console = ScriptedConsole(KEY, scenario, **kw)
        made.append(console)
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=5.0,
                       neutral_step=lambda: 3)  # M5-1 B1: an input DISARM needs a neutral step (here a no-op)
        links.append(lk)
        return console, lk

    yield build
    for lk in links:
        lk.close()
    for console in made:
        console.stop()


def op_reply(state: int, code: int = 0) -> bytes:
    return bytes([state]) + (struct.pack("<H", code) if state == 3 else b"")


def table(state_for, *, status=None, cmd=None):
    """Handlers: OP_QUERY answers ``state_for(n)`` (n counts the questions), STATUS answers ``status``."""
    asked = []

    def query(conn: Conn, frame):
        asked.append(frame.payload)
        conn.ok(op_reply(*state_for(len(asked))))

    handlers = {OPQ: query, frames.T_STATUS: lambda c, f: c.ok(status or status_payload())}
    if cmd:
        handlers.update(cmd)
    return handlers, asked


def lost_reply(conn: Conn, frame):
    raise ConnectionError  # the command arrived, the reply never does


def scenario_for(handlers_first, handlers_next):
    """The first connection (which sends the command) is cut on the command; later ones answer OP_QUERY."""
    def scenario(conn: Conn):
        conn.serve(handlers_first if conn.index == 0 else handlers_next)
    return scenario


def settle_with(make, state_for, *, op_name="ARM", status=None, check=None, reconnect_s=link.RECONNECT_S, frame_type=frames.T_ARM):
    handlers, asked = table(state_for, status=status)
    first = {frame_type: lost_reply, frames.T_STATUS: handlers[frames.T_STATUS]}
    console, lk = make(scenario_for(first, handlers))
    op_id = lk.new_op_id()
    op = link.Op(op_id, op_name, frame_type, check=check, reconnect_s=reconnect_s)
    result = lk.run(op, frames.encode_arm(op_id, 1))
    return result, asked, console, op


@pytest.mark.parametrize(
    ("state", "kind", "code", "proof"),
    [
        (2, ResultKind.OK, "ok", "op_query:done_ok"),
        (0, ResultKind.FAILED, "not_received", "op_query:not_seen"),
        (4, ResultKind.FAILED, "cancelled", "op_query:cancelled"),
        (5, ResultKind.UNKNOWN, "op_unknown", "none"),
    ],
)
def test_lost_reply_row(make, state, kind, code, proof):
    result, asked, _, op = settle_with(make, lambda n: (state,))
    assert (result.kind, result.code, result.proof) == (kind, code, proof)
    assert asked == [op.op_id]  # asked once, with the op's own id
    assert result.latches is (kind is ResultKind.UNKNOWN)


def test_done_error_carries_the_code(make):
    result, *_ = settle_with(make, lambda n: (3, int(frames.ErrorCode.NOT_FOUND)))
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "not_found", "op_query:done_error")


def test_started_with_a_true_check_is_ok(make):
    result, *_ = settle_with(make, lambda n: (1,), check=lambda lk: True)
    assert (result.kind, result.proof) == (ResultKind.OK, "check")


def test_started_with_a_false_check_is_failed(make):
    result, *_ = settle_with(make, lambda n: (1,), check=lambda lk: False)
    assert (result.kind, result.code) == (ResultKind.FAILED, "not_in_place")


@pytest.mark.parametrize("check", [None, lambda lk: None])
def test_started_without_proof_is_unknown(make, check):
    result, *_ = settle_with(make, lambda n: (1,), check=check)
    assert result.kind is ResultKind.UNKNOWN and result.latches


def test_started_waits_while_a_job_runs(make):
    jobs = [status_payload(job=8), status_payload(job=8), status_payload(job=0)]
    seen = []

    def status(conn, frame):
        seen.append(1)
        conn.ok(jobs[min(len(seen) - 1, 2)])

    handlers, _ = table(lambda n: (1,))
    handlers[frames.T_STATUS] = status
    console, lk = make(scenario_for({frames.T_ARM: lost_reply, frames.T_STATUS: status}, handlers))
    op_id = lk.new_op_id()
    seen.clear()
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM, check=lambda _l: True), frames.encode_arm(op_id, 1))
    assert result.kind is ResultKind.OK and len(seen) == 4  # N5: one more OP_QUERY (and STATUS) after the job ends


def test_pending_is_asked_again_for_60_fake_seconds_then_unknown(make):
    clock, started = WaitClock(), time.monotonic()
    began = clock.now()
    result, asked, *_ = settle_with(make, lambda n: (6,))
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "pending_timeout") and result.latches
    assert 20 <= len(asked) <= 62  # about once a fake second (less when a query costs fake time)
    assert link.PENDING_S <= clock.now() - began <= link.PENDING_S + 3 * link.POLL_S
    assert time.monotonic() - started < 50  # it ran on the test's clock, not for a real minute


def test_pending_that_resolves_is_settled_by_the_answer(make):
    result, asked, *_ = settle_with(make, lambda n: (6,) if n < 4 else (2,))
    assert result.kind is ResultKind.OK and len(asked) == 4


def test_no_reconnect_is_unknown(make):
    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_ARM: lost_reply, frames.T_STATUS: lambda c, f: c.ok(status_payload())})
        else:
            return  # every later connection is dropped after AUTH
    console, lk = make(scenario)
    op_id = lk.new_op_id()
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM), frames.encode_arm(op_id, 1))
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect") and result.latches


def test_busy_at_reconnect_is_retried(make):
    handlers, asked = table(lambda n: (2,))

    def scenario(conn: Conn):
        conn.serve({frames.T_ARM: lost_reply, frames.T_STATUS: handlers[frames.T_STATUS]} if conn.index == 0 else handlers)

    console, lk = make(scenario)
    op_id = lk.new_op_id()
    console.busy_auths = 3  # the old session still holds the role for the next three AUTHs
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM), frames.encode_arm(op_id, 1))
    assert result.kind is ResultKind.OK and console.busy_auths == 0


def test_error_reply_is_failed_with_its_code(make):
    def scenario(conn: Conn):
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()), frames.T_ARM: lambda c, f: c.err(frames.ErrorCode.BUSY)})
    _, lk = make(scenario)
    op_id = lk.new_op_id()
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM), frames.encode_arm(op_id, 1))
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "busy", "console_reply")


def test_unknown_error_code_is_unknown(make):
    def scenario(conn: Conn):
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()), frames.T_ARM: lambda c, f: c.err(200)})
    _, lk = make(scenario)
    op_id = lk.new_op_id()
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM), frames.encode_arm(op_id, 1))
    assert result.kind is ResultKind.UNKNOWN and result.latches


def test_arm_reply_states(make):
    def scenario(conn: Conn):
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()),
                    frames.T_ARM: lambda c, f: c.ok(struct.pack("<BiBi", 1, 0, 3, -5))})
    _, lk = make(scenario)
    result = lk.arm(3)
    assert (result.kind, result.code) == (ResultKind.FAILED, "arm_failed")
    assert result.value == ((1, 0), (3, -5))


def test_op_id_is_made_from_status(make):
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload(boot=9, line=77))}))
    op_id = lk.new_op_id()
    assert op_id[:8] == struct.pack("<II", 9, 77) and len(op_id) == 16


def test_read_only_lost_reply_is_failed_never_unknown(make):
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lost_reply}))
    result = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status())
    assert (result.kind, result.code) == (ResultKind.FAILED, "link_lost") and not result.latches


def test_not_paired_is_refused(make):
    console, lk = make(None)
    console.key = b""  # no key: HELLO_R flag 0 clear
    result = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status())
    assert result.kind is ResultKind.REFUSED and result.code == "not_paired"


def test_unreachable_is_failed_nothing_sent():
    lk = link.Link(link.LinkTarget("127.0.0.1", KEY, 1), connect_timeout=0.5)
    result = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status())
    assert result.kind is ResultKind.FAILED and result.code == "unreachable"


# ---- the three roles, reconnect
def test_three_roles_are_three_connections(make):
    console, lk = make(lambda c: c.serve({}))
    for role in (frames.ROLE_CONTROL, frames.ROLE_BULK, frames.ROLE_STREAM):
        lk.client(role).ping()
    assert sorted(console.roles) == [1, 2, 3]
    assert lk.client(1) is lk.client(1)


def test_dead_connection_is_replaced(make):
    console, lk = make(lambda c: c.serve({}))
    first = lk.client()
    first.ping()
    console.connections[0].sock.close()
    lk.clock.sleep(link.IDLE_PING_S + 1)  # idle long enough to be pinged first
    second = lk.client()
    second.ping()
    assert second is not first and console.roles == [1, 1]


def test_keepalive_closes_a_dead_one(make):
    console, lk = make(lambda c: c.serve({}))
    lk.client().ping()
    console.connections[0].sock.close()
    time.sleep(0.05)
    lk.keepalive()
    assert not lk._clients  # forgotten, reconnected on next use


# ---- liveness
def test_60_seconds_without_a_frame_is_a_lost_connection(make):
    def scenario(conn: Conn):
        conn.read_frame()
        conn.hold(1000)  # never answers
    _, lk = make(scenario)
    client = lk.client()
    clock, t0 = WaitClock(), time.monotonic()
    began = clock.now()
    with pytest.raises(link.LinkLost):
        client.call_s(frames.T_STATUS, b"")
    assert link.LOST_S <= clock.now() - began <= link.LOST_S + 2 * link.POLL_S
    assert time.monotonic() - t0 < 50  # not a real minute


def test_progress_frames_keep_the_connection_alive(make):
    def slow(conn: Conn, frame):
        for _ in range(8):  # eight fake 20 s gaps: 160 s in all, each under the 60 s silence
            conn.hold(20)
            conn.progress(8, 1, 10, 3)
        conn.ok(b"x")
    _, lk = make(lambda c: c.serve({frames.T_SELFTEST: slow}))
    assert lk.client().call_s(frames.T_SELFTEST, b"\0" * 21) == b"x"
    assert lk.client().last_progress.call_seconds == 3


def test_call_over_120_seconds_is_closed_and_settled(make):
    def stall(conn: Conn, frame):
        conn.progress(8, 0, 0, 121)  # one SD call has now run 121 s
        conn.hold(1000)
    handlers, _ = table(lambda n: (1,))
    first = {frames.T_SELFTEST: stall, frames.T_STATUS: handlers[frames.T_STATUS]}
    _, lk = make(scenario_for(first, {**handlers, frames.T_STATUS: lambda c, f: c.ok(status_payload(job=8, call_seconds=125))}))
    result = lk.selftest(0x11, 300)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "stalled") and result.latches


# ---- review M4 S3, S4, N5: ARM / DISARM / SELF_REMOVE settle per PROTOCOL.md 11 (v3.3) ------------------------------------
def arm_status(inp=None, dbg=None, boot=5, job=0, short=False):
    if short:
        return status_payload(boot=boot, job=job)
    tail = {"input_arm": 0xFF if inp is None else inp, "debugger_arm": 0xFF if dbg is None else dbg}
    return status_payload(boot=boot, job=job, tail=tail)


def lost_command(make, run, ftype, queries, statuses):
    """Every connection cuts on the command and answers OP_QUERY from ``queries`` (a list, the last repeats) and STATUS from
    ``statuses`` (a list read after the op id's own STATUS at boot 5, the last repeats)."""
    asked, read = [], []

    def query(conn, frame):
        asked.append(1)
        conn.ok(op_reply(*queries[min(len(asked) - 1, len(queries) - 1)]))

    def status(conn, frame):
        read.append(1)
        conn.ok(statuses[min(len(read) - 1, len(statuses) - 1)])

    statuses = [status_payload()] + list(statuses)  # the first STATUS is the op id's
    table_ = {ftype: lost_reply, OPQ: query, frames.T_STATUS: status}
    _, lk = make(lambda conn: conn.serve(table_))  # every connection cuts the command and answers the rest
    return run(lk), asked, read


@pytest.mark.parametrize(
    ("byte", "kind", "word"),
    [(0, ResultKind.FAILED, "off at the check"), (2, ResultKind.OK, ""), (1, ResultKind.OK, "already on")],
)
def test_arm_input_done_ok_after_a_lost_reply_is_read_from_byte_110(make, byte, kind, word):
    result, *_ = lost_command(make, lambda lk: lk.arm(1), frames.T_ARM, [(2,)], [arm_status(inp=byte)])
    assert result.kind is kind, result
    if kind is ResultKind.FAILED:
        assert word in result.message and "the start failed" not in result.message
        assert not result.latches
    if word and kind is ResultKind.OK:
        assert word in result.message


@pytest.mark.parametrize("status", [arm_status(inp=None), arm_status(short=True)])
def test_arm_done_ok_with_an_unreadable_byte_is_unknown_and_latches(make, status):
    result, *_ = lost_command(make, lambda lk: lk.arm(1), frames.T_ARM, [(2,)], [status])
    assert result.kind is ResultKind.UNKNOWN and result.latches, result


@pytest.mark.parametrize(
    ("byte", "kind", "word"),
    [(2, ResultKind.FAILED, "still on"), (0, ResultKind.OK, ""), (1, ResultKind.OK, "not ours")],
)
def test_disarm_debugger_done_ok_after_a_lost_reply_is_read_from_byte_111(make, byte, kind, word):
    result, *_ = lost_command(make, lambda lk: lk.arm(2, disarm=True), frames.T_DISARM, [(2,)], [arm_status(dbg=byte)])
    assert result.kind is kind, result
    if word:
        assert word in result.message


def test_arm_started_then_done_ok_on_the_next_query_is_ok(make):
    result, asked, _ = lost_command(make, lambda lk: lk.arm(1), frames.T_ARM, [(1,), (2,)], [arm_status(inp=2)])
    assert result.kind is ResultKind.OK, result
    assert len(asked) == 2


def test_arm_started_on_a_newer_boot_is_unknown(make):
    result, *_ = lost_command(make, lambda lk: lk.arm(1), frames.T_ARM, [(1,)], [arm_status(inp=2, boot=6)])
    assert result.kind is ResultKind.UNKNOWN and result.latches, result


def test_self_remove_started_then_done_ok_is_ok(make):
    result, asked, _ = lost_command(make, lambda lk: lk.self_remove(), frames.T_SELF_REMOVE, [(1,), (2,)], [status_payload()])
    assert result.kind is ResultKind.OK, result
    assert len(asked) == 2


def test_self_remove_started_on_a_newer_boot_with_the_fork_answering_is_failed(make):
    result, *_ = lost_command(make, lambda lk: lk.self_remove(), frames.T_SELF_REMOVE, [(1,)], [status_payload(boot=6)])
    assert result.kind is ResultKind.FAILED and not result.latches, result


def test_a_started_op_whose_job_ends_is_asked_once_more_before_the_check(make):
    """N5: `started`, the job runs and then ends: one more OP_QUERY (it often says done ok) before the check runs."""
    checked = []

    def check(_lk):
        checked.append(1)
        return False

    result, asked, _ = lost_command(
        make, lambda lk: _run_selftest(lk, check), frames.T_SELFTEST, [(1,), (1,), (2,)],
        [status_payload(job=8), status_payload(job=0), status_payload(job=0)],
    )
    assert result.kind is ResultKind.OK and result.proof == "op_query:done_ok", result
    assert len(asked) == 3 and not checked


def _run_selftest(lk, check):
    op_id = lk.new_op_id()
    return lk.run(link.Op(op_id, "SELFTEST", frames.T_SELFTEST, check=check), frames.encode_selftest(op_id, 0x11, 1))


# ---- review M4 d4: both services in one ARM / DISARM ---------------------------------------------------------------------
@pytest.mark.parametrize("disarm", [False, True])
def test_both_services_an_unreadable_byte_wins_over_a_failed_one(make, disarm):
    bad = 2 if disarm else 0
    ftype = frames.T_DISARM if disarm else frames.T_ARM
    result, *_ = lost_command(make, lambda lk: lk.arm(3, disarm=disarm), ftype, [(2,)], [arm_status(inp=None, dbg=bad)])
    assert result.kind is ResultKind.UNKNOWN and result.latches, result


@pytest.mark.parametrize("disarm", [False, True])
def test_both_services_one_failed_names_only_the_debugger(make, disarm):
    good, bad = (0, 2) if disarm else (2, 0)
    ftype = frames.T_DISARM if disarm else frames.T_ARM
    result, *_ = lost_command(make, lambda lk: lk.arm(3, disarm=disarm), ftype, [(2,)], [arm_status(inp=good, dbg=bad)])
    assert result.kind is ResultKind.FAILED and not result.latches, result
    assert "debugger" in result.message and "input" not in result.message
