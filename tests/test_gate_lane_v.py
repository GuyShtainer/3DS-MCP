"""Gate additions of lane V: bounded ``shielded``, ``settle``, ``play(lease_required_s=)`` and ``note_input`` from ``play``."""

import anyio
import pytest

from tests.fakes.context import FakeContext
from tests.server_helpers import PRESS, build
from threeds_mcp.screens.context import HOME, TEST_APP, ContextTracker
from threeds_mcp.script import Step
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, Refused, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio


def spec(name, fn, budget=None):
    return ToolSpec(name, fn, Kind.CONSOLE, "", budget or ToolBudget.of(5.0))


# ---- shielded(limit_s) -------------------------------------------------------------------------------------------
async def test_shielded_is_bounded_and_reports_the_expiry(isolated_env):
    seen = {}

    async def n3ds_t_shield(session):
        async with session.shielded(0.1) as bound:
            await anyio.sleep_forever()
        seen["caught"] = bound.cancelled_caught
        return ok("after")

    h = build(specs=[spec("n3ds_t_shield", n3ds_t_shield)])
    with anyio.fail_after(3):
        text = await h.text("n3ds_t_shield")
    assert text.startswith("OK") and seen["caught"] is True
    assert not h.gate.busy


async def test_shielded_still_shields_a_cancel_inside_its_limit(isolated_env):
    finished = []

    async def n3ds_t_shield(session):
        async with session.shielded(2.0):
            await anyio.sleep(0.2)
            finished.append("inside")
        return ok("after")

    h = build(specs=[spec("n3ds_t_shield", n3ds_t_shield, ToolBudget.of(0.05))])
    await h.text("n3ds_t_shield")  # the 0.05 s deadline fires while the shield runs
    assert finished == ["inside"]


# ---- settle() -----------------------------------------------------------------------------------------------------
async def test_a_refusal_after_a_play_latches_unless_the_session_settled(isolated_env):
    async def unsettled(session):
        await session.play(PRESS)
        raise Refused(Reason.BAD_ARGUMENT, "late refusal")

    async def settled(session):
        await session.play(PRESS)
        session.settle("menu closed")
        assert session.played and session.settled  # played stays sticky
        raise Refused(Reason.BAD_ARGUMENT, "late refusal")

    async def settled_then_played_again(session):
        await session.play(PRESS)
        session.settle("menu closed")
        await session.play(PRESS)
        raise Refused(Reason.BAD_ARGUMENT, "late refusal")

    h = build(specs=[spec("n3ds_t_a", unsettled), spec("n3ds_t_b", settled), spec("n3ds_t_c", settled_then_played_again)])
    text = await h.text("n3ds_t_b")
    assert text.startswith("REFUSED") and h.rig.guard.latch_reason is None and not h.rig.guard.pending
    text = await h.text("n3ds_t_c")  # a new play makes it unsettled again
    assert "UNKNOWN" in text and h.rig.guard.latch_reason is not None


async def test_a_deadline_after_settle_does_not_latch(isolated_env):
    async def slow_pull(session):
        await session.play(PRESS)
        session.settle("menu closed")
        await anyio.sleep(5)
        return ok("unreachable")

    h = build(specs=[spec("n3ds_t_slow", slow_pull, ToolBudget(0.3, 0.5))])
    text = await h.text("n3ds_t_slow")
    assert "FAILED deadline" in text and h.rig.guard.aborts == 0 and h.rig.guard.latch_reason is None


# ---- play(lease_required_s=) -------------------------------------------------------------------------------------
async def test_play_takes_its_own_lease_requirement(isolated_env):
    results = {}

    async def n3ds_t_lease(session):
        await session.play(PRESS)
        session.console.guard._guard.lease_s = 1.0  # the lease shrinks while the tool runs
        try:
            await session.play(PRESS)
        except Refused as exc:
            results["default"] = exc.reason
        await session.play(PRESS, lease_required_s=0.5)
        results["own"] = "played"
        assert session.budget.lease_required_s == 3.0  # the budget itself is untouched
        return ok("done")

    h = build(specs=[spec("n3ds_t_lease", n3ds_t_lease, ToolBudget(5.0, 3.0))])
    await h.text("n3ds_t_lease")
    assert results == {"default": Reason.LEASE_SHORT, "own": "played"}


# ---- note_input from play ----------------------------------------------------------------------------------------
async def test_play_tells_the_context_about_every_input_and_a_tool_noting_it_again_is_not_double_counted(isolated_env):
    async def n3ds_t_touch(session):
        await session.play([Step((), 100, touch=(10, 10))])
        session.console.context.note_input(("TOUCH",))  # what lane I's play_checked does afterwards
        return ok("touched")

    h = build(specs=[spec("n3ds_t_touch", n3ds_t_touch)])
    context = FakeContext()
    h.rig.console.context = context
    await h.text("n3ds_t_touch")
    assert context.noted == [("TOUCH",)]


async def test_a_touch_only_play_drops_home_but_a_dpad_move_keeps_it(isolated_env):
    async def n3ds_t_touch(session):
        await session.play([Step((), 100, touch=(10, 10))])
        return ok("touched")

    async def n3ds_t_dpad(session):
        await session.play([Step(("DOWN",), 100), Step((), 100)])
        return ok("moved")

    h = build(specs=[spec("n3ds_t_touch", n3ds_t_touch), spec("n3ds_t_dpad", n3ds_t_dpad)])
    tracker = ContextTracker(lambda: 0.0, lambda: True)
    h.rig.console.context = tracker
    tracker.set(HOME, "confirm")
    await h.text("n3ds_t_dpad")
    assert tracker.current().name == HOME
    await h.text("n3ds_t_touch")
    assert tracker.current().name == "unknown"
    tracker.set(TEST_APP, "confirm")
    await h.text("n3ds_t_touch")
    assert tracker.current().name == TEST_APP  # touch keeps the test app


async def test_a_refused_script_sends_nothing_and_leaves_the_context(isolated_env):
    async def n3ds_t_bad(session):
        await session.play([Step(("A",), 1)])  # below the 17 ms minimum
        return ok("unreachable")

    h = build(specs=[spec("n3ds_t_bad", n3ds_t_bad)])
    context = FakeContext()
    h.rig.console.context = context
    await h.text("n3ds_t_bad")
    assert context.noted == [] and h.rig.guard.plays == []
