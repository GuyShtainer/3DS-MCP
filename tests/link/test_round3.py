"""Review M4 fix round 3 (diff check of rounds 1 and 2): s1 (PROGRESS cannot stretch the reply wait past the budget), s2 and d1
(nothing after a send is FAILED or REFUSED), d3 (SELF_REMOVE and ARM take a fresh op id), d5 (n3ds_reboot marks the route table
stale on any UNKNOWN). Scripted console, fast clock, throwaway keys."""

import time

import pytest

from tests.link.scripted import Conn, ScriptedConsole, status_payload
from tests.link.test_routing import Console, anyio_backend, reboot_scenario, rig_for  # noqa: F401 - fixtures and helpers
from tests.link.test_routing import make as routing_make  # noqa: F401
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.server.linktools import SETTLE_MARGIN_S

KEY = bytes(range(10, 42))
SCALE = 200.0


@pytest.fixture
def make():
    made: list[ScriptedConsole] = []
    links: list[link.Link] = []

    def build(scenario):
        console = ScriptedConsole(KEY, scenario)
        made.append(console)
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=link.Clock(SCALE), io_timeout=10.0)
        links.append(lk)
        return console, lk

    yield build
    for lk in links:
        lk.close()
    for console in made:
        console.stop()


def assert_unknown(result):
    assert result.kind is ResultKind.UNKNOWN and result.latches, result


def test_s1_progress_every_5_fake_seconds_cannot_stretch_a_reboot_past_its_budget(make):
    """A command queued behind the worker is answered with PROGRESS only. The wait must end at the budget, not at the 120 s rule."""
    def chatter(conn: Conn, frame):
        end = time.monotonic() + 2.0  # 400 fake seconds at most
        while time.monotonic() < end:
            conn.progress(8, 0, 0, 0)  # a send error ends the loop when the Mac closes
            time.sleep(5 / SCALE)

    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_REBOOT: chatter, frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5))})
        # later connections are dropped after AUTH: the console is down

    _, lk = make(scenario)
    clock = link.Clock(SCALE)
    start = clock.now()
    result = lk.reboot(False, 20.0)
    elapsed = clock.now() - start
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches, result
    assert elapsed <= 20.0 + SETTLE_MARGIN_S, elapsed


def test_s2_an_unexpected_exception_in_a_timer_after_the_send_is_unknown_and_latches(make, monkeypatch):
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload())}))
    client = lk.client()

    def boom(*_a, **_k):
        raise OSError("broken pipe")

    monkeypatch.setattr(client, "call_s", boom)
    assert_unknown(lk.quiet(1000))
    client = lk.client()  # the first failure closed the role: a new client
    monkeypatch.setattr(client, "call_s", boom)
    assert_unknown(lk.keep_awake(1))


@pytest.mark.parametrize("exc", [link.LinkNotPaired, link.LinkInert, link.LinkBadKey])
def test_d1_a_refusal_type_out_of_call_s_after_the_send_is_never_refused(make, monkeypatch, exc):
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload())}))
    client = lk.client()

    def boom(*_a, **_k):
        raise exc("x")

    monkeypatch.setattr(client, "call_s", boom)
    op_id = lk.new_op_id()
    assert_unknown(lk.run(link.Op(op_id, "ARM", frames.T_ARM), frames.encode_arm(op_id, 1)))
    client = lk.client()
    monkeypatch.setattr(client, "call_s", boom)
    assert_unknown(lk.quiet(1000))


def test_d3_self_remove_reads_the_boot_count_fresh(make):
    seen = []
    reads = []

    def status(conn: Conn, frame):
        reads.append(1)
        conn.ok(status_payload(boot=5 if len(reads) == 1 else 7))

    def remove(conn: Conn, frame):
        seen.append(frame.payload)
        conn.ok()

    _, lk = make(lambda c: c.serve({frames.T_STATUS: status, frames.T_SELF_REMOVE: remove}))
    lk.new_op_id()  # a reused Link: its cached boot count (5) is now stale, the console is on boot 7
    lk.self_remove()
    assert seen and int.from_bytes(seen[0][:4], "little") == 7


@pytest.mark.anyio
async def test_d5_reboot_marks_routes_stale_on_any_unknown(routing_make, isolated_env):
    scenario, _ = reboot_scenario(boot_after=7)  # the boot count jumps by two: UNKNOWN boot_count_jump
    rig = rig_for(routing_make(scenario), isolated_env)
    text = await rig.text("n3ds_reboot")
    assert "UNKNOWN" in text and "boot_count_jump" in text, text
    assert rig.table.describe()["redetect_due"]


# ---- round 4 (re-check of round 3): r3-s1, r3-n1, r3-n2 ----------------------------------------------------------------
def test_r3s1_a_reboot_whose_status_and_connect_use_the_budget_is_refused_and_sends_nothing(make):
    seen = []

    def slow_status(conn: Conn, frame):
        time.sleep(0.03)  # 6 fake seconds (under the 10 s silence rule), the budget is 5
        conn.ok(status_payload(boot=5))

    def reboot(conn: Conn, frame):
        seen.append(frame)
        conn.ok()

    _, lk = make(lambda c: c.serve({frames.T_STATUS: slow_status, frames.T_REBOOT: reboot}))
    result = lk.reboot(False, 5.0)
    assert (result.kind, result.code) == (ResultKind.REFUSED, "no_budget") and not result.latches, result
    assert not seen, "a REBOOT frame reached the console"


def test_r3n1_a_reply_already_buffered_when_the_deadline_passes_is_read(make):
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload(boot=5))}))
    client = lk.client()
    past = lk.clock.now() - 100.0
    reply = client.call_s(frames.T_STATUS, b"", silence_s=link.LOST_S, deadline=past)
    assert reply is not None


def test_r3n2_a_reconnect_that_raises_after_a_loss_is_unknown_before_a_loss_it_propagates(make, monkeypatch):
    _, lk = make(lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload())}))
    client = lk.client()

    def lost(*_a, **_k):
        raise link.LinkLost("gone")

    monkeypatch.setattr(client, "call_s", lost)
    real = lk.client
    calls = []

    def flaky(role=frames.ROLE_CONTROL):
        calls.append(1)
        if len(calls) == 1:
            return real(role)
        raise RuntimeError("boom")

    monkeypatch.setattr(lk, "client", flaky)
    assert_unknown(lk.quiet(1000))
    # before any loss the exception is not swallowed into a result
    monkeypatch.setattr(lk, "client", lambda role=frames.ROLE_CONTROL: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        lk.quiet(1000)
