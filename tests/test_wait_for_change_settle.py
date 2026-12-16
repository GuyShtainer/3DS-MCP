"""Amendment 1, I3: ``n3ds_wait_for_change`` with ``settle`` and ``image``, its budget, and the late shots."""

import base64
import json
from pathlib import Path

import pytest

from tests.fakes.screens import MenuConsole, make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.image import decode_png, make_test_bmp
from threeds_mcp.screens.macro import MacroResult
from threeds_mcp.screens.tools import build_screen_specs
from threeds_mcp.server.deadlines import WAIT_FOR_MAX_S, ToolBudget, wait_for_budget, wait_for_change_budget
from threeds_mcp.server.fixlines import FIX_LINES
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

NOT_SETTLED = Reason.NOT_SETTLED
REGION = [0, 0, 8, 8]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def world_with(levels):
    """A console whose top screen is flat grey: shot n (0-based) shows ``levels[min(n, len - 1)]``."""

    class Scripted(MenuConsole):
        def _begin_shot(self, t_a):
            shot_no = self.menu_log.count("shot")
            grey = levels[min(shot_no, len(levels) - 1)]
            self.top_img = make_test_bmp(40, 24, lambda x, y: (grey, grey, grey))
            super()._begin_shot(t_a)

    return Scripted


_LIVE: list = []


async def ready(levels, **kw):
    """A rig over a scripted world. The machine lock is per process, so an earlier rig of the test lets go first."""
    while _LIVE:
        _LIVE.pop().harness.gate.lock.release()
    rig = make_screen_rig(state_dir(), world_cls=world_with(levels), **kw)
    await rig.text("n3ds_context", name="test_app")
    _LIVE.append(rig)
    return rig


def record(rig):
    """Log (start, end, whole_screen) of every capture on the virtual clock."""
    log = []
    original = rig.screens.capture

    async def wrapper(session, captures, **kw):
        start = rig.clock.mono()
        try:
            return await original(session, captures, **kw)
        finally:
            log.append((start, rig.clock.mono(), captures[0].region is None))

    rig.screens.capture = wrapper
    return log


def payload(text):
    return json.loads(text.split("\n", 1)[1])


def shots(rig):
    return rig.world.menu_log.count("shot")


def split(result):
    text = next(b.text for b in result.content if b.type == "text")
    images = [decode_png(base64.b64decode(b.data)) for b in result.content if b.type == "image"]
    return text, images


def spec_of(rig):
    return next(s for s in build_screen_specs(rig.screens, rig.rig.console) if s.name == "n3ds_wait_for_change")


# ---- the budget row -----------------------------------------------------------------------------
def test_the_budget_is_timeout_plus_one_shot_for_settle_and_two_for_the_screen():
    assert wait_for_change_budget(30).deadline_s == 30 == wait_for_budget(30).deadline_s
    assert wait_for_change_budget(30, False, "region") == wait_for_budget(30)
    assert wait_for_change_budget(30, True, "none").deadline_s == 45
    assert wait_for_change_budget(30, True, "region").deadline_s == 45
    assert wait_for_change_budget(30, False, "screen").deadline_s == 60
    assert wait_for_change_budget(30, True, "screen").deadline_s == 60
    assert wait_for_change_budget(30, True, "screen") == ToolBudget.of(60)  # the lease is the deadline + 2 s


def test_the_150_s_cap_applies_to_timeout_not_to_the_sum():
    assert WAIT_FOR_MAX_S == 150
    assert wait_for_change_budget(150, False, "screen").deadline_s == 180
    assert wait_for_change_budget(150, False, "screen").lease_required_s == 182
    assert wait_for_change_budget(150, True, "none").deadline_s == 165
    with pytest.raises(ValueError):
        wait_for_change_budget(151, False, "screen")
    with pytest.raises(ValueError):
        wait_for_budget(180)  # why the sum cannot go through the old row
    for bad in (0, -1):
        with pytest.raises(ValueError):
            wait_for_change_budget(bad)
    with pytest.raises(ValueError):
        wait_for_change_budget(10, False, "all")


async def test_the_tool_takes_its_budget_from_the_new_row(isolated_env):
    rig = await ready([10, 60])
    budget = spec_of(rig).budget
    assert budget({"timeout": 150, "image": "screen"}).deadline_s == 180
    assert budget({"timeout": 151, "image": "screen"}).deadline_s == 180  # clamped; the body REFUSES the 151
    assert budget({"timeout": 20, "settle": True}).deadline_s == 35
    assert budget({"timeout": 20}).deadline_s == 20
    assert budget({"timeout": 20, "image": "bogus", "settle": "yes"}).deadline_s == 20  # the body REFUSES these
    assert budget({}).deadline_s == 30


# ---- the defaults are today ---------------------------------------------------------------------
async def test_the_defaults_reproduce_todays_reply_byte_for_byte(isolated_env):
    rig = await ready([10, 60])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=30)
    assert text == 'OK: the region changed\n{\n  "score": 50.0\n}'
    rig = await ready([10, 10])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=30)
    # the whole DEADLINE reply, as cloud/p2a1 renders it (checked against that tree): the shot count, the timeout, no extras
    # K16: the DEADLINE reason's fix line now ends the text, before the data
    line = FIX_LINES[Reason.DEADLINE][0]
    assert text == f'FAILED deadline: not seen within 10 shots / 30 s {line}\n{{\n  "shots": 10\n}}'


async def test_image_none_ignores_scale(isolated_env):
    rig = await ready([10, 60])
    result = await rig.call("n3ds_wait_for_change", region=REGION, timeout=30, scale=4)
    assert [b.type for b in result.content] == ["text"]
    assert result.content[0].text == 'OK: the region changed\n{\n  "score": 50.0\n}'


# ---- settle -------------------------------------------------------------------------------------
async def test_settle_needs_exactly_two_equal_shots(isolated_env):
    rig = await ready([10, 60, 60])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=60, settle=True)
    data = payload(text)
    assert text.startswith("OK: the region changed and settled")
    assert data == {"score": 50.0, "shots": 3, "settle_score": 0.0}
    assert shots(rig) == 3  # baseline, the change shot, the settled shot: no more


async def test_settle_costs_at_least_one_more_shot_a_second_apart(isolated_env):
    rig = await ready([10, 60, 60])
    log = record(rig)
    assert (await rig.text("n3ds_wait_for_change", region=REGION, timeout=60)).startswith("OK")
    assert len(log) == 2
    rig = await ready([10, 60, 60])
    log = record(rig)
    assert (await rig.text("n3ds_wait_for_change", region=REGION, timeout=60, settle=True)).startswith("OK")
    assert len(log) == 3
    assert all(later[0] - earlier[0] >= 1.0 for earlier, later in zip(log, log[1:], strict=False))


async def test_a_screen_still_moving_costs_one_more_shot_per_step(isolated_env):
    rig = await ready([10, 60, 70, 80, 80])  # the change, three steps, then rest
    data = payload(await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True))
    assert data["shots"] == 5 and data["score"] == 50.0 and data["settle_score"] == 0.0
    assert shots(rig) == 5


async def test_a_step_inside_the_threshold_counts_as_settled(isolated_env):
    rig = await ready([10, 60, 64])  # 4 <= the default 6
    assert (await rig.text("n3ds_wait_for_change", region=REGION, timeout=60, settle=True)).startswith("OK")
    rig = await ready([10, 60, 64])
    data = payload(await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True, threshold=3.0))
    assert data["shots"] == 4  # 4 > 3: the 64 shot is not a rest yet, the next equal one is


async def test_a_flicker_never_settles_and_never_takes_an_eleventh_shot(isolated_env):
    rig = await ready([10, 60, 20, 70, 25, 75, 30, 80, 35, 85, 40, 90])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    assert text.startswith(f"FAILED {NOT_SETTLED.value}")
    data = payload(text)
    assert data["shots"] == 10 and data["change_score"] == 50.0 and data["score"] == 50.0
    assert shots(rig) == 10
    assert rig.guard.latch_calls == [] and rig.guard.latch_reason is None


async def test_no_change_at_all_is_deadline_even_with_settle(isolated_env):
    rig = await ready([10])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    assert text.startswith("FAILED deadline") and shots(rig) == 10


async def test_a_change_with_no_time_left_to_settle_is_not_settled(isolated_env):
    # a timeout that lets shot 2 start but not shot 3
    probe = await ready([10, 60, 60])
    plog = record(probe)
    await probe.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    timeout = (plog[1][0] - plog[0][0]) + 0.25
    rig = await ready([10, 60, 60])
    log = record(rig)
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=timeout, settle=True)
    assert text.startswith(f"FAILED {NOT_SETTLED.value}") and len(log) == 2
    assert payload(text)["shots"] == 2


# ---- image --------------------------------------------------------------------------------------
async def test_image_region_is_the_crop_of_the_change_shot_with_no_extra_shot(isolated_env):
    rig = await ready([10, 60])
    log = record(rig)
    result = await rig.call("n3ds_wait_for_change", region=[4, 2, 16, 8], timeout=30, image="region")
    text, images = split(result)
    data = payload(text)
    assert text.startswith("OK: the region changed") and len(log) == 2 and not any(whole for *_, whole in log)
    assert [(i.width, i.height) for i in images] == [(16, 8)] and images[0].rgb[:3] == bytes((60, 60, 60))
    assert data["image"] == "region" and data["inline"] == ["top"] and data["inline_scale"] == 1
    assert data["inline_size"] == {"top": [16, 8]} and data["shots"] == 2 and data["score"] == 50.0
    assert decode_png(Path(data["paths"]["top"]).read_bytes()).width == 16


async def test_image_region_after_settle_is_the_settled_shot(isolated_env):
    rig = await ready([10, 60, 64])
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=60, settle=True, image="region"))
    assert text.startswith("OK: the region changed and settled")
    assert images[0].rgb[:3] == bytes((64, 64, 64))  # the later shot of the pair


@pytest.mark.parametrize(("scale", "size"), [(2, (8, 4)), (4, (4, 2))])
async def test_image_region_is_scaled_inline_and_full_size_on_disk(isolated_env, scale, size):
    rig = await ready([10, 60])
    text, images = split(
        await rig.call("n3ds_wait_for_change", region=[0, 0, 16, 8], timeout=30, image="region", scale=scale)
    )
    data = payload(text)
    assert [(i.width, i.height) for i in images] == [size] and data["inline_size"] == {"top": list(size)}
    full = decode_png(Path(data["paths"]["top"]).read_bytes())
    assert (full.width, full.height) == (16, 8)


async def test_image_screen_is_one_more_whole_screen_capture(isolated_env):
    rig = await ready([10, 60, 60])
    log = record(rig)
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=30, image="screen", scale=2))
    data = payload(text)
    assert [whole for *_, whole in log] == [False, False, True] and shots(rig) == 3
    assert [(i.width, i.height) for i in images] == [(20, 12)] and data["inline_size"] == {"top": [20, 12]}
    assert data["image"] == "screen" and data["shots"] == 3
    assert decode_png(Path(data["paths"]["top"]).read_bytes()).width == 40  # the full screen stays on disk


async def test_image_screen_after_settle(isolated_env):
    rig = await ready([10, 60, 60])
    log = record(rig)
    text, images = split(
        await rig.call("n3ds_wait_for_change", region=REGION, timeout=60, settle=True, image="screen", scale=4)
    )
    assert text.startswith("OK: the region changed and settled") and len(log) == 4 and log[-1][2]
    assert [(i.width, i.height) for i in images] == [(10, 6)]
    assert payload(text)["shots"] == 4


async def test_the_bottom_screen_image(isolated_env):
    rig = await ready([10, 60])
    result = await rig.call("n3ds_wait_for_change", region=REGION, timeout=30, screen="bottom", image="screen")
    text, images = split(result)  # the bottom screen of the fake world never changes
    assert text.startswith("FAILED deadline") and images == []


async def test_only_an_ok_result_carries_an_image(isolated_env):
    rig = await ready([10])
    for kw in ({"settle": True, "image": "screen"}, {"image": "region"}):
        text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=150, **kw))
        assert text.startswith("FAILED deadline") and images == []
    rig = await ready([10, 60, 20, 70, 25, 75, 30, 80, 35, 85])
    text, images = split(
        await rig.call("n3ds_wait_for_change", region=REGION, timeout=150, settle=True, image="screen")
    )
    assert text.startswith(f"FAILED {NOT_SETTLED.value}") and images == [] and "paths" not in payload(text)


async def test_the_extra_shot_failing_ends_as_todays_failure_without_an_image(isolated_env):
    rig = await ready([10, 60, 60])
    original = rig.screens.capture

    async def failing(session, captures, **kw):
        if captures[0].region is None:
            return MacroResult(status="pull_failed", note="no such file")
        return await original(session, captures, **kw)

    rig.screens.capture = failing
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=60, image="screen"))
    assert text.startswith("FAILED internal") and "pull_failed" in text and images == []
    assert rig.guard.latch_reason is None


async def test_a_failing_shot_in_the_loop_stops_it(isolated_env):
    rig = await ready([10, 60])
    original = rig.screens.capture
    calls = []

    async def failing(session, captures, **kw):
        calls.append(captures)
        if len(calls) == 2:
            return MacroResult(status="missed", note="gone")
        return await original(session, captures, **kw)

    rig.screens.capture = failing
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=60, settle=True, image="screen")
    assert text.startswith("FAILED play_failed") and len(calls) == 2


# ---- the shot cap ---------------------------------------------------------------------------------
async def test_settle_and_screen_a_change_on_shot_9_is_not_settled_never_an_11th_shot(isolated_env):
    rig = await ready([10] * 8 + [60, 60, 60])  # the 9th shot is the change
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True, image="screen")
    assert text.startswith(f"FAILED {NOT_SETTLED.value}") and "did not settle" in text
    assert shots(rig) == 9  # the 10th is kept for the extra capture, and the settle needs one first


async def test_settle_and_screen_a_change_on_shot_8_still_settles_with_the_extra_as_the_10th(isolated_env):
    rig = await ready([10] * 7 + [60, 60, 60])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True, image="screen")
    assert text.startswith("OK: the region changed and settled") and payload(text)["shots"] == 10
    assert shots(rig) == 10


async def test_screen_without_settle_a_change_first_seen_after_shot_9_is_deadline(isolated_env):
    rig = await ready([10] * 9 + [60, 60])  # the change would be shot 10
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, image="screen")
    assert text.startswith("FAILED deadline") and "not seen within 9 shots" in text
    assert shots(rig) == 9


async def test_screen_without_settle_a_change_on_shot_9_still_gets_its_extra_capture(isolated_env):
    rig = await ready([10] * 8 + [60])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, image="screen")
    assert text.startswith("OK: the region changed") and shots(rig) == 10


async def test_without_the_screen_image_all_ten_shots_are_polling_shots(isolated_env):
    rig = await ready([10] * 9 + [60])
    assert (await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, image="region")).startswith("OK")
    assert shots(rig) == 10
    rig = await ready([10] * 9 + [60, 60])
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    assert text.startswith(f"FAILED {NOT_SETTLED.value}") and shots(rig) == 10


# ---- refusals before any shot -------------------------------------------------------------------------
@pytest.mark.parametrize(("region", "scale"), [([0, 0, 37, 16], 2), ([0, 0, 16, 15], 2), ([0, 0, 18, 16], 4), ([0, 0, 17, 17], 4)])
async def test_a_region_the_scale_does_not_divide_is_refused_and_sends_nothing(isolated_env, region, scale):
    rig = await ready([10, 60])
    plays = len(rig.guard.plays)
    reads = len(rig.gdb.reads)
    text = await rig.text("n3ds_wait_for_change", region=region, timeout=30, image="region", scale=scale)
    assert text.startswith("REFUSED bad_argument") and f"not divisible by scale {scale}" in text
    assert f"{region[2]}x{region[3]}" in text
    assert len(rig.guard.plays) == plays and rig.world.menu_log == [] and len(rig.gdb.reads) == reads
    assert rig.guard.latch_calls == []


async def test_divisible_regions_and_scale_one_are_accepted(isolated_env):
    rig = await ready([10, 60])
    assert (await rig.text("n3ds_wait_for_change", region=[0, 0, 37, 15], timeout=30, image="region")).startswith("OK")
    rig = await ready([10, 60])
    # image="screen" and image="none" never check the region: whole screens divide, and no image needs it
    assert (await rig.text("n3ds_wait_for_change", region=[0, 0, 37, 15], timeout=30, image="screen", scale=4)).startswith("OK")


async def test_a_bad_image_mode_or_settle_is_refused_before_any_shot(isolated_env):
    rig = await ready([10, 60])
    from threeds_mcp.server.facade import Console  # noqa: F401  (the spec's fn is called in-process below)

    spec = spec_of(rig)
    from threeds_mcp.server.results import Refused

    for kw in ({"image": "all"}, {"settle": "yes"}, {"scale": 3}):
        with pytest.raises(Refused) as caught:
            await spec.fn(None, REGION, **kw)  # nothing before the checks touches the session
        assert caught.value.reason is Reason.BAD_ARGUMENT
    assert rig.world.menu_log == []


async def test_timeout_150_with_the_screen_image_is_accepted_and_151_is_not(isolated_env):
    rig = await ready([10, 60])
    result = await rig.text("n3ds_wait_for_change", region=REGION, timeout=150, image="screen")
    assert result.startswith("OK: the region changed")
    assert spec_of(rig).budget({"timeout": 150, "image": "screen"}).deadline_s == 180
    before = shots(rig)
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=151, image="screen")
    assert text.startswith("REFUSED bad_argument") and shots(rig) == before


async def test_the_flag_off_refusal_stays(isolated_env):
    rig = await ready([10, 60], flags=())
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=10, settle=True, image="screen")
    assert text.startswith("REFUSED flag_off") and rig.world.menu_log == []


# ---- the late shots ---------------------------------------------------------------------------------
async def test_a_change_at_the_last_moment_with_the_screen_image_ends_inside_the_budget(isolated_env):
    # Measure when shot 2 starts, then let it start 0.25 s before the timeout.
    probe = await ready([10, 60, 60])
    plog = record(probe)
    await probe.text("n3ds_wait_for_change", region=REGION, timeout=150)
    timeout = (plog[1][0] - plog[0][0]) + 0.25
    rig = await ready([10, 60, 60])
    log = record(rig)
    t0 = rig.clock.mono()
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=timeout, image="screen"))
    deadline = spec_of(rig).budget({"timeout": timeout, "image": "screen"}).deadline_s
    assert deadline == pytest.approx(timeout + 30)
    assert text.startswith("OK: the region changed") and len(images) == 1
    assert log[1][0] - log[0][0] < timeout  # the change shot started inside the timeout
    start, end, whole = log[-1]
    assert whole and start - log[0][0] <= timeout + 15 and end - log[0][0] <= timeout + 30
    assert rig.clock.mono() - t0 <= deadline and rig.guard.latch_reason is None


async def test_with_settle_a_change_and_a_settle_shot_at_the_last_moment_end_inside_the_budget(isolated_env):
    probe = await ready([10, 60, 60])
    plog = record(probe)
    await probe.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    timeout = (plog[2][0] - plog[0][0]) + 0.25  # shot 3, the settle shot, starts 0.25 s before the timeout
    for image, extra_budget in (("none", 15.0), ("screen", 30.0)):
        rig = await ready([10, 60, 60])
        log = record(rig)
        t0 = rig.clock.mono()
        text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=timeout, settle=True, image=image)
        deadline = spec_of(rig).budget({"timeout": timeout, "settle": True, "image": image}).deadline_s
        assert deadline == pytest.approx(timeout + extra_budget)
        assert text.startswith("OK: the region changed and settled"), text  # OK or FAILED, never UNKNOWN
        assert log[2][0] - log[0][0] < timeout
        assert rig.clock.mono() - t0 <= deadline and rig.guard.latch_reason is None


async def test_with_settle_a_change_shot_at_the_last_moment_is_failed_not_unknown(isolated_env):
    probe = await ready([10, 60, 60])
    plog = record(probe)
    await probe.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    timeout = (plog[1][0] - plog[0][0]) + 0.25  # the change shot starts at timeout - 0.25, the settle shot cannot start
    rig = await ready([10, 60, 60])
    t0 = rig.clock.mono()
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=timeout, settle=True, image="screen")
    deadline = spec_of(rig).budget({"timeout": timeout, "settle": True, "image": "screen"}).deadline_s
    assert text.startswith(f"FAILED {NOT_SETTLED.value}") and not text.startswith("UNKNOWN")
    assert rig.clock.mono() - t0 <= deadline and rig.guard.latch_reason is None


# ---- the late shots on a slow world, and the time the gate spends before the body -----------------------------
SLOW_EXTRA_S = 11.21  # a shot of 3.29 s on the model clock plus this is about 14.5 s, just under SHOT_GFRAME_DEADLINE_S


def slow_world(rig):
    """Make every capture take ~14.5 s of virtual time (a shot that ends just inside its own 15-s deadline)."""
    original = rig.screens.capture

    async def slow(session, captures, **kw):
        result = await original(session, captures, **kw)
        rig.clock.advance(SLOW_EXTRA_S)
        return result

    rig.screens.capture = slow


def virtual_gate(monkeypatch, rig, deadline_s, preloop_s=0.0):
    """Let ``GateSession.time_left_s`` follow the model clock: the call's deadline, less ``preloop_s`` the gate spent
    before the body, less the virtual time since the call started. (The real one counts real seconds, which a model
    clock does not move.) Returns the call's start on the model clock."""
    from threeds_mcp.server.gate import GateSession

    t0 = rig.clock.mono()
    monkeypatch.setattr(GateSession, "time_left_s", lambda self: deadline_s - preloop_s - (rig.clock.mono() - t0))
    return t0


async def slow_timeout(**kw):
    """The timeout that lets shot 2 start 0.25 s before it, in the slow world."""
    probe = await ready([10, 60, 60], **kw)
    slow_world(probe)
    plog = record(probe)
    await probe.text("n3ds_wait_for_change", region=REGION, timeout=150)
    assert 14.0 < plog[0][1] - plog[0][0] < 15.0  # the slow shot is ~14.5 s
    return (plog[1][0] - plog[0][0]) + 0.25


async def test_slow_shots_the_extra_capture_starts_by_timeout_plus_15_and_ends_by_timeout_plus_30(isolated_env, monkeypatch):
    timeout = await slow_timeout()
    rig = await ready([10, 60, 60])
    slow_world(rig)
    log = record(rig)
    deadline = spec_of(rig).budget({"timeout": timeout, "image": "screen"}).deadline_s
    assert deadline == pytest.approx(timeout + 30)
    t0 = virtual_gate(monkeypatch, rig, deadline)
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=timeout, image="screen"))
    assert text.startswith("OK: the region changed") and len(images) == 1
    assert log[1][0] - t0 < timeout  # the change shot started inside the timeout, 0.25 s before the end of it
    start, end, whole = log[-1]
    assert whole and start - t0 <= timeout + 15 and end - t0 <= timeout + 30
    assert end - start > 14.0  # it really was a slow capture: only the +15/+30 margin holds it
    assert rig.guard.latch_reason is None


async def test_slow_shots_with_settle_the_settle_shot_ends_inside_timeout_plus_15(isolated_env, monkeypatch):
    probe = await ready([10, 60, 60])
    slow_world(probe)
    plog = record(probe)
    await probe.text("n3ds_wait_for_change", region=REGION, timeout=150, settle=True)
    timeout = (plog[2][0] - plog[0][0]) + 0.25  # the settle shot (shot 3) starts 0.25 s before the timeout
    rig = await ready([10, 60, 60])
    slow_world(rig)
    log = record(rig)
    deadline = spec_of(rig).budget({"timeout": timeout, "settle": True}).deadline_s
    assert deadline == pytest.approx(timeout + 15)
    t0 = virtual_gate(monkeypatch, rig, deadline)
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=timeout, settle=True)
    assert text.startswith("OK: the region changed and settled"), text
    assert log[2][0] - t0 < timeout and log[2][1] - t0 <= timeout + 15 and log[2][1] - log[2][0] > 14.0
    assert rig.guard.latch_reason is None


@pytest.mark.parametrize("preloop_s", [0.0, 0.1, 4.0])
async def test_time_the_gate_spent_before_the_body_is_taken_from_the_margin(isolated_env, monkeypatch, preloop_s):
    # The budget's slack is counted from the call's start but `timeout` from the body's. A change shot that starts 0.25 s
    # before the timeout needs two more slow captures (to about timeout + 29.3): inside the budget only while the gate
    # spent less than ~0.7 s before the body. Past that the loop stops like it ran out of shots (FAILED deadline).
    timeout = await slow_timeout()
    rig = await ready([10, 60, 60])
    slow_world(rig)
    log = record(rig)
    deadline = spec_of(rig).budget({"timeout": timeout, "image": "screen"}).deadline_s
    t0 = virtual_gate(monkeypatch, rig, deadline, preloop_s)
    text = await rig.text("n3ds_wait_for_change", region=REGION, timeout=timeout, image="screen")
    assert not text.startswith("UNKNOWN") and rig.guard.latch_reason is None
    assert rig.clock.mono() - t0 + preloop_s <= deadline  # inside the budget, counting the time before the body
    if preloop_s <= 0.1:
        assert text.startswith("OK: the region changed") and len(log) == 3
    else:  # the change shot would have started but could not be held: FAILED deadline, menu closed, no 2nd shot
        assert text.startswith("FAILED deadline") and "not seen within 1 shots" in text and len(log) == 1


async def test_the_defaults_do_not_read_the_gate_time_at_all(isolated_env, monkeypatch):
    from threeds_mcp.server.gate import GateSession

    def boom(self):
        raise AssertionError("the default loop must be today's: no time_left_s")

    monkeypatch.setattr(GateSession, "time_left_s", boom)
    rig = await ready([10, 60])
    assert (await rig.text("n3ds_wait_for_change", region=REGION, timeout=30)).startswith("OK")
    rig = await ready([10, 60])
    assert (await rig.text("n3ds_wait_for_change", region=REGION, timeout=30, image="region")).startswith("OK")


# ---- image_error: the PNG never reached the disk ----------------------------------------------------------
async def test_a_png_that_cannot_be_written_stays_ok_and_says_image_error(isolated_env, monkeypatch):
    from threeds_mcp.screens import service

    def refuse(pixels):
        raise service.ImageError("cannot encode")

    rig = await ready([10, 60])
    monkeypatch.setattr(service, "encode_png", refuse)
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=30, image="region"))
    data = payload(text)
    assert text.startswith("OK: the region changed; no image (png_failed: top: cannot encode)") and images == []
    assert data["image_error"] == "png_failed: top: cannot encode" and data["inline"] == [] and "paths" not in data
    assert rig.guard.latch_reason is None


async def test_an_image_dropped_for_the_reply_budget_has_paths_and_no_image_error(isolated_env, monkeypatch):
    from threeds_mcp.screens import tools

    monkeypatch.setattr(tools, "REPLY_BUDGET_BYTES", 8192)  # nothing fits inline: the 8-KiB text reserve eats it
    rig = await ready([10, 60])
    text, images = split(await rig.call("n3ds_wait_for_change", region=REGION, timeout=30, image="region"))
    data = payload(text)
    assert text.startswith("OK") and images == [] and "read it by path" in text
    assert data["inline"] == [] and "top" in data["paths"] and "image_error" not in data


def test_not_settled_is_a_reason_code():
    assert Reason.NOT_SETTLED.value == "not_settled"
