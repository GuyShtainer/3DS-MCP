"""Lane V adversarial pre-review (docs/phase1/reviews/V-PREREVIEW.md). Every test here FAILS on lane-v 12d35d6
and encodes what PLAN 3.7 / R2-B2 / R2-M7 / R2-m7 require. Nothing in the code was fixed."""

import anyio
import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.server import deadlines
from threeds_mcp.server.facade import LumaCheck

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def ready(**kw):
    rig = make_screen_rig(state_dir(), **kw)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    return rig


# ---- V1: a context bootstrapped once is trusted for ever ---------------------------------------------------
async def test_v1_confirm_bootstrapped_test_app_is_reverified_before_the_combo_goes_out(isolated_env):
    """gdb_attach off: the context came from ONE human 'y'. Two hours later (the user may have pressed HOME or
    started a game on the console; nothing observes that) the macro sends the combo + A with test-app privileges
    (wide window, recovery B, no outside-combo check) and asks nothing before the first packet."""
    rig = await ready(flags=())
    asked_at_bootstrap = len([q for q, _t in rig.guard.confirms if "test app" in q])
    rig.clock.advance(2 * 3600.0)
    await rig.text("n3ds_screenshot")
    asked_now = len([q for q, _t in rig.guard.confirms if "test app" in q])
    assert not rig.guard.plays or asked_now > asked_at_bootstrap, (
        "a 2 h old confirm-only test_app context was trusted: the combo was played with no fresh 'Is the test app in front?'"
    )


# ---- V2: the g_frame 'proof' after a failed play can be taken before the menu freezes the app ------------------
async def test_v2_failed_open_play_with_a_still_running_app_does_not_leave_the_menu_open(isolated_env):
    """The guard plays only the combo (120 ms) and reports failure. Rosalina's menu opens and suspends the app a
    moment LATER (here 0.6 s). The g_frame check runs at once, sees the counter move twice and calls it proof the
    menu is closed: FAILED, no latch, but the menu is open and the next tool's input lands in it."""
    rig = await ready()
    world, guard = rig.world, rig.guard
    original = guard.play

    async def late_freeze(script):
        outcome = await original(script)
        if world.pauses and world.pauses[-1][1] is None:
            world.pauses[-1][0] += 0.6
        return outcome

    guard.play = late_freeze  # type: ignore[method-assign]
    guard.abort_after_steps = 1
    await rig.text("n3ds_screenshot")
    rig.clock.advance(1.0)  # the menu has opened by now
    assert guard.latch_calls or world.state == "closed", (
        f"menu state {world.state!r}, no latch: a play_failed + 'advancing' g_frame read is not proof (needs a settle time)"
    )


# ---- V3: the macro's shield has no bound, so the gate deadline can never fire inside it ---------------------
async def test_v3_a_hung_sd_call_inside_the_shield_still_ends_at_the_deadline(isolated_env, monkeypatch):
    monkeypatch.setattr(deadlines, "SHOT_GFRAME_DEADLINE_S", 0.5)
    rig = await ready()
    release = anyio.Event()
    original = rig.files.exists

    async def hung_exists(path):
        if path.endswith("_bot.bmp"):
            await release.wait()  # a vFile stat that never answers (Wi-Fi drop mid-macro)
        return await original(path)

    rig.files.exists = hung_exists  # type: ignore[method-assign]
    done: list[str] = []

    async def run():
        done.append(await rig.text("n3ds_screenshot"))

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            await anyio.sleep(2.0)
            finished = bool(done)
            release.set()  # let the shielded section end so the test itself can finish
    finally:
        release.set()
    assert finished, "deadline 0.5 s but the call was still inside the unbounded shield after 2 s (mutex held)"
    assert done[0].startswith(("UNKNOWN", "LATCH")), done[0]


# ---- V4: a calibrated shot_t_ms the script validator rejects is only discovered AFTER combo + A ---------------
async def test_v4_unplayable_shot_t_is_refused_before_the_first_packet(isolated_env):
    """shot_t_ms was calibratable down to 1 (PLAN 2.1) but a step is 17-2000 ms: the close script would fail
    validation after the menu is already open -> latch. Since the wiring the calibration's own range starts at
    17 ms, so such a file makes the server inert (no console tool at all) and nothing is ever played."""
    rig = make_screen_rig(state_dir(), calibration_extra="[params]\nshot_t_ms = 10\n")
    assert rig.rig.console.calibration.inert and "shot_t_ms" in rig.rig.console.calibration.reason
    assert "n3ds_screenshot" not in rig.harness.registry.names()  # type: ignore[attr-defined]
    assert rig.guard.plays == []


# ---- V5: the first (wide) sweep is sequential stats when lane F offers no exists_many -------------------------
async def test_v5_wide_sweep_over_sequential_stats_still_finds_the_name(isolated_env):
    """Lane F's SdFiles has neither exists_many nor read_range (checked on lane-f), so ShotCard falls back to one stat
    after the other. The first test-app shot scans a +-1000 ms window (~1800 names) nearest-to-centre first, once, while
    the file only appears 0.3 s after A; at 15 ms per stat the sweep takes ~27 s, the centre was visited before the
    file existed, and the next rescan starts at now - half - 600 ms, which no longer contains it -> 'missed' -> latch
    (probe/shot.py rescanned from scanned_to - 600 ms; the 6 s TOP_WAIT and 15 s deadline also cannot hold a sweep that long)."""
    rig = await ready(calibration_extra="[params]\nshot_a_to_name_ms = 325\n")  # a well calibrated delay: centre within ~3 ms
    rig.files.exists_many = None  # type: ignore[assignment]  # what lane F really offers
    original = rig.files.exists

    async def one_stat(path):
        rig.clock.advance(0.015)
        return await original(path)

    rig.files.exists = one_stat  # type: ignore[method-assign]
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("OK"), text
    assert rig.guard.latch_calls == []


# ---- V6: a cancel during the pull leaves the shot on the SD for good --------------------------------------
async def test_v6_cancel_during_the_pull_still_cleans_up_this_runs_shot(isolated_env):
    rig = await ready()
    original = rig.files.read_range

    pulling = anyio.Event()

    async def slow_read(path, offset, count):
        pulling.set()
        await anyio.sleep(1.0)
        return await original(path, offset, count)

    rig.files.read_range = slow_read  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:  # cancel once the pull has started (a fixed 0.3 s flaked under load)
        tg.start_soon(rig.call, "n3ds_screenshot")
        with anyio.fail_after(5.0):
            await pulling.wait()
        await anyio.sleep(0.05)
        tg.cancel_scope.cancel()
    assert rig.files.deleted, "cancelled mid-pull: the shot (top + bot) stays on the SD, never claimed, never deleted"


# ---- V7: check 7 (Luma version / debugger) is skipped for tools that read GDB --------------------------------
async def test_v7_screenshot_with_the_g_frame_provider_runs_gate_check_7(isolated_env):
    rig = await ready()
    rig.gdb.check_result = LumaCheck(True, "v99.0", True)  # an untested Luma version
    text = await rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED") and rig.guard.plays == [], text


# ---- V8: the image never reaches the model -------------------------------------------------------------------
async def test_v8_screenshot_reply_carries_an_image_block(isolated_env):
    rig = await ready()
    result = await rig.call("n3ds_screenshot")
    kinds = [block.type for block in result.content]
    assert "image" in kinds, f"reply blocks: {kinds} (ImageResult is rendered as text only; PLAN 3.7 'top inline by default')"


# ---- the macro's top-name sweep is batched through exists_many, never stat by stat ---------------------------
async def test_the_top_sweep_stats_in_pipelined_batches(isolated_env):
    from threeds_mcp.screens.timing import STAT_PIPELINE

    rig = await ready()
    batches: list[list[str]] = []
    singles: list[str] = []
    many, one = rig.files.exists_many, rig.files.exists

    async def spy_many(paths):
        batches.append(list(paths))
        return await many(paths)

    async def spy_one(path):
        singles.append(path)
        return await one(path)

    rig.files.exists_many, rig.files.exists = spy_many, spy_one  # type: ignore[method-assign]
    assert (await rig.text("n3ds_screenshot")).startswith("OK")
    swept = {path for batch in batches for path in batch}
    assert batches and all(1 <= len(batch) <= STAT_PIPELINE for batch in batches)
    assert not swept & set(singles)
