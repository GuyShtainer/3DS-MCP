"""Regression tests for the S0 adversarial pre-review (docs/phase1/reviews/S0-PREREVIEW.md): one or more tests
per finding F01-F17, each of which failed on commit ba7ab69."""

import math

import anyio
import pytest

from tests.fakes.calibration import loaded, write_calibration
from tests.server_helpers import PRESS, build, console_specs
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import guard_socket_path
from threeds_mcp.server import app
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.deadlines import ToolBudget, wait_for_budget
from threeds_mcp.server.facade import FenceFacade, PlayOutcome
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.results import Reason, Refused, Unknown, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio


def spec(name, fn, budget=None):
    return ToolSpec(name, fn, Kind.CONSOLE, "", budget or ToolBudget.of(5.0))


def first_line(text: str) -> str:
    return text.split("\n", 1)[0]


# ---------------------------------------------------------------- F01
async def test_f01_timeout_error_raised_by_a_body_after_a_play_still_latches(isolated_env):
    """A TimeoutError from inside a tool (any inner fail_after / socket timeout) is not the gate's own
    deadline: the gate re-raises it raw, with the play already sent, no latch and no abort."""

    async def n3ds_t_inner_timeout(session):
        await session.play(PRESS)
        raise TimeoutError("inner vfile timeout")

    h = build(specs=[spec("n3ds_t_inner_timeout", n3ds_t_inner_timeout)])
    text = await h.text("n3ds_t_inner_timeout")
    assert first_line(text).startswith("LATCH SET") and "UNKNOWN" in text
    assert h.rig.guard.latch_reason is not None or h.rig.guard.pending


# ---------------------------------------------------------------- F02
async def test_f02_latch_survives_a_failed_pending_write(isolated_env):
    """Guard lost during a play AND the pending record cannot be written (disk full, read-only dir):
    the latch then exists nowhere. The call must still end UNKNOWN, and the next call must be refused."""
    h = build()
    guard = h.rig.guard

    def cannot_write(console_id, reason):
        raise OSError(28, "No space left on device")

    guard.latch_pending = cannot_write  # type: ignore[method-assign]
    guard.lose_next_play = True
    try:
        await h.text("n3ds_t_press")
    except Exception:  # noqa: BLE001 - the raw escape is part of the defect, the assertion below is the point
        pass
    guard.reachable = True  # the guard is back, with an empty latch (it never heard about the loss)
    plays_before = len(guard.plays)
    text = await h.text("n3ds_t_press")
    assert "REFUSED latch_set" in text, "an in-process latch must outlive a failed latch-pending write"
    assert len(guard.plays) == plays_before


# ---------------------------------------------------------------- F03
async def test_f03_refusal_between_plays_is_not_reported_as_nothing_sent(isolated_env):
    """The macro's combo play went out; the lease then runs out before play 2. REFUSED means 'nothing sent'
    (results.py) and the plan's B2 says a non-OK after the first combo latches."""
    h = build()
    guard = h.rig.guard

    async def lease_ends(g, number):
        g.lease_s = 0.5

    guard.on_play = lease_ends
    text = await h.text("n3ds_t_macro")
    assert len(guard.plays) == 1
    assert guard.latch_reason is not None or guard.pending, "a packet went out; the session must latch"
    assert "REFUSED lease_short" not in text


# ---------------------------------------------------------------- F04
async def test_f04_unreached_second_play_does_not_erase_the_first(isolated_env):
    """session.played is reset to False when ANY play is not reached, although an earlier play of the same
    tool was sent. A deadline then ends FAILED, with no abort and no latch."""

    async def n3ds_t_two(session):
        await session.play(PRESS)
        try:
            await session.play(PRESS)
        except Refused:
            pass
        await anyio.sleep(30)
        return ok("unreachable")

    h = build(specs=[spec("n3ds_t_two", n3ds_t_two, ToolBudget(0.3, 0.5))])
    guard = h.rig.guard
    real_play = guard.play

    async def second_play_not_reached(script):
        if guard.plays:
            return PlayOutcome(False, "guard unreachable", reached=False)
        return await real_play(script)

    guard.play = second_play_not_reached  # type: ignore[method-assign]
    text = await h.text("n3ds_t_two")
    assert "UNKNOWN deadline" in text and guard.aborts == 1 and guard.latch_reason is not None


# ---------------------------------------------------------------- F05
@pytest.mark.parametrize("how", ["unknown", "guard_lost"])
async def test_f05_every_latch_invalidates_the_context(isolated_env, how):
    """FACADE.md: the context is consumed by 'the gate (on any latch)'. Nothing in server/ calls invalidate."""

    async def n3ds_t_unknown(session):
        await session.play(PRESS)
        raise Unknown(Reason.INTERNAL, "state unknown")

    h = build(specs=[spec("n3ds_t_unknown", n3ds_t_unknown)] + console_specs())
    h.rig.context.set("test_app", "g_frame")
    if how == "unknown":
        await h.call("n3ds_t_unknown")
    else:
        h.rig.guard.lose_next_play = True
        await h.call("n3ds_t_press")
    assert h.rig.context.invalidations >= 1 and h.rig.context.current().name == "unknown"


# ---------------------------------------------------------------- F06
async def test_f06_a_play_made_through_session_console_is_tracked_by_the_gate(isolated_env):
    """ScreensFacade.shot(which) takes no session, so lane V's macro can only reach the guard through
    console.guard.play, which bypasses play()'s re-check and the session.played bookkeeping: a deadline
    then ends FAILED (no abort, no latch) although packets may be flowing."""

    async def n3ds_t_raw_hang(session):
        await session.console.guard.play(PRESS)
        return ok("unreachable")

    h = build(specs=[spec("n3ds_t_raw_hang", n3ds_t_raw_hang, ToolBudget(0.2, 0.5))])
    h.rig.guard.hang = anyio.Event()
    text = await h.text("n3ds_t_raw_hang")
    assert "UNKNOWN deadline" in text and h.rig.guard.aborts == 1 and h.rig.guard.latch_reason is not None


# ---------------------------------------------------------------- F07
async def test_f07_an_unaccepted_calibration_leaves_the_server_inert(isolated_env, monkeypatch):
    """_serve_async logs 'staying inert' when accept_calibration says no, but changes nothing."""
    write_calibration(isolated_env / "st", "")
    seen = {}

    async def refuse(console):
        return False

    original = Registry.build_mcp

    def build_mcp(self):
        seen["names"] = set(self.names())
        return original(self)

    async def no_stdio(server):
        return None

    monkeypatch.setattr(app, "accept_calibration", refuse)
    monkeypatch.setattr(Registry, "build_mcp", build_mcp)
    monkeypatch.setattr(Registry, "serve_stdio", staticmethod(no_stdio))
    await app._serve_async()
    assert seen["names"] <= {"n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_run_start", "n3ds_run_end",
                             "n3ds_neutral", "n3ds_stop", "n3ds_unattended_switch"}, seen["names"]


# ---------------------------------------------------------------- F08
def test_f08_a_console_tool_cannot_be_inert_ok():
    """PLAN 3.1: only status/now/stopwatch/run/neutral/stop exist in an inert server. ToolSpec lets any
    CONSOLE tool opt in with one flag, so one copy-paste puts a live-console tool into the inert server."""

    async def fn(session):
        return ok("")

    with pytest.raises(ValueError):
        ToolSpec("n3ds_x", fn, Kind.CONSOLE, inert_ok=True)


# ---------------------------------------------------------------- F09
async def stub_status(reply: bytes):
    async def serve(stream):
        async with stream:
            await stream.receive(65536)
            await stream.send(reply + b"\n")

    async with await anyio.create_unix_listener(str(guard_socket_path())) as listener:
        async with anyio.create_task_group() as tg:
            tg.start_soon(listener.serve, serve)
            status = await AsyncGuard().status()
            tg.cancel_scope.cancel()
    return status


@pytest.mark.parametrize("lease", ["NaN", "Infinity", "1e999"])
async def test_f09a_a_non_finite_lease_is_not_a_lease(isolated_env, lease):
    reply = ('{"ok": true, "protocol": 2, "bound": true, "latched": false, "lease_s": %s}' % lease).encode()
    status = await stub_status(reply)
    assert status.lease_s is None or math.isfinite(status.lease_s)


async def test_f09b_a_huge_integer_lease_does_not_crash_status(isolated_env):
    """status() is documented 'never raises'; float(10**400) raises OverflowError outside its try."""
    reply = ('{"ok": true, "protocol": 2, "bound": true, "latched": false, "lease_s": %d}' % (10**400)).encode()
    status = await stub_status(reply)
    assert status.lease_s is None or math.isfinite(status.lease_s)


@pytest.mark.parametrize("fields", ['"latched": 1', '"latched": "yes"', '"latch_reason": "macro missed"', '"latched": null, "latch_reason": "x"'])
async def test_f09c_a_malformed_latched_field_does_not_read_as_clear(isolated_env, fields):
    reply = ('{"ok": true, "protocol": 2, "bound": true, "lease_s": 60, %s}' % fields).encode()
    status = await stub_status(reply)
    assert status.latch is not None


# ---------------------------------------------------------------- F10
@pytest.mark.parametrize("cleared", ["RESULTS.md 2026-99-99", "RESULTS.md ٢٠٢٦-١٠-٢٥"])
def test_f10_a_flag_needs_a_real_cleared_stamp(isolated_env, cleared):
    body = f'[flags.camera]\non = true\ncleared = "{cleared}"\n'
    assert loaded(isolated_env / "st", body).flag("camera") is False


# ---------------------------------------------------------------- F11
async def test_f11_a_bad_budget_argument_is_a_refusal_not_a_raw_exception(isolated_env):
    """budget_for(args) runs in Gate._run outside every handler (after the fence record was consumed)."""

    async def body(session):
        return ok("")

    h = build(specs=[spec("n3ds_t_waitfor", body, lambda args: wait_for_budget(9999.0))])
    assert "REFUSED bad_argument" in await h.text("n3ds_t_waitfor")


# ---------------------------------------------------------------- F12
def test_f12_fence_facade_can_match_a_tool_use_id():
    """PLAN 3.2 (R2-M3): 'if the acceptance test finds a tool-use id in _meta, match on it exactly'.
    consume(tool) has no way to receive it, and the gate has no access to the request's _meta."""
    import inspect

    params = [p for p in inspect.signature(FenceFacade.consume).parameters if p != "self"]
    assert len(params) >= 2, params


# ---------------------------------------------------------------- F14
def test_f14_a_hostile_calibration_file_never_raises(isolated_env):
    path = isolated_env / "st" / "calibration.toml"
    path.write_text("a = " + "[" * 20000 + "]" * 20000)
    assert load_calibration(path).inert is True


# ---------------------------------------------------------------- F15
async def test_f15_an_unusable_state_dir_is_a_refusal(isolated_env):
    h = build()
    blocker = isolated_env / "afile"
    blocker.write_text("not a directory")
    h.gate._lock = MachineLock(blocker)  # noqa: SLF001
    assert "REFUSED" in await h.text("n3ds_t_press") and h.rig.guard.plays == []


# ---------------------------------------------------------------- F16
async def test_f16_stop_sends_neutral_without_waiting_for_the_guard(isolated_env):
    """A stuck guard (Ctrl-Z, hung) is the reason to press stop. n3ds_stop awaits guard.abort() (up to 3 s in
    the real client) BEFORE the direct neutral; neutral must go first or concurrently."""
    h = build()

    async def hanging_abort():
        await anyio.sleep(30)
        return True

    h.rig.guard.abort = hanging_abort  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_stop")
        await anyio.sleep(0.3)
        sent = list(h.rig.neutral_calls)
        tg.cancel_scope.cancel()
    assert sent == [3]


# ---------------------------------------------------------------- F17
async def test_f17_a_transcript_failure_after_a_play_does_not_lose_the_result(isolated_env):
    """Gate.run records the result; only OSError/NotImplementedError are caught. A TypeError/ValueError from
    the real transcript (unserialisable args) turns a sent play into a raw exception."""
    h = build()

    def broken_record(entry):
        raise ValueError("not JSON serialisable")

    h.rig.run.record = broken_record  # type: ignore[method-assign]
    text = await h.text("n3ds_t_press")
    assert text.startswith("OK") and len(h.rig.guard.plays) == 1


# ---------------------------------------------------------------- extras from the fix round
def test_tool_use_id_is_read_from_request_meta():
    from types import SimpleNamespace

    from threeds_mcp.server.registry import tool_use_id_of

    ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"claudecode/toolUseId": "toolu_1", "x": 1}))
    assert tool_use_id_of(ctx) == "toolu_1"
    assert tool_use_id_of(None) is None
    assert tool_use_id_of(SimpleNamespace(request_context=SimpleNamespace(meta=None))) is None


async def test_the_fence_receives_the_tool_use_id(isolated_env):
    h = build()
    result = await h.gate.run(h.registry._specs["n3ds_t_press"], {}, _press_body, "toolu_9")  # noqa: SLF001
    assert result.cls.value == "OK" and h.rig.fence.ids == ["toolu_9"]


async def _press_body(session):
    outcome = await session.play(PRESS)
    return ok("pressed") if outcome.ok else ok("")


async def test_a_protocol_3_guard_is_accepted_and_a_protocol_1_guard_refused(isolated_env):
    h = build()
    h.rig.guard.protocol = 3
    assert (await h.text("n3ds_t_press")).startswith("OK")
    h.rig.guard.protocol = 1
    assert "REFUSED guard_too_old" in await h.text("n3ds_t_press")


async def test_the_fake_guard_refuses_like_the_real_one(isolated_env):
    from tests.fakes.guard import FakeGuard

    for kwargs, word in (({"lease_s": None}, "lease"), ({"bound": False}, "bound")):
        outcome = await FakeGuard(**kwargs).play(PRESS)
        assert not outcome.ok and outcome.reached and word in outcome.error
    latched = FakeGuard()
    latched.latch_reason = "x"
    assert not (await latched.play(PRESS)).ok
    busy = FakeGuard()
    busy.hang = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(busy.play, PRESS)
        await anyio.sleep(0.02)
        second = await busy.play(PRESS)
        busy.hang.set()
    assert not second.ok and "busy" in second.error


async def test_shielded_span_finishes_after_a_deadline(isolated_env):
    done = []

    async def n3ds_t_shield(session):
        await session.play(PRESS)
        async with session.shielded():
            await anyio.sleep(0.3)
            done.append(True)
        return ok("")

    h = build(specs=[spec("n3ds_t_shield", n3ds_t_shield, ToolBudget(0.1, 0.5))])
    h.rig.guard.hang = None
    text = await h.text("n3ds_t_shield")
    assert done == [True] and text


def test_lock_holder_is_read_without_taking_the_lock(isolated_env):
    held = MachineLock(isolated_env / "st")
    assert held.acquire() is None
    probe = MachineLock(isolated_env / "st")
    holder = probe.holder()
    assert holder is not None and holder.pid == __import__("os").getpid() and not probe.held
    held.release()
    assert probe.holder() is None
