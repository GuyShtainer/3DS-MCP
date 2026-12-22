"""Review M9 re-check: the budget remainder. R-S5 (a slow connect inside a timer's budget), nits r6 (no_budget, a connect-time loss,
the budget checks in the pending and running loops), r8 (net release refused before the send), r9 (no_budget is a DEADLINE
reason) and r10 (the reboot's budget). Scripted console, fast clock, throwaway keys."""

import socket
import time

import pytest

from tests.link.waitclock import WaitClock
from tests.link.scripted import Conn, ScriptedConsole, status_payload
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.server.linktools import REBOOT_BUDGET, SETTLE_MARGIN_S, TIMER_BUDGET
from threeds_mcp.server.results import Reason
from threeds_mcp.server.routing import settled_result

KEY = bytes(range(10, 42))
SCALE = 200.0


class SlowHello(ScriptedConsole):
    """Answers HELLO only ``delay_s`` clock seconds after it was sent."""

    delay_s = 0.0
    scale = SCALE

    def _hello(self, conn: Conn) -> None:
        conn.hold(self.delay_s)
        super()._hello(conn)


@pytest.fixture
def make():
    made: list[ScriptedConsole] = []
    links: list[link.Link] = []

    def build(scenario, *, cls=ScriptedConsole, delay_s=0.0, io_timeout=10.0, scale=SCALE):
        console = cls(KEY, scenario)
        console.delay_s = delay_s
        console.scale = scale
        made.append(console)
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(scale), io_timeout=io_timeout)
        links.append(lk)
        return console, lk

    yield build
    for lk in links:
        lk.close()
    for console in made:
        console.stop()


def silent_quiet(conn: Conn) -> None:
    conn.serve({frames.T_QUIET: lambda c, f: c.hold(1000), frames.T_STATUS: lambda c, f: c.ok(status_payload())})


# ---- R-S5 -------------------------------------------------------------------------------------------------------------
def test_margin_is_one_slow_connect_one_reply_and_a_poll():
    assert SETTLE_MARGIN_S == link.CONNECT_TIMEOUT_S + 3 * link.IO_TIMEOUT_S + link.POLL_S == 34.0
    assert TIMER_BUDGET.deadline_s >= 2 * link.LOST_S + link.RECONNECT_S + SETTLE_MARGIN_S
    # nit r2-4: a slow first connect must not cut the reboot's 120 s window
    assert REBOOT_BUDGET.deadline_s >= link.RECONNECT_REBOOT_S + 45.0 + SETTLE_MARGIN_S


def test_reboot_proof_names_a_budget_cut_no_reconnect_in_budget(make, monkeypatch):
    """nit r2-3: the proof path uses the same _clipped test as settle."""
    _, lk = make(silent_quiet)
    clock = lk.clock

    def unsettled(op, started):
        raise link._Unsettled("no link")

    monkeypatch.setattr(lk, "_settle_reboot", unsettled)
    clipped = link.Op(b"x" * 16, "REBOOT", frames.T_REBOOT, reconnect_s=120.0, reboot=True, budget_end=clock.now() - 1.0)
    assert lk._reboot_proof(clipped).code == "no_reconnect_in_budget"
    open_ = link.Op(b"y" * 16, "REBOOT", frames.T_REBOOT, reconnect_s=120.0, reboot=True, budget_end=clock.now() + 1000.0)
    assert lk._reboot_proof(open_).code == "no_reconnect"


def test_slow_hello_near_the_end_of_the_budget_still_ends_by_the_budget(make):
    """HELLO answered after 7 s, a budget of 10 s, and no reply to the command: the silence is counted after the connect (3 s
    left), so the whole call ends at the budget. With the silence fixed before the connect it ended about 7 s after it."""
    # scale 20 (not 200): the 3 s of slack is 150 ms of real time, so a loaded Mac cannot eat it
    _, lk = make(silent_quiet, cls=SlowHello, delay_s=7.0, scale=20.0)
    clock = WaitClock(20.0)
    start = clock.now()
    result = lk.quiet(5, 10.0)
    elapsed = clock.now() - start
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches
    assert elapsed <= 10.0 + 3 * link.POLL_S, elapsed


def test_a_connect_that_uses_the_whole_budget_sends_nothing(make):
    # io_timeout 20: the connect (HELLO after 9 s) succeeds and uses the 8 s budget, so this is the post-connect branch
    got: list[int] = []

    def recording(conn: Conn) -> None:
        try:
            while True:
                got.append(conn.read_frame().type)
        except Exception:  # the Mac closed
            return

    console, lk = make(recording, cls=SlowHello, delay_s=9.0, io_timeout=20.0)
    result = lk.quiet(5, 8.0)
    assert (result.kind, result.code) == (ResultKind.REFUSED, "no_budget"), result
    assert not result.latches
    lk.close()
    console.stop()  # the console thread has stopped reading before `got` is checked
    assert frames.T_QUIET not in got, "the console received a QUIET frame"


# ---- nit r6 -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("call", [lambda lk: lk.quiet(5, 0.0), lambda lk: lk.keep_awake(5, 0.0)])
def test_timer_with_no_budget_is_refused_no_budget_and_sends_nothing(make, call):
    console, lk = make(silent_quiet)
    result = call(lk)
    assert (result.kind, result.code, result.proof) == (ResultKind.REFUSED, "no_budget", "nothing_sent")
    assert console.connections == []


def test_a_loss_at_connect_time_is_failed_nothing_sent(make):
    """The console takes the TCP connection and closes it before HELLO_R: nothing was sent, so FAILED link_lost."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    try:
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, server.getsockname()[1]), clock=WaitClock(SCALE), io_timeout=2.0)
        import threading

        def closer():
            while True:
                try:
                    sock, _ = server.accept()
                except OSError:
                    return
                sock.close()

        threading.Thread(target=closer, daemon=True).start()
        result = lk.quiet(5)
        assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "link_lost", "nothing_sent")
        assert not result.latches
    finally:
        server.close()


def test_pending_forever_is_cut_by_the_budget_not_by_the_60_s_rule(make):
    """The pending loop checks the caller's budget: UNKNOWN no_reconnect_in_budget at 20 s, well before ``pending_timeout``."""
    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_NET_RELEASE: lambda c, f: (_ for _ in ()).throw(ConnectionError()), frames.T_STATUS: lambda c, f: c.ok(status_payload())})
        else:
            conn.serve({frames.T_OP_QUERY: lambda c, f: c.ok(bytes([6])), frames.T_STATUS: lambda c, f: c.ok(status_payload())})

    _, lk = make(scenario)
    clock = WaitClock(SCALE)
    start = clock.now()
    result = lk.net_release(1, 20.0)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches
    assert clock.now() - start < 30.0


def test_a_job_that_runs_forever_is_cut_by_the_budget(make):
    """The running loop checks the caller's budget too: a started op whose job never ends is UNKNOWN at the budget."""
    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_NET_RELEASE: lambda c, f: (_ for _ in ()).throw(ConnectionError()), frames.T_STATUS: lambda c, f: c.ok(status_payload())})
        else:
            conn.serve({frames.T_OP_QUERY: lambda c, f: c.ok(bytes([1])), frames.T_STATUS: lambda c, f: c.ok(status_payload(job=8))})

    _, lk = make(scenario)
    clock = WaitClock(SCALE)
    start = clock.now()
    result = lk.net_release(1, 20.0)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches
    assert clock.now() - start < 30.0


# ---- nits r8, r9 ------------------------------------------------------------------------------------------------------
def test_net_release_with_no_budget_is_refused_before_the_send(make):
    console, lk = make(silent_quiet)
    result = lk.net_release(1, 0.0)
    assert (result.kind, result.code, result.proof) == (ResultKind.REFUSED, "no_budget", "nothing_sent")
    assert console.connections == []


def test_no_budget_maps_to_the_deadline_reason():
    result = settled_result(link._refused("no_budget", "the tool's time is used up"), "quiet 5 s")
    assert result.reason is Reason.DEADLINE


# ---- nit r10 ----------------------------------------------------------------------------------------------------------
def test_reboot_with_no_budget_is_refused_before_the_send(make):
    console, lk = make(silent_quiet)
    result = lk.reboot(False, 0.0)
    assert (result.kind, result.code) == (ResultKind.REFUSED, "no_budget")
    assert console.connections == []


def test_reboot_that_never_shows_a_new_boot_ends_at_the_budget_not_at_120_s(make):
    def scenario(conn: Conn):
        conn.serve({frames.T_REBOOT: lambda c, f: c.ok(), frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)),
                    frames.T_OP_QUERY: lambda c, f: c.ok(bytes([6]))})

    _, lk = make(scenario)
    clock = WaitClock(SCALE)
    start = clock.now()
    result = lk.reboot(False, 20.0)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches
    assert clock.now() - start < 30.0


# ---- review M4 S1, S2 -------------------------------------------------------------------------------------------------
def test_reboot_that_takes_the_command_and_never_answers_ends_at_the_budget(make):
    """S1: the reply wait is cut at the tool's budget. The console takes REBOOT and goes quiet (it is resetting); the wait
    used to run the full 60 s of silence, past the budget and past the guard lease."""
    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_REBOOT: lambda c, f: c.hold(1000), frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5))})
        # later connections are dropped after AUTH: the console is down

    _, lk = make(scenario)
    clock = WaitClock(SCALE)
    start = clock.now()
    result = lk.reboot(False, 20.0)
    elapsed = clock.now() - start
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches
    assert elapsed <= 20.0 + SETTLE_MARGIN_S, elapsed
    assert elapsed < link.LOST_S, elapsed  # the 60 s silence rule did not run its course


def test_an_exception_from_a_check_after_started_is_unknown_and_latches(make):
    """S2: a check that raises ValueError after the console said `started` must not escape (it ended FAILED INTERNAL)."""
    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_ARM: lambda c, f: (_ for _ in ()).throw(ConnectionError()), frames.T_STATUS: lambda c, f: c.ok(status_payload())})
        else:
            conn.serve({frames.T_OP_QUERY: lambda c, f: c.ok(bytes([1])), frames.T_STATUS: lambda c, f: c.ok(status_payload())})

    def bad_check(_lk):
        raise ValueError("cannot decode the proof")

    _, lk = make(scenario)
    op_id = lk.new_op_id()
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM, check=bad_check), frames.encode_arm(op_id, 1))
    assert result.kind is ResultKind.UNKNOWN and result.latches, result


def test_an_oserror_after_the_send_is_unknown_and_latches(make, monkeypatch):
    """S2: an unwrapped socket error after the frame went out may mean the command ran."""
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload())}))
    op_id = lk.new_op_id()
    client = lk.client()

    def boom(*_a, **_k):
        raise OSError("broken pipe")

    monkeypatch.setattr(client, "call_s", boom)
    result = lk.run(link.Op(op_id, "ARM", frames.T_ARM), frames.encode_arm(op_id, 1))
    assert result.kind is ResultKind.UNKNOWN and result.latches, result
