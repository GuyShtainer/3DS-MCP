"""Lane B1: the DEFERRED verdict, MacroOutcome, on_missed, the deferred provider and n3ds_context's menu question."""

import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.closedcheck import (
    CameraCheck,
    ChainCheck,
    ConfirmCheck,
    DeferredCheck,
    Verdict,
)
from threeds_mcp.screens.context import (
    FBI_CONTEXTS,
    FBI_MAIN_0,
    FBI_MAIN_11,
    HOME,
    HOME_CLOSE_PROMPT,
    TEST_APP,
    UNKNOWN,
)
from threeds_mcp.screens.macro import Capture, MacroOutcome, MacroResult, find_top
from threeds_mcp.screens.sdcard import ShotCard
from threeds_mcp.server.deadlines import ToolBudget, screenshot_budget
from threeds_mcp.server.results import Reason, Refused, Unknown, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

INERT = frozenset({"L", "Y"})
OUT: dict = {}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def kw(**extra):
    return {"shot_contexts": lambda: FBI_CONTEXTS, "inert_keys": lambda: INERT, **extra}


async def n3ds_t_capture(session, mode: str = "raise"):
    """A test tool: one capture in the current context (the S3 shape when mode is "return")."""
    result = await session.console.screens.capture(session, [Capture("top")], on_missed=mode)  # type: ignore[attr-defined]
    OUT["result"] = result
    return ok(f"captured {result.outcome.value}")


async def n3ds_t_capture_then_refuse(session):
    await session.console.screens.capture(session, [Capture("top")])  # type: ignore[attr-defined]
    raise Refused(Reason.BAD_ARGUMENT, "late refusal")


async def n3ds_t_missed_then_refuse(session):
    await session.console.screens.capture(session, [Capture("top")], on_missed="return")  # type: ignore[attr-defined]
    raise Refused(Reason.BAD_ARGUMENT, "the install tool ends UNKNOWN anyway")


async def n3ds_t_ask(session):
    OUT["yes"] = await session.console.screens.confirm_menu_closed(session, tool="n3ds_t_ask")  # type: ignore[attr-defined]
    return ok("asked")


EXTRA = [
    ToolSpec("n3ds_t_missed_refuse", n3ds_t_missed_then_refuse, Kind.CONSOLE, "", ToolBudget.of(15.0)),
    ToolSpec("n3ds_t_ask", n3ds_t_ask, Kind.CONSOLE, "", ToolBudget.of(70.0)),
    ToolSpec("n3ds_t_capture", n3ds_t_capture, Kind.CONSOLE, "", ToolBudget.of(15.0)),
    ToolSpec("n3ds_t_capture_refuse", n3ds_t_capture_then_refuse, Kind.CONSOLE, "", ToolBudget.of(15.0)),
]


async def fbi_rig(isolated_env, *, narrow=True, context=FBI_MAIN_11, screens_kw=None, defer=True, **world):
    """The real Screens over the menu model with the FBI contexts cleared; 3 test-app shots narrow the name window."""
    rig = make_screen_rig(state_dir(), screens_kw=screens_kw or kw(), extra_specs=EXTRA, **world)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    if narrow:
        for _ in range(3):
            assert (await rig.text("n3ds_screenshot")).startswith("OK")
    if context:
        rig.screens.context.expect(context)
    if defer:
        rig.screens.context.defer("start")  # FBI was just started: the menu is unproven
    return rig


# ---- the provider ----------------------------------------------------------------------------------------------
async def test_provider_for_every_context(isolated_env):
    rig = make_screen_rig(state_dir())
    for name in (*FBI_CONTEXTS, HOME_CLOSE_PROMPT):
        assert rig.screens.provider_for(name) == "deferred"
    assert rig.screens.provider_for(TEST_APP) == "g_frame"
    assert rig.screens.provider_for(HOME) == "confirm"
    assert rig.screens.provider_for("app:thing") == "confirm"


async def test_provider_for_the_test_app_without_gdb_attach_is_confirm(isolated_env):
    rig = make_screen_rig(state_dir(), flags=())
    assert rig.screens.provider_for(TEST_APP) == "confirm"


def test_the_deferred_budget_is_fifteen_seconds_whatever_the_confirm_bound():
    budget = screenshot_budget("deferred", 120.0)
    assert budget.deadline_s == 15.0 and budget.lease_required_s == 17.0


async def test_shot_budget_in_an_fbi_context_has_no_confirm_bound(isolated_env):
    rig = await fbi_rig(isolated_env, narrow=False)
    assert rig.screens.shot_budget().deadline_s == 15.0


async def test_the_deferred_chain_has_no_confirm(isolated_env):
    rig = make_screen_rig(state_dir())
    assert rig.screens._chain("deferred").names == ("deferred",)  # noqa: SLF001
    rig2 = make_screen_rig(state_dir(), flags=("gdb_attach", "camera_closed_check"))
    assert rig2.screens._chain("deferred").names == ("camera", "deferred")  # noqa: SLF001


async def test_the_deferred_check_answers_deferred_and_a_chain_stops_on_it():
    assert (await DeferredCheck().check("t")).verdict is Verdict.DEFERRED

    class Guard:
        asked = 0

        async def confirm(self, question, tool):
            Guard.asked += 1

    result = await ChainCheck([CameraCheck(), DeferredCheck(), ConfirmCheck(Guard())]).check("t")  # type: ignore[arg-type]
    assert result.verdict is Verdict.DEFERRED and result.provider == "deferred" and Guard.asked == 0


# ---- a deferred shot -----------------------------------------------------------------------------------------------
async def test_an_fbi_shot_is_ok_and_leaves_the_menu_deferred(isolated_env):
    rig = await fbi_rig(isolated_env)
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("OK"), text
    assert '"closed_check": "deferred"' in text
    assert rig.screens.context.menu().state == "deferred" and rig.screens.context.menu().reason == "shot"
    assert rig.guard.latch_calls == []


async def test_a_deferred_shot_keeps_the_context_and_does_not_mark_it_shot(isolated_env):
    rig = await fbi_rig(isolated_env)
    await rig.text("n3ds_screenshot")
    state = rig.screens.context.current()
    assert state.name == FBI_MAIN_11 and state.how == "expected" and state.proven is False


async def test_a_deferred_shot_does_not_settle_the_session(isolated_env):
    """A later refusal in the same call is UNKNOWN + latch: input was sent and nothing proved the menu closed."""
    rig = await fbi_rig(isolated_env)
    text = await rig.text("n3ds_t_capture_refuse")
    assert "UNKNOWN" in text and rig.guard.latch_calls


async def test_a_latch_after_a_deferred_shot_keeps_the_menu_deferred(isolated_env):
    rig = await fbi_rig(isolated_env)
    await rig.text("n3ds_t_capture_refuse")
    assert rig.screens.context.menu().state == "deferred" and rig.screens.context.menu().reason == "latch"


async def test_the_menu_state_survives_tool_calls(isolated_env):
    rig = await fbi_rig(isolated_env)
    await rig.text("n3ds_screenshot")
    await rig.text("n3ds_status")
    again = await rig.text("n3ds_screenshot")  # row (a) again: the context is still FBI_MAIN_11
    assert again.startswith("OK") and rig.screens.context.menu().state == "deferred"


async def test_the_b_tail_is_disarmed_after_the_shot(isolated_env):
    rig = await fbi_rig(isolated_env)
    await rig.text("n3ds_screenshot")
    with pytest.raises(Refused):
        rig.screens.context.admit(["B"], "macro")


async def test_the_closing_bs_of_a_deferred_shot_are_the_tail_and_were_played(isolated_env):
    rig = await fbi_rig(isolated_env)
    before = len(rig.guard.plays)
    await rig.text("n3ds_screenshot")
    played = rig.guard.plays[before:]
    assert len(played) == 2 and played[1][0].buttons == ("B",)
    assert rig.world.state == "closed"


async def test_every_macro_play_has_origin_macro(isolated_env):
    rig = await fbi_rig(isolated_env)
    seen = []
    real = rig.screens.context.admit
    rig.screens.context.admit = lambda buttons, origin="tool": (seen.append((tuple(buttons), origin)), real(buttons, origin))[1]  # type: ignore[method-assign]
    await rig.text("n3ds_screenshot")
    assert seen and {origin for _, origin in seen} == {"macro"}


async def test_the_macro_is_refused_before_any_packet_where_a_is_none(isolated_env):
    rig = await fbi_rig(isolated_env, context=FBI_MAIN_0)
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED menu_unproven") and len(rig.guard.plays) == before and not rig.guard.latch_calls


async def test_the_macro_is_refused_while_deferred_when_menu_inert_keys_is_off(isolated_env):
    rig = await fbi_rig(isolated_env, screens_kw=kw(inert_keys=lambda: None))
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED menu_unproven") and len(rig.guard.plays) == before


async def test_a_context_outside_shot_contexts_is_refused(isolated_env):
    rig = await fbi_rig(isolated_env, screens_kw={"inert_keys": lambda: INERT, "shot_contexts": lambda: ()})
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED context_unknown") and len(rig.guard.plays) == before


async def test_without_a_shot_contexts_source_phase_1_contexts_still_shoot(isolated_env):
    rig = make_screen_rig(state_dir())
    assert rig.screens.shot_context_names() == (TEST_APP, HOME)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    assert (await rig.text("n3ds_screenshot")).startswith("OK")


async def test_an_fbi_shot_needs_the_narrow_window(isolated_env):
    rig = await fbi_rig(isolated_env, narrow=False)
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED context_unknown") and "narrow" in text and len(rig.guard.plays) == before


# ---- YES settles the tracker ------------------------------------------------------------------------------------
async def test_a_g_frame_yes_settles_the_menu_by_frame(isolated_env):
    rig = make_screen_rig(state_dir(), screens_kw={"menu_initial": "deferred", "inert_keys": lambda: INERT})
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    assert rig.screens.context.menu().state == "closed" and rig.screens.context.menu().reason == "frame"
    rig.screens.context.defer("shot")
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert rig.screens.context.menu().state == "closed" and rig.screens.context.menu().reason == "frame"


async def test_a_confirm_yes_settles_the_menu_by_the_guard(isolated_env):
    """HOME is a confirm-provider context whose A is none: its shot runs only with the menu closed, and its YES settles."""
    rig = make_screen_rig(state_dir(), flags=("gdb_attach", "home_navigation"), screens_kw=kw())
    await rig.text("n3ds_context", name="test_app")
    for _ in range(3):
        assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert (await rig.text("n3ds_context", name="home")).startswith("OK")
    settled = []
    real = rig.screens.context.settle_menu
    rig.screens.context.settle_menu = lambda effect, **k: (settled.append(effect), real(effect, **k))[1]  # type: ignore[method-assign]
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert settled == ["guard"]


async def test_a_deferred_menu_refuses_the_macro_in_home(isolated_env):
    rig = make_screen_rig(state_dir(), flags=("gdb_attach", "home_navigation"), screens_kw=kw())
    await rig.text("n3ds_context", name="test_app")
    for _ in range(3):
        await rig.text("n3ds_screenshot")
    await rig.text("n3ds_context", name="home")
    rig.screens.context.defer("shot")
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED menu_unproven") and len(rig.guard.plays) == before


async def test_a_confirm_no_still_latches_and_defers(isolated_env):
    rig = make_screen_rig(state_dir(), flags=("gdb_attach", "home_navigation"), screens_kw=kw())
    await rig.text("n3ds_context", name="test_app")
    for _ in range(3):
        assert (await rig.text("n3ds_screenshot")).startswith("OK")
    await rig.text("n3ds_context", name="home")
    rig.guard.confirm_answer = False
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("LATCH SET"), text
    assert rig.screens.context.menu().state == "deferred" and rig.screens.context.current().name == UNKNOWN


async def test_a_g_frame_no_still_latches(isolated_env):
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")
    rig.world.b_closes = False  # the menu stays open: g_frame frozen, the recovery B fails too

    text = await rig.text("n3ds_screenshot")
    assert text.startswith("LATCH SET"), text
    assert rig.screens.context.menu().state == "deferred"


async def test_an_unknown_verdict_still_latches(isolated_env):
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")

    async def break_gdb(guard, number):
        if number == 2:  # the closing Bs: from here the frame counter cannot be read
            rig.gdb.fail_reads = True

    rig.guard.on_play = break_gdb
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("LATCH SET"), text
    assert rig.screens.context.menu().state == "deferred"


# ---- MISSED and outcome ------------------------------------------------------------------------------------------
async def test_missed_returns_only_under_on_missed_return(isolated_env):
    rig = await fbi_rig(isolated_env)
    rig.world.visible = lambda path: None  # type: ignore[method-assign]
    text = await rig.text("n3ds_t_capture", mode="return")
    assert text.startswith("OK") and OUT["result"].outcome is MacroOutcome.MISSED
    assert rig.screens.context.menu().reason == "missed" and rig.screens.context.menu().state == "deferred"
    assert rig.screens.context.current().name == UNKNOWN
    assert rig.guard.latch_calls == []


async def test_missed_raises_by_default_and_latches(isolated_env):
    rig = await fbi_rig(isolated_env)
    rig.world.visible = lambda path: None  # type: ignore[method-assign]
    text = await rig.text("n3ds_t_capture", mode="raise")
    assert text.startswith("LATCH SET") and rig.guard.latch_calls


async def test_a_returned_missed_session_is_unsettled_so_a_later_refusal_latches(isolated_env):
    rig = await fbi_rig(isolated_env)
    rig.world.visible = lambda path: None  # type: ignore[method-assign]
    text = await rig.text("n3ds_t_missed_refuse")
    assert "UNKNOWN" in text and rig.guard.latch_calls


async def test_on_missed_return_does_not_swallow_an_ambiguous_shot(isolated_env):
    rig = await fbi_rig(isolated_env)
    real = rig.world.visible
    rig.world.visible = lambda path: real(path) or (b"x" if path.endswith("_top.bmp") else None)  # type: ignore[method-assign]
    text = await rig.text("n3ds_t_capture", mode="return")
    assert "LATCH SET" in text or "UNKNOWN" in text


async def test_on_missed_return_does_not_swallow_a_missing_bot(isolated_env):
    rig = await fbi_rig(isolated_env)
    real = rig.world.visible
    rig.world.visible = lambda path: None if path.endswith("_bot.bmp") else real(path)  # type: ignore[method-assign]
    text = await rig.text("n3ds_t_capture", mode="return")
    assert "LATCH SET" in text or "UNKNOWN" in text


async def test_an_ok_shot_has_outcome_ok(isolated_env):
    rig = await fbi_rig(isolated_env)
    await rig.text("n3ds_t_capture")
    assert OUT["result"].outcome is MacroOutcome.OK and OUT["result"].ok


async def test_a_failed_shot_has_outcome_failed(isolated_env):
    rig = make_screen_rig(state_dir(), extra_specs=EXTRA)
    await rig.text("n3ds_context", name="test_app")
    rig.world.visible = lambda path: None  # type: ignore[method-assign]
    rig.world.paused_total = lambda until: 0.0  # type: ignore[method-assign]  # g_frame keeps advancing: a plain failure
    text = await rig.text("n3ds_t_capture")
    assert text.startswith("OK") and OUT["result"].outcome is MacroOutcome.FAILED
    assert OUT["result"].status == "missed" and not OUT["result"].ok
    assert rig.guard.latch_calls == []


def test_macro_result_defaults():
    result = MacroResult()
    assert result.outcome is MacroOutcome.OK and result.ok
    assert {o.value for o in MacroOutcome} == {"ok", "missed", "failed"}


# ---- find_top (extracted, unchanged) ------------------------------------------------------------------------------
async def test_find_top_reports_missed_on_an_empty_card(isolated_env):
    rig = await fbi_rig(isolated_env, context=None)
    plan = rig.screens.samples.plan(rig.clock.mono(), 1800.0, 1000.0, None)
    found = await find_top(ShotCard(rig.files), rig.clock, set(), 0.0, plan, 300.0, rig.screens.sleep)
    assert found.stem is None and found.why == "missed"


# ---- n3ds_context and the guard question --------------------------------------------------------------------------
async def test_a_fresh_server_refuses_input_until_n3ds_context(isolated_env):
    rig = make_screen_rig(state_dir(), screens_kw={"menu_initial": "deferred"})
    assert rig.screens.context.menu().state == "deferred"
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    assert rig.screens.context.menu().state == "closed"
    assert rig.guard.confirms == []  # gdb_attach: the frame counter settled it, nobody was asked


async def test_n3ds_context_without_gdb_asks_the_guard_question_while_deferred(isolated_env):
    rig = make_screen_rig(state_dir(), flags=(), screens_kw={"menu_initial": "deferred"})
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("OK"), text
    assert [q for q, _ in rig.guard.confirms] == ["Is the test app in front?", "Is the Rosalina menu closed?"]
    assert rig.screens.context.menu().state == "closed" and rig.screens.context.menu().reason == "guard"


async def test_n3ds_context_asks_no_menu_question_when_the_menu_is_closed(isolated_env):
    rig = make_screen_rig(state_dir(), flags=())
    await rig.text("n3ds_context", name="test_app")
    assert [q for q, _ in rig.guard.confirms] == ["Is the test app in front?"]


async def test_a_no_to_the_guard_question_leaves_the_menu_deferred_and_refuses(isolated_env):
    rig = make_screen_rig(state_dir(), flags=(), screens_kw={"menu_initial": "deferred"})

    async def answer(question, tool):
        from threeds_mcp.server.facade import ConfirmResult  # noqa: PLC0415

        return ConfirmResult(question == "Is the test app in front?")

    rig.guard.confirm = answer  # type: ignore[method-assign]
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("REFUSED menu_unproven"), text
    assert rig.screens.context.menu().state == "deferred"
    assert rig.guard.plays == []


async def test_confirm_menu_closed_is_the_question_and_does_not_settle_by_itself(isolated_env):
    rig = make_screen_rig(state_dir(), screens_kw={"menu_initial": "deferred"}, extra_specs=EXTRA)
    assert (await rig.text("n3ds_t_ask")).startswith("OK")
    assert OUT["yes"] is True and rig.screens.context.menu().state == "deferred"
    assert rig.guard.confirms[-1][0] == "Is the Rosalina menu closed?"
    rig.guard.confirm_answer = False
    await rig.text("n3ds_t_ask")
    assert OUT["yes"] is False


async def test_home_context_gets_the_guard_question_too(isolated_env):
    rig = make_screen_rig(state_dir(), flags=("gdb_attach", "home_navigation"), screens_kw={"menu_initial": "deferred"})
    text = await rig.text("n3ds_context", name="home")
    assert text.startswith("OK"), text
    assert [q for q, _ in rig.guard.confirms] == ["Is the console on the HOME menu?", "Is the Rosalina menu closed?"]
    assert rig.screens.context.menu().state == "closed"


async def test_the_bootstrap_budget_counts_both_questions_while_deferred(isolated_env):
    rig = make_screen_rig(state_dir(), flags=(), screens_kw={"menu_initial": "deferred"})
    deferred = rig.screens.bootstrap_budget("test_app")
    rig.screens.context.settle_menu("guard")
    closed = rig.screens.bootstrap_budget("test_app")
    assert deferred.deadline_s - closed.deadline_s == pytest.approx(60.0)


async def test_unknown_process_change_drops_the_context_but_not_the_menu_state(isolated_env):
    rig = await fbi_rig(isolated_env)
    await rig.text("n3ds_screenshot")
    rig.screens.context.note_process_change("app:x", True)
    assert rig.screens.context.current().name == UNKNOWN and rig.screens.context.menu().state == "deferred"
