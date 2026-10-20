"""Lane V fixes (docs/phase1/reviews/V-PREREVIEW.md, "Fixes"): one or more tests per decision V1-V8 that the
pre-review tests in test_screens_prereview.py do not already cover."""

import base64

import anyio
import pytest

from tests.fakes.files import SHOT_DIR
from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.input._macro import build_menu_script
from threeds_mcp.screens import closedcheck, menuscripts, sdcard
from threeds_mcp.screens.menuscripts import menu_scripts
from threeds_mcp.screens.timing import CONFIRM_TTL_S, MENU_SETTLE_MS, shot_name_stem, stem_ms
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.server.facade import LumaCheck, ProcessInfo
from threeds_mcp.server.registry import REPLY_BUDGET_BYTES, to_call_tool_result
from threeds_mcp.server.results import Reason, Refused, ResultClass

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def ready(**kw):
    rig = make_screen_rig(state_dir(), **kw)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    return rig


def asked(rig) -> int:
    return len([q for q, _t in rig.guard.confirms if "test app" in q])


# ---- V1: the confirm TTL, the gdb re-check ----------------------------------------------------------------------
async def test_v1_a_fresh_confirm_is_not_asked_again(isolated_env):
    rig = await ready(flags=())
    rig.clock.advance(CONFIRM_TTL_S - 10)
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert asked(rig) == 1  # the bootstrap's answer only


async def test_v1_an_old_confirm_is_asked_again_and_yes_goes_on(isolated_env):
    rig = await ready(flags=())
    rig.clock.advance(CONFIRM_TTL_S + 1)
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert asked(rig) == 2
    rig.clock.advance(CONFIRM_TTL_S - 10)  # the new answer restarts the TTL (and the shot's own confirm renews it)
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert asked(rig) == 2


async def test_v1_an_old_confirm_answered_no_sends_nothing_and_drops_the_context(isolated_env):
    rig = await ready(flags=())
    rig.clock.advance(CONFIRM_TTL_S + 1)
    rig.guard.confirm_answer = False
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED") and rig.guard.plays == [], text
    assert rig.screens.context.current().name == "unknown"
    assert rig.guard.latch_calls == []


async def test_v1_the_budget_leaves_room_for_the_second_question_when_the_context_is_about_to_expire(isolated_env):
    rig = await ready(flags=())
    fresh = rig.screens.shot_budget()
    rig.clock.advance(CONFIRM_TTL_S - 5)
    stale = rig.screens.shot_budget()
    assert stale.deadline_s > fresh.deadline_s and stale.lease_required_s > fresh.lease_required_s


async def test_v1_with_gdb_a_vanished_test_app_process_sends_nothing(isolated_env):
    rig = await ready()
    rig.gdb.process_list = [ProcessInfo(11, "menu")]  # the user started something else
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED") and rig.guard.plays == [], text
    assert rig.screens.context.current().name == "unknown"


# ---- V2 -----------------------------------------------------------------------------------------------------------
async def test_v2_a_failed_open_play_with_a_running_app_is_proven_only_after_the_settle_time(isolated_env):
    rig = await ready()
    rig.guard.abort_after_steps = 0  # nothing reached the console: the menu is closed and the app runs
    before = rig.clock.mono()
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("FAILED") and rig.guard.latch_calls == [], text
    assert rig.clock.mono() - before >= MENU_SETTLE_MS / 1000.0


async def test_v2_a_failed_open_play_with_the_confirm_provider_latches(isolated_env):
    rig = await ready(flags=())
    rig.guard.abort_after_steps = 1
    text = await rig.text("n3ds_screenshot")
    assert text.startswith(("UNKNOWN", "LATCH")) and rig.guard.latch_calls, text


# ---- V3: every call inside the shield is bounded -----------------------------------------------------------------
async def test_v3_a_hung_gdb_read_in_the_closed_check_ends_unknown_not_forever(isolated_env, monkeypatch):
    monkeypatch.setattr(closedcheck, "GDB_CALL_TIMEOUT_S", 0.1)
    rig = await ready()
    original = rig.gdb.read
    shots_seen = {"n": 0}

    async def hang_after_the_shot(target, where, length):
        if where == "g_frame" and rig.world.opened:  # the closed check after B, B: the link stalls
            await anyio.sleep_forever()
        shots_seen["n"] += 1
        return await original(target, where, length)

    rig.gdb.read = hang_after_the_shot  # type: ignore[method-assign]
    with anyio.fail_after(5):  # real seconds: it must end by its own bounds
        text = await rig.text("n3ds_screenshot")
    assert text.startswith(("UNKNOWN", "LATCH")), text
    assert not rig.harness.gate.busy


async def test_v3_a_hung_sd_call_expires_the_scope_and_frees_the_mutex(isolated_env, monkeypatch):
    monkeypatch.setattr(sdcard, "SD_CALL_TIMEOUT_S", 0.1)
    rig = await ready()
    original = rig.files.exists

    async def hung(path):
        if path.endswith("_bot.bmp"):
            await anyio.sleep_forever()
        return await original(path)

    rig.files.exists = hung  # type: ignore[method-assign]
    with anyio.fail_after(5):
        text = await rig.text("n3ds_screenshot")
    assert text.startswith(("UNKNOWN", "LATCH")), text
    assert not rig.harness.gate.busy and rig.guard.latch_calls


# ---- V4 -----------------------------------------------------------------------------------------------------------
def test_v4_scripts_come_from_lane_is_builder_and_are_all_validated():
    scripts = menu_scripts(("L", "Y"), 600)
    assert scripts.open[:2] == build_menu_script("L+Y") and scripts.open[2].buttons == ("A",)
    assert [s.buttons for s in scripts.close] == [("B",), (), ("B",)] and scripts.close[0].ms == 600
    assert [s.buttons for s in scripts.recover] == [("B",)]
    assert not hasattr(menuscripts, "build_menu_script_copy")


@pytest.mark.parametrize("t_ms", [1, 16, 2001])
def test_v4_an_unplayable_b_hold_is_refused(t_ms):
    with pytest.raises(Refused) as caught:
        menu_scripts(("L", "Y"), t_ms)
    assert caught.value.reason is Reason.BAD_ARGUMENT


def test_v4_an_unknown_combo_button_is_refused():
    with pytest.raises(Refused):
        menu_scripts(("L", "NOPE"), 600)


# ---- V5 / ambiguity across the whole sweep -----------------------------------------------------------------------
async def test_ambiguity_is_detected_across_the_whole_sweep_not_one_chunk(isolated_env):
    """A second unseen _top file 400 ms from the real one sits in a different pipelined chunk."""
    rig = await ready()
    original = rig.guard.play

    async def with_decoy(script):
        outcome = await original(script)
        if rig.world.pending:
            real = rig.world.pending[-1][1]
            decoy = shot_name_stem(stem_ms(real) + 400)
            visible_at = rig.world.shot_files[f"{SHOT_DIR}/{real}_top.bmp"][0]  # appears together with the real one
            rig.world.shot_files[f"{SHOT_DIR}/{decoy}_top.bmp"] = (visible_at, rig.world.top_img)
        return outcome

    rig.guard.play = with_decoy  # type: ignore[method-assign]
    text = await rig.text("n3ds_screenshot")
    assert text.startswith(("UNKNOWN", "LATCH")) and "ambiguous" in text, text
    assert rig.files.deleted == []  # nothing is deleted on a doubtful name


# ---- V6 -----------------------------------------------------------------------------------------------------------
async def test_v6_a_failed_pull_deletes_this_runs_shot(isolated_env):
    rig = await ready()

    async def broken(path, offset, count):
        raise OSError("link dropped")

    rig.files.read_range = broken  # type: ignore[method-assign]
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("FAILED") and rig.files.deleted, text
    assert rig.guard.latch_calls == []


async def test_v6_when_the_cleanup_cannot_run_the_stem_stays_claimed(isolated_env, monkeypatch):
    monkeypatch.setattr(sdcard, "SD_CALL_TIMEOUT_S", 0.1)
    rig = await ready()

    async def hung_delete(stem):
        await anyio.sleep_forever()

    rig.files.delete_own_shot = hung_delete  # type: ignore[method-assign]
    text = await rig.text("n3ds_screenshot")
    assert rig.files.claimed and rig.files.own_shots, "claimed before the pull, still claimed for a later cleanup"
    assert "left_on_sd" in text and "_top.bmp" in text


async def test_v6_claim_happens_before_the_first_pull_read(isolated_env):
    rig = await ready()
    order: list[str] = []
    claim, read = rig.files.claim_shot, rig.files.read_range

    async def claim_logged(stem):
        order.append("claim")
        await claim(stem)

    async def read_logged(path, offset, count):
        order.append("read")
        return await read(path, offset, count)

    rig.files.claim_shot, rig.files.read_range = claim_logged, read_logged  # type: ignore[method-assign]
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    assert order[0] == "claim" and "read" in order


# ---- V7: gate check 7 runs when GDB is used -----------------------------------------------------------------------
async def test_v7_context_bootstrap_with_gdb_runs_gate_check_7(isolated_env):
    rig = make_screen_rig(state_dir())
    rig.gdb.check_result = LumaCheck(True, "v99.0", True)
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("REFUSED") and rig.screens.context.current().name == "unknown", text


async def test_v7_the_confirm_provider_path_skips_check_7_explicitly(isolated_env):
    rig = await ready(flags=())
    rig.gdb.check_result = LumaCheck(True, "v99.0", True)  # irrelevant: nothing reads GDB on this path
    assert (await rig.text("n3ds_screenshot")).startswith("OK")


# ---- V8: the registry delivers images ----------------------------------------------------------------------------
def test_v8_image_result_becomes_text_plus_image_blocks():
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(200))
    result = ImageResult(ResultClass.OK, None, "shot", {}, None, (("top", png),))
    blocks = to_call_tool_result(result).content
    assert [b.type for b in blocks] == ["text", "image"]
    assert blocks[1].mime_type == "image/png" and blocks[1].model_dump(by_alias=True)["mimeType"] == "image/png" and base64.b64decode(blocks[1].data) == png


def test_v8_an_image_over_the_reply_budget_is_dropped_with_a_note():
    big = bytes(REPLY_BUDGET_BYTES)
    result = ImageResult(ResultClass.OK, None, "shot", {}, None, (("top", big),))
    blocks = to_call_tool_result(result).content
    assert [b.type for b in blocks] == ["text"] and "left out" in blocks[0].text


def test_v8_a_plain_result_stays_one_text_block():
    from threeds_mcp.server.results import ok

    assert [b.type for b in to_call_tool_result(ok("x")).content] == ["text"]
