"""Lane V: the screenshot macro, the latch rules, the context rules and the wait tools over the menu model."""

import anyio
import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.image import MAX_PNG_BYTES, decode_png
from threeds_mcp.screens.tools import REPLY_BUDGET_BYTES, ImageResult, reply_size

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def ready(isolated_env, **kw):
    rig = make_screen_rig(state_dir(), **kw)
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("OK"), text
    return rig


async def test_no_context_is_refused(isolated_env):
    rig = make_screen_rig(state_dir())
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED"), text
    assert rig.guard.plays == [] and rig.guard.latch_calls == []


async def test_home_input_makes_context_unknown(isolated_env):
    rig = await ready(isolated_env)
    rig.screens.context.note_input(["HOME"])
    assert rig.screens.context.current().name == "unknown"
    assert (await rig.text("n3ds_screenshot")).startswith("REFUSED")


async def test_screenshot_ok_latch_free_and_deletes_only_own(isolated_env):
    rig = await ready(isolated_env)
    text = await rig.text("n3ds_screenshot", which="both")
    assert text.startswith("OK"), text
    assert rig.guard.latch_calls == []
    assert rig.files.deleted and set(rig.files.deleted) <= set(rig.files.claimed)
    assert rig.files.range_reads  # partial row pulls, not whole files
    assert rig.world.state == "closed"


async def test_screenshot_pngs_on_disk_stay_under_the_size_limit(isolated_env):
    rig = await ready(isolated_env)
    text = await rig.text("n3ds_screenshot", which="both")
    pngs = sorted((state_dir() / "shots").glob("*.png")) if (state_dir() / "shots").exists() else []
    pngs = pngs or sorted(rig.screens.shots_dir().glob("*.png"))
    assert len(pngs) == 2, text
    for png in pngs:
        assert png.stat().st_size < MAX_PNG_BYTES
        assert decode_png(png.read_bytes()).width in (40, 32)


async def test_missed_with_frozen_g_frame_latches(isolated_env):
    rig = await ready(isolated_env)
    rig.world.visible = lambda path: None  # type: ignore[method-assign]  # the file never shows up

    async def freeze(guard, number):
        if number == 1:
            rig.world.app_in_front = False  # from the first combo packet on, g_frame stays at 0

    rig.guard.on_play = freeze
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("LATCH SET"), text
    assert rig.guard.latch_calls
    assert rig.screens.context.current().name == "unknown"


async def test_missed_with_advancing_g_frame_is_failed_not_latched(isolated_env):
    rig = await ready(isolated_env)
    rig.world.visible = lambda path: None  # type: ignore[method-assign]
    rig.world.paused_total = lambda until: 0.0  # type: ignore[method-assign]  # g_frame advances whatever the menu does
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("FAILED"), text
    assert rig.guard.latch_calls == []


@pytest.mark.parametrize("cancel_ms", [50, 150, 250])
async def test_cancel_during_first_play_is_shielded_and_latches_without_proof(isolated_env, cancel_ms):
    """A cancel from the first combo packet on cannot cut the macro short; with g_frame frozen the end is a latch."""
    rig = await ready(isolated_env)
    rig.guard.play_s = 0.4

    async def freeze(guard, number):
        if number == 1:
            rig.world.app_in_front = False

    rig.guard.on_play = freeze
    with anyio.move_on_after(cancel_ms / 1000.0):
        await rig.call("n3ds_screenshot")
    assert len(rig.guard.plays) >= 2, "the shield kept the macro playing after the cancel"
    assert rig.guard.latch_calls, "no proof that the app runs: the cancelled macro must latch"
    assert rig.screens.context.current().name == "unknown"


@pytest.mark.parametrize("cancel_ms", [50, 150, 250])
async def test_cancel_during_first_play_with_proof_finishes_closed(isolated_env, cancel_ms):
    """With g_frame proving the app runs, the shielded macro closes the menu, nothing is pulled, no latch."""
    rig = await ready(isolated_env)
    rig.guard.play_s = 0.4
    results = []
    with anyio.move_on_after(cancel_ms / 1000.0):
        results.append(await rig.text("n3ds_screenshot"))
    assert rig.world.state == "closed"
    assert rig.guard.latch_calls == []
    assert results and "cancelled" in results[0] and rig.files.range_reads == []
    assert rig.files.deleted == []  # the shot stays on the SD, reported in left_on_sd
