"""AMENDMENT-1 v3.1 section 6.8 / 17.2 B1 / 17.3 M1: the gate's three additions (slice X3).

1. ``mark_effect_pending(text, reason=...)``: every marked exit latches and answers with the mark's reason (the probe's
   default, ``PROBE_MARKER_UNSURE``, is unchanged).
2. ``mark_state_sent()``: a sticky flag; with it set and no mark out, a late REFUSED (raised or returned) is FAILED with
   the same reason; ``_deadline`` stays FAILED ``DEADLINE``.
3. ``_record_cancelled``: ``state_sent`` and no mark -> FAILED ``CANCELLED``.

Every exit path x {no mark, mark, state_sent only, both}. The result is read from the transcript line (what the gate
recorded), the latch from the fake guard, and ``_stop_input`` from a spy. Nothing here opens a socket.
"""

from __future__ import annotations

from typing import Any

import anyio
import pytest

from tests.server_helpers import PRESS, build
from threeds_mcp.gdb.client import GdbError
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import CallInfo, GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio
MARK = "an effect may be under way here"
R = Reason.PARTIAL_TRANSFER  # a reason the probe never uses: the mark's own


def spec(name: str, fn: Any, budget: ToolBudget | None = None, kind: Kind = Kind.CONSOLE) -> ToolSpec:
    return ToolSpec(name, fn, kind, "", budget or ToolBudget.of(5.0))


class Spy:
    """Counts the gate's ``_stop_input`` calls (the real one still runs)."""

    def __init__(self, h: Any) -> None:
        self.calls: list[tuple[str, bool]] = []
        real = h.gate._stop_input

        async def spy(session: GateSession, why: str, *, latch_when_acknowledged: bool) -> None:
            self.calls.append((why, latch_when_acknowledged))
            await real(session, why, latch_when_acknowledged=latch_when_acknowledged)

        h.gate._stop_input = spy


def apply(session: GateSession, how: str) -> None:
    """The four states of the table: no mark, mark with reason, state_sent only, both."""
    if how in ("mark", "both"):
        session.mark_effect_pending(MARK, reason=R)
    if how in ("sent", "both"):
        session.mark_state_sent()


HOWS = ("none", "mark", "sent", "both")


async def run_one(body: Any, how: str, budget: ToolBudget | None = None) -> tuple[Any, dict[str, Any], Spy]:
    async def n3ds_t_x(session: GateSession) -> ToolResult:
        apply(session, how)
        return await body(session)

    h = build(specs=[spec("n3ds_t_x", n3ds_t_x, budget)])
    spy = Spy(h)
    h.last_text = await h.text("n3ds_t_x")  # type: ignore[attr-defined]
    h.gate.lock.release()  # one state dir per test: free the machine lock for the next harness of the table
    return h, h.rig.run.entries[-1], spy


def assert_no_input(h: Any, spy: Spy) -> None:
    assert spy.calls == [] and h.rig.guard.aborts == 0 and h.rig.guard.plays == [] and h.rig.neutral_calls == []


def assert_unknown_latched(h: Any, entry: dict[str, Any], reason: Reason) -> None:
    assert entry["class"] == "UNKNOWN" and entry["reason"] == reason.value, entry
    assert h.rig.guard.latch_reason, "UNKNOWN must latch"
    assert entry["latch"]


def assert_unlatched(h: Any, entry: dict[str, Any], cls: str, reason: Reason) -> None:
    assert entry["class"] == cls and entry["reason"] == reason.value, entry
    assert h.rig.guard.latch_reason is None and not entry["latch"]


# ---- the mark keeps its reason ------------------------------------------------------------------
def test_the_default_reason_is_the_probes_and_the_mark_replaces_it() -> None:
    session = GateSession.__new__(GateSession)
    session.effect_pending, session.effect_reason, session.state_sent = None, Reason.PROBE_MARKER_UNSURE, False
    session.mark_effect_pending(MARK)
    assert session.effect_pending == MARK and session.effect_reason is Reason.PROBE_MARKER_UNSURE
    session.mark_effect_pending("later step", reason=R)  # a re-mark replaces text and reason
    assert session.effect_pending == "later step" and session.effect_reason is R
    session.clear_effect_pending()
    assert session.effect_pending is None and not session.state_sent
    session.mark_state_sent()
    session.clear_effect_pending()
    assert session.state_sent  # sticky: nothing clears it


@pytest.mark.parametrize("exit_path", ["deadline", "unexpected", "gdb", "raised", "returned_refused", "returned_ok", "returned_failed"])
async def test_the_default_mark_still_answers_probe_marker_unsure(isolated_env: Any, exit_path: str) -> None:
    async def n3ds_t_x(session: GateSession) -> ToolResult:
        session.mark_effect_pending(MARK)  # no reason: today's callers
        match exit_path:
            case "deadline":
                await anyio.sleep_forever()
            case "unexpected":
                raise ZeroDivisionError
            case "gdb":
                raise GdbError("link dropped", Reason.GDB_UNAVAILABLE)
            case "raised":
                raise Refused(Reason.BAD_ARGUMENT, "late")
            case "returned_refused":
                return refused(Reason.BAD_ARGUMENT, "late")
            case "returned_failed":
                return failed(Reason.PLAY_FAILED, "x")
        return ok("fine")

    h = build(specs=[spec("n3ds_t_x", n3ds_t_x, ToolBudget(0.1, 0.5))])
    spy = Spy(h)
    await h.text("n3ds_t_x")
    assert_unknown_latched(h, h.rig.run.entries[-1], Reason.PROBE_MARKER_UNSURE)
    assert_no_input(h, spy)


# ---- every exit path x {none, mark, sent, both} -------------------------------------------------
async def test_deadline(isolated_env: Any) -> None:
    async def body(session: GateSession) -> ToolResult:
        await anyio.sleep_forever()
        raise AssertionError

    for how in HOWS:
        h, entry, spy = await run_one(body, how, ToolBudget(0.1, 0.5))
        if how in ("mark", "both"):
            assert_unknown_latched(h, entry, R)  # the mark's reason, not DEADLINE
        else:
            assert_unlatched(h, entry, "FAILED", Reason.DEADLINE)  # state_sent alone: _deadline stays FAILED
        assert_no_input(h, spy)  # no play: nothing to stop, in any of the four


async def test_unexpected_error(isolated_env: Any) -> None:
    async def body(session: GateSession) -> ToolResult:
        raise ZeroDivisionError

    for how in HOWS:
        h, entry, spy = await run_one(body, how)
        if how in ("mark", "both"):
            assert_unknown_latched(h, entry, R)
        else:
            assert_unlatched(h, entry, "FAILED", Reason.INTERNAL)
        assert_no_input(h, spy)


async def test_gdb_failure(isolated_env: Any) -> None:
    async def body(session: GateSession) -> ToolResult:
        raise GdbError("the link dropped", Reason.DEBUGGER_OFF)

    for how in HOWS:
        h, entry, spy = await run_one(body, how)
        if how in ("mark", "both"):
            assert_unknown_latched(h, entry, R)
        else:
            assert_unlatched(h, entry, "FAILED", Reason.DEBUGGER_OFF)  # the GdbError's own reason, never weakened
        assert_no_input(h, spy)


async def test_halt_expired_is_unknown_with_or_without_state_sent(isolated_env: Any) -> None:
    from threeds_mcp.gdb.client import HaltExpired

    async def body(session: GateSession) -> ToolResult:
        raise HaltExpired(1.0, True)

    for how in ("none", "sent"):
        h, entry, _ = await run_one(body, how)
        assert_unknown_latched(h, entry, Reason.DEADLINE)  # state_sent never turns it into something weaker
    h, entry, _ = await run_one(body, "mark")
    assert_unknown_latched(h, entry, R)


async def test_raised_refused(isolated_env: Any) -> None:
    async def body(session: GateSession) -> ToolResult:
        raise Refused(Reason.BAD_ARGUMENT, "late refusal")

    for how in HOWS:
        h, entry, spy = await run_one(body, how)
        if how in ("mark", "both"):
            assert_unknown_latched(h, entry, R)
            assert "bad_argument: late refusal" in entry_text(h)  # the original reason stays readable
        elif how == "sent":
            assert_unlatched(h, entry, "FAILED", Reason.BAD_ARGUMENT)  # same reason, FAILED, no latch
            assert "after a state change was sent" in entry_text(h)
        else:
            assert_unlatched(h, entry, "REFUSED", Reason.BAD_ARGUMENT)  # today's result
        assert_no_input(h, spy)


async def test_returned_refused(isolated_env: Any) -> None:
    async def body(session: GateSession) -> ToolResult:
        return refused(Reason.NEEDS_CONFIRM, "asked too late")

    for how in HOWS:
        h, entry, spy = await run_one(body, how)
        if how in ("mark", "both"):
            assert_unknown_latched(h, entry, R)
        elif how == "sent":
            assert_unlatched(h, entry, "FAILED", Reason.NEEDS_CONFIRM)
        else:
            assert_unlatched(h, entry, "REFUSED", Reason.NEEDS_CONFIRM)
        assert_no_input(h, spy)


async def test_returned_other_results(isolated_env: Any) -> None:
    """Only a REFUSED changes with ``state_sent``; OK, FAILED and UNKNOWN pass through as today. A mark makes all UNKNOWN."""
    bodies = {
        "ok": (lambda s: ok("done"), "OK", None),
        "failed": (lambda s: failed(Reason.PLAY_FAILED, "no"), "FAILED", Reason.PLAY_FAILED),
        "unknown": (lambda s: unknown(Reason.GUARD_LOST, "lost"), "UNKNOWN", Reason.GUARD_LOST),
    }
    for name, (make, cls, reason) in bodies.items():
        async def body(session: GateSession, make: Any = make) -> ToolResult:
            return make(session)

        for how in HOWS:
            h, entry, spy = await run_one(body, how)
            if how in ("mark", "both"):
                assert_unknown_latched(h, entry, R)
            elif cls == "OK":
                assert entry["class"] == "OK" and h.rig.guard.latch_reason is None, (name, how)
            elif cls == "UNKNOWN":
                assert_unknown_latched(h, entry, Reason.GUARD_LOST)  # every UNKNOWN latches
            else:
                assert_unlatched(h, entry, "FAILED", reason)
            assert_no_input(h, spy)


def entry_text(h: Any) -> str:
    return str(h.last_text)  # the reply the model saw


async def test_a_mark_cleared_before_the_return_leaves_state_sent_in_force(isolated_env: Any) -> None:
    """The cleanup tool clears its mark only when proven; after that a late REFUSED is FAILED (state_sent), not REFUSED."""
    async def body(session: GateSession) -> ToolResult:
        session.mark_state_sent()
        session.mark_effect_pending(MARK, reason=R)
        session.clear_effect_pending()
        return refused(Reason.NEEDS_CONFIRM, "late")

    async def body_ok(session: GateSession) -> ToolResult:
        session.mark_state_sent()
        session.mark_effect_pending(MARK, reason=R)
        session.clear_effect_pending()
        return ok("proven")

    h = build(specs=[spec("n3ds_t_a", body), spec("n3ds_t_b", body_ok)])
    await h.text("n3ds_t_a")
    assert_unlatched(h, h.rig.run.entries[-1], "FAILED", Reason.NEEDS_CONFIRM)
    await h.text("n3ds_t_b")
    assert h.rig.run.entries[-1]["class"] == "OK"


# ---- the unsettled-input exits are never weakened by state_sent ---------------------------------
async def test_after_a_play_state_sent_changes_nothing_a_stop_input_still_runs(isolated_env: Any) -> None:
    async def deadline(session: GateSession) -> ToolResult:
        await session.play(PRESS)
        session.mark_state_sent()
        await anyio.sleep_forever()
        raise AssertionError

    async def raised(session: GateSession) -> ToolResult:
        await session.play(PRESS)
        session.mark_state_sent()
        raise Refused(Reason.BAD_ARGUMENT, "late")

    h = build(specs=[spec("n3ds_t_d", deadline, ToolBudget(0.3, 0.5))])
    spy = Spy(h)
    await h.text("n3ds_t_d")
    assert_unknown_latched(h, h.rig.run.entries[-1], Reason.DEADLINE)  # unsettled input: not FAILED
    assert spy.calls == [("its deadline", True)]
    h.gate.lock.release()
    h = build(specs=[spec("n3ds_t_r", raised)])  # a fresh rig: the first call latched the first one
    await h.text("n3ds_t_r")
    # the play already left the process and nothing settled: UNKNOWN with the refusal's reason, not FAILED
    assert h.rig.run.entries[-1]["class"] == "UNKNOWN" and h.rig.run.entries[-1]["reason"] == "bad_argument"


async def test_a_mark_wins_over_an_unsettled_play_and_stops_no_input(isolated_env: Any) -> None:
    async def body(session: GateSession) -> ToolResult:
        await session.play(PRESS)
        session.mark_effect_pending(MARK, reason=R)
        session.mark_state_sent()
        await anyio.sleep_forever()
        raise AssertionError

    h = build(specs=[spec("n3ds_t_x", body, ToolBudget(0.3, 0.5))])
    spy = Spy(h)
    await h.text("n3ds_t_x")
    assert_unknown_latched(h, h.rig.run.entries[-1], R)
    assert spy.calls == [] and h.rig.guard.aborts == 0  # the plan: no exit of a marked call goes through _stop_input


# ---- the cancel ---------------------------------------------------------------------------------
async def cancelled_call(how: str, *, latch_checkpoint: bool = False) -> tuple[Any, Spy]:
    started = anyio.Event()

    async def n3ds_t_x(session: GateSession) -> ToolResult:
        apply(session, how)
        started.set()
        await anyio.sleep_forever()
        raise AssertionError

    h = build(specs=[spec("n3ds_t_x", n3ds_t_x)])
    spy = Spy(h)
    guard = h.rig.guard
    real_latch = guard.latch

    async def latch_with_a_checkpoint(*args: Any, **kw: Any) -> bool:
        await anyio.sleep(0.01)  # would raise Cancelled here if the latch write were not shielded
        return await real_latch(*args, **kw)

    if latch_checkpoint:
        guard.latch = latch_with_a_checkpoint  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_x")
        await started.wait()
        tg.cancel_scope.cancel()
    assert not h.gate.busy
    h.gate.lock.release()
    return h, spy


async def test_cancel(isolated_env: Any) -> None:
    for how in HOWS:
        h, spy = await cancelled_call(how, latch_checkpoint=True)
        entry = h.rig.run.entries[-1]
        if how in ("mark", "both"):
            assert_unknown_latched(h, entry, R)  # the mark's reason; the latch was written from the shield
            assert "cancelled with an effect pending" in h.rig.guard.latch_reason
        elif how == "sent":
            assert_unlatched(h, entry, "FAILED", Reason.CANCELLED)  # review 3 M1
        else:
            # today, unchanged: the body ran, nothing is proven -> UNKNOWN cancelled, latched
            assert_unknown_latched(h, entry, Reason.CANCELLED)
        assert_no_input(h, spy)


async def test_a_cancel_after_a_play_still_stops_input_whatever_state_sent_says(isolated_env: Any) -> None:
    for how in ("none", "sent"):
        started = anyio.Event()

        async def n3ds_t_x(session: GateSession, how: str = how) -> ToolResult:
            await session.play(PRESS)
            apply(session, how)
            started.set()
            await anyio.sleep_forever()
            raise AssertionError

        h = build(specs=[spec("n3ds_t_x", n3ds_t_x)])
        spy = Spy(h)
        async with anyio.create_task_group() as tg:
            tg.start_soon(h.call, "n3ds_t_x")
            await started.wait()
            tg.cancel_scope.cancel()
        h.gate.lock.release()
        assert spy.calls == [("a cancel", False)] and h.rig.guard.aborts == 1
        # unsettled input whose abort the guard acknowledged: FAILED cancelled, no latch (no lock on cancel, mcp-307)
        entry = h.rig.run.entries[-1]
        assert entry["class"] == "FAILED" and entry["reason"] == "cancelled" and not entry["latch"], entry
        assert h.rig.guard.latch_calls == []


async def test_a_cancel_with_a_mark_and_a_played_input_stops_no_input(isolated_env: Any) -> None:
    started = anyio.Event()

    async def n3ds_t_x(session: GateSession) -> ToolResult:
        await session.play(PRESS)
        session.mark_effect_pending(MARK, reason=R)
        started.set()
        await anyio.sleep_forever()
        raise AssertionError

    h = build(specs=[spec("n3ds_t_x", n3ds_t_x)])
    spy = Spy(h)
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_x")
        await started.wait()
        tg.cancel_scope.cancel()
    assert_unknown_latched(h, h.rig.run.entries[-1], R)
    assert spy.calls == [] and h.rig.guard.aborts == 0


async def test_a_cancel_before_the_body_started_is_still_refused_cancelled(isolated_env: Any) -> None:
    """The gate cannot tell a reads-only body from any other (see the notes: NR ruling 1 is not implemented here)."""
    h = build(specs=[])
    call = CallInfo.new(h.rig.console)
    call.fenced = True
    await h.gate._record_cancelled(spec("n3ds_t_x", None), {}, call)
    assert h.rig.run.entries[-1]["class"] == "REFUSED" and h.rig.run.entries[-1]["reason"] == "cancelled"


async def test_record_cancelled_directly_for_each_state(isolated_env: Any) -> None:
    """``_record_cancelled`` on hand-built sessions: the new branch and the fail-closed marked-but-unlatched branch."""
    s = spec("n3ds_t_x", None)
    for how, want in (
        ("none", ("UNKNOWN", Reason.CANCELLED, True)),
        ("sent", ("FAILED", Reason.CANCELLED, False)),
        ("mark", ("UNKNOWN", R, True)),
        ("both", ("UNKNOWN", R, True)),
    ):
        h = build(specs=[])
        call = CallInfo.new(h.rig.console)
        call.fenced = call.body_started = True
        call.session = session = GateSession(h.gate, s, ToolBudget.of(5.0), call)
        apply(session, how)  # the session is not latched, as if the cancel arrived before ``_cancelled`` ran
        await h.gate._record_cancelled(s, {}, call)
        entry = h.rig.run.entries[-1]
        assert (entry["class"], entry["reason"]) == (want[0], want[1].value), (how, entry)
        assert bool(h.rig.guard.latch_reason) is want[2], how


async def test_a_latched_session_with_state_sent_stays_unknown_in_record_cancelled(isolated_env: Any) -> None:
    """The new branch comes after the latched-or-unsettled one: a latched session is never softened to FAILED."""
    s = spec("n3ds_t_x", None)
    h = build(specs=[])
    call = CallInfo.new(h.rig.console)
    call.fenced = call.body_started = True
    call.session = session = GateSession(h.gate, s, ToolBudget.of(5.0), call)
    session.mark_state_sent()
    session.latched = True
    await h.gate._record_cancelled(s, {}, call)
    assert h.rig.run.entries[-1]["class"] == "UNKNOWN"


# ---- marks set from a worker thread --------------------------------------------------------------
async def test_marks_set_from_a_worker_thread(isolated_env: Any) -> None:
    async def threaded(session: GateSession) -> ToolResult:
        await anyio.to_thread.run_sync(lambda: session.mark_effect_pending(MARK, R))  # put_new's on_sent
        await anyio.to_thread.run_sync(session.mark_state_sent)
        return refused(Reason.BAD_ARGUMENT, "late")

    async def threaded_sent(session: GateSession) -> ToolResult:
        await anyio.to_thread.run_sync(session.mark_state_sent)
        return refused(Reason.BAD_ARGUMENT, "late")

    async def threaded_deadline(session: GateSession) -> ToolResult:
        await anyio.to_thread.run_sync(lambda: session.mark_effect_pending(MARK, R))
        await anyio.sleep_forever()
        raise AssertionError

    h = build(specs=[spec("n3ds_t_a", threaded)])
    await h.text("n3ds_t_a")
    assert_unknown_latched(h, h.rig.run.entries[-1], R)
    h.gate.lock.release()
    h2 = build(specs=[spec("n3ds_t_b", threaded_sent)])
    await h2.text("n3ds_t_b")
    assert_unlatched(h2, h2.rig.run.entries[-1], "FAILED", Reason.BAD_ARGUMENT)
    h2.gate.lock.release()
    h3 = build(specs=[spec("n3ds_t_c", threaded_deadline, ToolBudget(0.2, 0.5))])
    await h3.text("n3ds_t_c")
    assert_unknown_latched(h3, h3.rig.run.entries[-1], R)


async def test_a_latched_call_refuses_the_next_one_before_the_body(isolated_env: Any) -> None:
    """A marked exit writes the latch; the next call is REFUSED at check 5 (the body never runs)."""
    ran: list[str] = []

    async def n3ds_t_a(session: GateSession) -> ToolResult:
        session.mark_effect_pending(MARK, reason=R)
        return ok("claims ok")

    async def n3ds_t_b(session: GateSession) -> ToolResult:
        ran.append("b")
        return ok("b")

    h = build(specs=[spec("n3ds_t_a", n3ds_t_a), spec("n3ds_t_b", n3ds_t_b)])
    await h.text("n3ds_t_a")
    text = await h.text("n3ds_t_b")
    assert ran == [] and "REFUSED latch_set" in text


# ---- SAFETY tools and the transcript -------------------------------------------------------------
async def test_a_safety_tool_is_not_marked_by_the_new_flags_alone(isolated_env: Any) -> None:
    """``n3ds_stop`` / ``n3ds_neutral`` pass only the fence; they never call the new methods, and a returned OK stays OK."""
    async def n3ds_t_safe(session: GateSession) -> ToolResult:
        return ok("safe")

    h = build(specs=[spec("n3ds_t_safe", n3ds_t_safe, kind=Kind.SAFETY)])
    await h.text("n3ds_t_safe")
    assert h.rig.run.entries[-1]["class"] == "OK" and h.rig.guard.latch_reason is None
