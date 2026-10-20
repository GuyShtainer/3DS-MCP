"""Lane B1 fix round: one test per pre-review finding (docs/phase2/lanes/B1-PREREVIEW.md)."""

import typing

import anyio
import pytest

from tests.fakes.e2e import calibration_toml, e2e_server, write_state
from tests.fakes.screens import make_screen_rig
from tests.test_e2e_stdio import accept_testapp
from tests.test_macro_deferred import EXTRA, INERT, kw
from tests.test_menu_state import Clock, clear_a_probe, tracker
from threeds_mcp.config import state_dir
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.screens.context import (
    FBI_MAIN_11,
    TEMPLATE_MAX_AGE_S,
    TEST_APP,
    ContextTracker,
)
from threeds_mcp.screens.macro import MacroOutcome, MacroResult
from threeds_mcp.server import facade, gate
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---- F1: the launched-while-deferred memory is sticky ------------------------------------------------------------
def test_f1_an_unrelated_process_change_does_not_clear_the_launch_memory():
    t = tracker()
    t.note_process_change("app:x", True, launched_here=True)
    t.note_process_change("other", False)
    assert t.settle_menu("frame") is False and t.menu().state == "deferred"


def test_f1_an_unrelated_appearance_does_not_clear_it_either():
    t = tracker()
    t.note_process_change("app:x", True, launched_here=True)
    t.note_process_change("app:y", True, launched_here=False)
    assert t.settle_menu("frame") is False


def test_f1_a_successful_settle_ends_the_memory():
    t = tracker()
    t.note_process_change("app:x", True, launched_here=True)
    assert t.settle_menu("guard") is True
    t.defer("shot")
    assert t.settle_menu("frame") is True  # nothing launched since the settle


def test_f1_a_new_launch_while_closed_replaces_the_memory():
    t = tracker()
    t.note_process_change("app:x", True, launched_here=True)
    t.settle_menu("guard")
    t.note_process_change("app:y", True, launched_here=True)  # launched with the menu proven closed
    t.defer("shot")
    assert t.settle_menu("frame") is True


# ---- F2: the bootstrap falls through to the guard question -----------------------------------------------------------
async def test_f2_a_refused_frame_settle_asks_the_guard_question(isolated_env):
    rig = make_screen_rig(state_dir(), screens_kw={"menu_initial": "deferred", "inert_keys": lambda: INERT})
    rig.screens.context.note_process_change("app:x", True, launched_here=True)
    asked = len(rig.guard.confirms)
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("OK"), text
    assert len(rig.guard.confirms) == asked + 1
    assert rig.screens.context.menu().state == "closed" and rig.screens.context.menu().reason == "guard"


async def test_f2_a_no_to_the_question_leaves_it_deferred_and_refused(isolated_env):
    rig = make_screen_rig(state_dir(), screens_kw={"menu_initial": "deferred", "inert_keys": lambda: INERT})
    rig.screens.context.note_process_change("app:x", True, launched_here=True)
    rig.guard.confirm_answer = False
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("REFUSED menu_unproven"), text
    assert rig.screens.context.menu().state == "deferred"


# ---- F3: a template mark has a bounded age ---------------------------------------------------------------------------
def test_f3_a_fresh_mark_admits_and_a_stale_one_does_not():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "tpl", True)
    t.admit(["A"], "a_probe")  # the fake clock advances 1 s per read
    t.note_template(FBI_MAIN_11, "tpl", True)
    t._mono = lambda *, _c=Clock(): _c.__call__() + 2 * TEMPLATE_MAX_AGE_S  # type: ignore[method-assign]
    with pytest.raises(Refused) as caught:
        t.admit(["A"], "a_probe")
    assert caught.value.reason is Reason.MENU_UNPROVEN


# ---- F4: _closed_yes settles the session only when the tracker settled -----------------------------------------------
async def test_f4_a_frame_yes_that_cannot_settle_leaves_the_call_unsettled(isolated_env):
    rig = make_screen_rig(
        state_dir(), extra_specs=EXTRA, screens_kw={"menu_initial": "deferred", "inert_keys": lambda: INERT}
    )
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    for _ in range(3):
        assert (await rig.text("n3ds_screenshot")).startswith("OK")
    rig.screens.context.defer("shot")
    rig.screens.context.note_process_change("app:x", True, launched_here=True)
    rig.screens.context.set(TEST_APP, "g_frame")
    text = await rig.text("n3ds_t_capture_refuse")
    assert rig.screens.context.menu().state == "deferred", text
    assert rig.guard.latch_calls, text  # unsettled: the late refusal is UNKNOWN + latch


# ---- F6: a stale tail is disarmed at the end of each call --------------------------------------------------------------
async def test_f6_the_a_probe_disarms_a_stale_tail_at_the_end(isolated_env):
    from tests.test_aprobe import probe_rig

    rig = await probe_rig(isolated_env)
    t = rig.screens.context
    t.arm_tail()
    assert (await rig.text("n3ds_t_aprobe")).startswith("OK")
    assert t._tail is False


def test_f6_disarm_tail_is_on_the_tracker_and_the_facade():
    t = tracker()
    t.arm_tail()
    t.disarm_tail()
    assert t._tail is False and hasattr(facade.ContextFacade, "disarm_tail")


# ---- F7: cancelled / pull_failed are not FAILED -----------------------------------------------------------------------
@pytest.mark.parametrize("status", ["cancelled", "pull_failed"])
def test_f7_those_statuses_keep_outcome_ok(status):
    from threeds_mcp.screens import macro

    result = MacroResult(window_ms=1.0, hold_ms=1)
    result.status = status
    assert result.outcome is MacroOutcome.OK and not result.ok
    src = open(macro.__file__).read()
    assert '"cancelled", "pull_failed"' in src


# ---- F8: origin is typed as the Origin Literal ----------------------------------------------------------------------------
def test_f8_origin_is_the_literal_everywhere():
    origin = facade.Origin
    assert set(typing.get_args(origin)) == {"macro", "a_probe", "tool"}
    hints = typing.get_type_hints(gate.GateSession.play)
    assert hints["origin"] == origin
    assert typing.get_type_hints(facade.ContextFacade.admit)["origin"] == origin
    assert typing.get_type_hints(ContextTracker.admit)["origin"] == origin


# ---- F9: the stdio server at a fresh start sends no packet; concurrency while deferred --------------------------------------
async def test_f9_a_fresh_server_refuses_dpad_and_touch_with_zero_ir_packets(isolated_env):
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)  # the menu is still deferred: no n3ds_context yet
        await rig.ir.quiet(0.3)
        mark = rig.ir.mark()
        for tool, args in (("n3ds_press", {"buttons": ["DOWN"]}), ("n3ds_touch", {"x": 10, "y": 20}),
                           ("n3ds_press", {"buttons": ["HOME"]})):  # fmt: skip
            text = await rig.call(tool, **args)
            assert text.startswith("REFUSED menu_unproven"), (tool, text)
        await rig.ir.quiet(0.3)
        sent = [p for p in rig.ir.since(mark) if p != NEUTRAL_PACKET]
        assert sent == []


async def test_f9_two_concurrent_presses_while_deferred_are_both_refused(isolated_env):
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)
        await rig.ir.quiet(0.3)
        mark = rig.ir.mark()
        replies: list[str] = []

        async def press(button: str) -> None:
            replies.append(await rig.call("n3ds_press", buttons=[button]))

        async with anyio.create_task_group() as tg:
            tg.start_soon(press, "A")
            tg.start_soon(press, "B")
        await rig.ir.quiet(0.3)
        assert all(r.startswith("REFUSED menu_unproven") for r in replies), replies
        assert [p for p in rig.ir.since(mark) if p != NEUTRAL_PACKET] == []
        await rig.settle_menu()
        assert (await rig.call("n3ds_press", buttons=["B"])).startswith("OK")
