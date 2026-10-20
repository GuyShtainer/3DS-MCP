"""Lane B1: the A-probe (PLAN 3.2): no BMP, one BMP (tail, then UNKNOWN), two BMPs, a missed BMP."""

import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.aprobe import A_PROBE_NEUTRAL_MS, AProbeResult
from threeds_mcp.screens.context import FBI_CONTEXTS, FBI_MAIN_0, FBI_MAIN_11, FBI_REMOTE_INSTALL_0, UNKNOWN
from threeds_mcp.screens.timing import A_HOLD_MS, B2_HOLD_MS, NEUTRAL_AFTER_B1_MS
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, Refused, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

INERT = frozenset({"L", "Y"})
OUT: dict = {}


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def n3ds_t_aprobe(session):
    result = await session.console.screens.a_probe(session)  # type: ignore[attr-defined]
    OUT["result"] = result
    return ok(f"probe bmp={result.bmp}")


async def n3ds_t_probe_refuse(session):
    await session.console.screens.a_probe(session)  # type: ignore[attr-defined]
    raise Refused(Reason.BAD_ARGUMENT, "no effect seen")


EXTRA = [
    ToolSpec("n3ds_t_aprobe", n3ds_t_aprobe, Kind.CONSOLE, "", ToolBudget.of(15.0)),
    ToolSpec("n3ds_t_probe_refuse", n3ds_t_probe_refuse, Kind.CONSOLE, "", ToolBudget.of(15.0)),
]


async def probe_rig(isolated_env, *, narrow=True, template=True, context=FBI_MAIN_11):
    """The FBI contexts cleared, a narrow window, the menu deferred and a matched template for ``context``."""
    rig = make_screen_rig(
        state_dir(), extra_specs=EXTRA,
        screens_kw={"shot_contexts": lambda: FBI_CONTEXTS, "inert_keys": lambda: INERT},
    )  # fmt: skip
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    if narrow:
        for _ in range(3):
            assert (await rig.text("n3ds_screenshot")).startswith("OK")
    tracker = rig.screens.context
    tracker.expect(context)
    if template:
        tracker.note_template(context, "tpl", True)
    tracker.defer("start")
    return rig


# ---- no BMP -------------------------------------------------------------------------------------------------------
async def test_no_bmp_returns_and_records_the_mark(isolated_env):
    rig = await probe_rig(isolated_env)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("OK"), text
    result = OUT["result"]
    assert isinstance(result, AProbeResult) and result.bmp is False and result.stem is None and result.window_ms > 0
    mark = rig.screens.context._aprobe  # noqa: SLF001
    assert mark.bmp is False and mark.context == FBI_MAIN_11
    assert rig.guard.latch_calls == []


async def test_the_probe_plays_one_a_then_a_neutral_step(isolated_env):
    rig = await probe_rig(isolated_env)
    before = len(rig.guard.plays)
    await rig.text("n3ds_t_aprobe")
    played = rig.guard.plays[before:]
    assert len(played) == 1
    assert [(s.buttons, s.ms) for s in played[0]] == [(("A",), A_HOLD_MS), ((), A_PROBE_NEUTRAL_MS)]


async def test_the_probe_uses_origin_a_probe(isolated_env):
    rig = await probe_rig(isolated_env)
    seen = []
    real = rig.screens.context.admit
    rig.screens.context.admit = lambda buttons, origin="tool": (seen.append((tuple(buttons), origin)), real(buttons, origin))[1]  # type: ignore[method-assign]
    await rig.text("n3ds_t_aprobe")
    assert seen == [(("A",), "a_probe")]


async def test_a_clear_probe_lets_get_launch_and_close_settle(isolated_env):
    rig = await probe_rig(isolated_env)
    await rig.text("n3ds_t_aprobe")
    assert rig.screens.context.settle_menu("get") is True
    assert rig.screens.context.menu().state == "closed"


async def test_the_a_drops_the_context_so_the_caller_must_expect_the_next_one(isolated_env):
    rig = await probe_rig(isolated_env)
    await rig.text("n3ds_t_aprobe")
    assert rig.screens.context.current().name == UNKNOWN
    rig.screens.context.expect(FBI_REMOTE_INSTALL_0)
    assert rig.screens.context.current().proven is False


async def test_the_session_stays_unsettled_after_a_clear_probe(isolated_env):
    """A probe does not prove the menu closed by itself: an effect later does. A later refusal is UNKNOWN + latch."""
    rig = await probe_rig(isolated_env)
    text = await rig.text("n3ds_t_probe_refuse")
    assert "UNKNOWN" in text and rig.guard.latch_calls


# ---- refused before any packet --------------------------------------------------------------------------------------
async def test_the_probe_without_a_template_mark_is_refused_with_no_packet(isolated_env):
    rig = await probe_rig(isolated_env, template=False)
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("REFUSED menu_unproven"), text
    assert len(rig.guard.plays) == before and rig.guard.latch_calls == []
    assert rig.screens.context.current().name == FBI_MAIN_11  # a refusal before any packet keeps the context


async def test_the_probe_where_a_is_none_is_refused(isolated_env):
    rig = await probe_rig(isolated_env, context=FBI_MAIN_0)
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("REFUSED menu_unproven") and len(rig.guard.plays) == before


async def test_the_probe_needs_a_narrow_window(isolated_env):
    rig = await probe_rig(isolated_env, narrow=False)
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("REFUSED context_unknown") and "narrow" in text and len(rig.guard.plays) == before


async def test_a_second_probe_without_a_new_template_is_refused(isolated_env):
    rig = await probe_rig(isolated_env)
    assert (await rig.text("n3ds_t_aprobe")).startswith("OK")
    rig.screens.context.expect(FBI_MAIN_11)  # a new expected context but no template for it
    assert (await rig.text("n3ds_t_aprobe")).startswith("REFUSED menu_unproven")


# ---- one BMP ----------------------------------------------------------------------------------------------------------
async def open_menu(rig):
    rig.world.state = "main"
    rig.world.pauses.append([rig.clock.mono(), None])


async def test_one_bmp_plays_the_tail_then_ends_unknown_with_a_latch(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("LATCH SET") and "menu_unproven" in text, text
    played = rig.guard.plays[before:]
    assert len(played) == 2  # the lone A, then the closing script; no retry A, no recovery A
    assert [s.buttons for s in played[1]] == [("B",), (), ("B",)]
    assert rig.guard.latch_calls
    assert rig.world.state == "closed"  # the tail closed the menu that the A had found open


async def test_the_tail_holds_b1_through_the_write_like_the_macro(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    before = len(rig.guard.plays)
    await rig.text("n3ds_t_aprobe")
    close = rig.guard.plays[before + 1]
    hold = rig.screens._need().calibration.param("shot_t_ms")  # noqa: SLF001
    assert [s.ms for s in close] == [int(hold), NEUTRAL_AFTER_B1_MS, B2_HOLD_MS]


async def test_one_bmp_records_the_mark_defers_and_disarms_the_tail(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    await rig.text("n3ds_t_aprobe")
    tracker = rig.screens.context
    assert tracker._aprobe.bmp is True  # noqa: SLF001
    assert tracker.menu().state == "deferred" and tracker.menu().reason == "latch"
    assert tracker.current().name == UNKNOWN and tracker._tail is False  # noqa: SLF001


async def test_one_bmp_never_settles_a_get(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    await rig.text("n3ds_t_aprobe")
    assert rig.screens.context.settle_menu("get") is False


async def test_the_bmp_files_stay_on_the_card_and_are_named(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    before = len(rig.files.deleted)
    text = await rig.text("n3ds_t_aprobe")
    assert len(rig.files.deleted) == before and "took a screenshot" in text


async def test_the_bmp_stem_is_remembered_so_it_is_not_found_twice(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    seen_before = len(rig.screens.seen_names)
    await rig.text("n3ds_t_aprobe")
    assert len(rig.screens.seen_names) == seen_before + 1


# ---- two BMPs (ambiguous) --------------------------------------------------------------------------------------------
async def test_two_bmps_end_unknown_with_no_tail(isolated_env):
    rig = await probe_rig(isolated_env)

    async def everything_exists(paths):
        return [True for _ in paths]

    rig.files.exists_many = everything_exists  # type: ignore[method-assign]
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("LATCH SET") and "ambiguous" in text, text
    assert len(rig.guard.plays) == before + 1  # only the A: no tail
    assert rig.screens.context._aprobe.bmp is True  # noqa: SLF001


# ---- a missed BMP (a lookup false negative) ----------------------------------------------------------------------------
async def test_a_missed_bmp_is_believed_to_be_no_bmp_and_the_next_step_must_stop(isolated_env):
    rig = await probe_rig(isolated_env)
    await open_menu(rig)
    rig.world.visible = lambda path: None  # type: ignore[method-assign]  # the file exists but the lookup misses it
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("OK") and OUT["result"].bmp is False
    tracker = rig.screens.context
    tracker.expect(FBI_REMOTE_INSTALL_0)
    # the next step's template would fail (the screen did not change), so no template mark exists: the tool stops
    with pytest.raises(Refused):
        tracker.admit(["A"], "a_probe")


# ---- failures of the play ------------------------------------------------------------------------------------------------
async def test_a_failed_probe_play_is_unknown(isolated_env):
    rig = await probe_rig(isolated_env)
    rig.guard.fail_next = 1
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("LATCH SET") and "play_failed" in text, text


async def test_the_probe_with_the_guard_unreachable_is_refused_with_no_packet(isolated_env):
    rig = await probe_rig(isolated_env)
    rig.guard.reachable = False
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert text.startswith("REFUSED") and len(rig.guard.plays) == before


async def test_a_latched_server_refuses_the_probe(isolated_env):
    rig = await probe_rig(isolated_env)
    rig.guard.latch_reason = "earlier"
    before = len(rig.guard.plays)
    text = await rig.text("n3ds_t_aprobe")
    assert "latch" in text.lower() and len(rig.guard.plays) == before
