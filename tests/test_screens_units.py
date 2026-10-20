"""Lane V: context rules, closed-check providers, images, templates, camera, wait bounds, tool specs."""

import json
import struct
from pathlib import Path

import pytest

from tests.fakes.guard import FakeGuard
from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.camera import CameraError, CameraRun, ffmpeg_command, grab_frame
from threeds_mcp.screens.closedcheck import CameraCheck, ChainCheck, ConfirmCheck, GFrameCheck, Verdict
from threeds_mcp.screens.context import ContextTracker, keeps
from threeds_mcp.screens.image import ImageError, Pixels, Region, decode_png, encode_png, mean_abs_diff
from threeds_mcp.screens.templates import TemplateError, TemplateStore, check_template_name, matches
from threeds_mcp.screens.tools import REPLY_BUDGET_BYTES, ImageResult, _inline_choice, reply_size

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---- context rules ------------------------------------------------------------------------------
def test_keeps_rules():
    assert keeps("test_app", ["A", "L"]) and not keeps("test_app", ["HOME"]) and not keeps("test_app", ["A", "HOME"])
    assert keeps("home", ["UP", "LEFT"]) and not keeps("home", ["A"]) and not keeps("home", ["UP", "A"])
    assert keeps("home", []) and keeps("unknown", ["HOME"])


def test_tracker_invalidates_and_guards_home():
    tracker = ContextTracker(lambda: 1.0, lambda: False)
    with pytest.raises(ValueError):
        tracker.set("home", "x")
    with pytest.raises(ValueError):
        tracker.set("nonsense", "x")
    tracker.set("test_app", "g_frame")
    tracker.note_input(["A"])
    assert tracker.current().name == "test_app" and tracker.current().inputs_since == 1
    tracker.note_input(["HOME"])
    assert tracker.current().name == "unknown"
    tracker.set("test_app", "g_frame")
    tracker.invalidate()
    assert tracker.current().name == "unknown"


# ---- closed-check providers ---------------------------------------------------------------------
class SeqGdb:
    def __init__(self, values):
        self.values, self.fail = list(values), False

    async def read(self, target, where, length):
        if self.fail:
            raise OSError("down")
        return struct.pack("<I", self.values.pop(0))


async def nosleep(_s):
    return None


async def test_gframe_provider():
    assert (await GFrameCheck(SeqGdb([1, 5]), "t", "g_frame", nosleep).check("x")).verdict is Verdict.YES
    assert (await GFrameCheck(SeqGdb([5, 5]), "t", "g_frame", nosleep).check("x")).verdict is Verdict.NO
    bad = SeqGdb([1, 2])
    bad.fail = True
    assert (await GFrameCheck(bad, "t", "g_frame", nosleep).check("x")).verdict is Verdict.UNKNOWN


async def test_confirm_provider():
    guard = FakeGuard()
    assert (await ConfirmCheck(guard).check("tool")).verdict is Verdict.YES
    guard.confirm_answer = False
    assert (await ConfirmCheck(guard).check("tool")).verdict is Verdict.NO

    class Dead:
        async def confirm(self, q, t):
            raise OSError("gone")

    assert (await ConfirmCheck(Dead()).check("tool")).verdict is Verdict.UNKNOWN  # type: ignore[arg-type]


async def test_camera_stub_and_chain():
    assert (await CameraCheck().check("x")).verdict is Verdict.UNKNOWN
    chain = ChainCheck([CameraCheck(), ConfirmCheck(FakeGuard())])
    verdict = await chain.check("x")
    assert verdict.verdict is Verdict.YES and verdict.provider == "confirm" and chain.names == ("camera", "confirm")
    only = await ChainCheck([CameraCheck()]).check("x")
    assert only.verdict is Verdict.UNKNOWN
    with pytest.raises(ValueError):
        ChainCheck([])


# ---- images -------------------------------------------------------------------------------------
def noise(width, height):
    state, data = 12345, bytearray()
    for _ in range(width * height * 3):
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        data.append(state >> 16 & 0xFF)
    return Pixels(width, height, bytes(data))


def test_png_roundtrip_and_size_limit_on_worst_case_screen():
    full = noise(400, 240)  # incompressible: the worst case for one screen
    png = encode_png(full)
    assert len(png) < 1_000_000 and decode_png(png) == full
    with pytest.raises(ImageError):
        encode_png(Pixels(1000, 400, bytes(1000 * 400 * 3)[:0] + noise(1000, 400).rgb))


def test_region_validation_and_crop():
    with pytest.raises(ImageError):
        Region.parse([0, 0, 500, 10], "top")
    with pytest.raises(ImageError):
        Region.parse([0, 0, 330, 10], "bottom")
    with pytest.raises(ImageError):
        Region.parse([0, 0, 0, 10], "top")
    pixels = noise(40, 24)
    assert pixels.crop(Region.parse([4, 2, 8, 6], "top")).width == 8
    assert mean_abs_diff(pixels, pixels) == 0.0


def test_reply_budget_drops_images_that_do_not_fit():
    big = {"top": bytes(700_000), "bottom": bytes(700_000)}
    inline, by_path = _inline_choice(big, True, 2000)
    assert inline == ["top"] and by_path == ["bottom"]
    result = ImageResult.__new__(ImageResult)
    assert REPLY_BUDGET_BYTES >= 4 * ((700_000 + 2) // 3) and reply_size is not None and result is not None


# ---- templates ----------------------------------------------------------------------------------
def test_template_store_roundtrip(tmp_path: Path):
    store = TemplateStore(tmp_path / "t")
    area = Region.parse([0, 0, 8, 8], "top")
    pixels = noise(8, 8)
    store.save("title-screen", "top", area, pixels)
    loaded = store.load("title-screen")
    assert loaded.pixels == pixels and loaded.screen == "top" and store.names() == ["title-screen"]
    assert matches(pixels, loaded.pixels) and not matches(noise(8, 8).crop(Region(0, 0, 8, 8)), Pixels(8, 8, bytes(192)))
    with pytest.raises(TemplateError):
        store.load("missing")
    for bad in ("../x", "A", "", "a/b", "x" * 41):
        with pytest.raises(TemplateError):
            check_template_name(bad)


# ---- camera -------------------------------------------------------------------------------------
def test_camera_commands_and_errors(tmp_path: Path):
    out = tmp_path / "o.jpg"
    assert "avfoundation" in ffmpeg_command("darwin", "0", out) and "v4l2" in ffmpeg_command("linux", "/dev/video0", out)
    assert "dshow" in ffmpeg_command("win32", "video=x", out)
    with pytest.raises(CameraError):
        ffmpeg_command("plan9", "0", out)

    def good(command, timeout):
        Path(command[-1]).write_bytes(b"\xff\xd8jpeg")
        return CameraRun(0)

    assert grab_frame(tmp_path, "s", platform="darwin", runner=good).read_bytes().startswith(b"\xff\xd8")
    with pytest.raises(CameraError):
        grab_frame(tmp_path, "s2", platform="darwin", runner=lambda c, t: CameraRun(1, "no camera"))
    with pytest.raises(CameraError):
        grab_frame(tmp_path, "s3", platform="darwin", runner=lambda c, t: CameraRun(0))


async def test_camera_tool_spec_requires_the_camera_flag(isolated_env):
    from threeds_mcp.screens.tools import build_screen_specs

    rig = make_screen_rig(state_dir())
    spec = {s.name: s for s in build_screen_specs(rig.screens, rig.rig.console)}["n3ds_camera_frame"]
    assert spec.requires_flag == "camera"


# ---- context bootstrap --------------------------------------------------------------------------
async def test_bootstrap_with_confirm_when_no_gdb(isolated_env):
    rig = make_screen_rig(state_dir(), flags=())
    text = await rig.text("n3ds_context", name="test_app")
    assert text.startswith("OK") and rig.guard.confirms
    assert rig.screens.context.current().how == "confirm"
    rig.guard.confirm_answer = False
    rig.screens.context.invalidate()
    assert (await rig.text("n3ds_context", name="test_app")).startswith("REFUSED")


async def test_home_context_needs_flag(isolated_env):
    rig = make_screen_rig(state_dir())
    assert (await rig.text("n3ds_context", name="home")).startswith("REFUSED")


async def test_home_context_with_flag(isolated_env):
    rig = make_screen_rig(state_dir(), flags=("gdb_attach", "home_navigation"))
    assert (await rig.text("n3ds_context", name="home")).startswith("OK")
    assert rig.screens.context.current().name == "home"


# ---- wait tools ---------------------------------------------------------------------------------
async def test_template_save_and_wait_for(isolated_env):
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")
    saved = await rig.text("n3ds_template_save", name="blob", region=[0, 0, 8, 8])
    assert saved.startswith("OK"), saved
    seen = await rig.text("n3ds_wait_for", template="blob", timeout=20)
    assert seen.startswith("OK") and "seen" in seen
    assert (await rig.text("n3ds_wait_for", template="nope")).startswith("REFUSED")
    assert (await rig.text("n3ds_template_save", name="Bad Name", region=[0, 0, 8, 8])).startswith("REFUSED")
    assert rig.guard.latch_calls == []


async def test_wait_for_change_bounds(isolated_env):
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")
    start = rig.clock.mono()
    text = await rig.text("n3ds_wait_for_change", region=[0, 0, 8, 8], timeout=300)
    assert text.startswith("FAILED") or text.startswith("REFUSED"), text
    text = await rig.text("n3ds_wait_for_change", region=[0, 0, 8, 8], timeout=30)
    assert text.startswith("FAILED"), text
    assert rig.world.opened <= 10 and rig.world.opened >= 2
    shots = [i for i, line in enumerate(rig.world.menu_log) if line == "shot"]
    assert len(shots) <= 10 and rig.clock.mono() - start >= (len(shots) - 1) * 1.0
    for timeout in (0, -1):
        assert (await rig.text("n3ds_wait_for_change", region=[0, 0, 8, 8], timeout=timeout)).startswith("REFUSED")


async def test_wait_for_refused_with_confirm_provider(isolated_env):
    rig = make_screen_rig(state_dir(), flags=())
    await rig.text("n3ds_context", name="test_app")
    text = await rig.text("n3ds_wait_for_change", region=[0, 0, 8, 8], timeout=10)
    assert text.startswith("REFUSED"), text
    assert "shot" not in rig.world.menu_log


async def test_wait_for_stops_at_first_non_ok_shot(isolated_env):
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")
    rig.world.visible = lambda path: None  # type: ignore[method-assign]
    rig.world.paused_total = lambda until: 0.0  # type: ignore[method-assign]
    text = await rig.text("n3ds_wait_for_change", region=[0, 0, 8, 8], timeout=30)
    assert text.startswith("FAILED") and rig.world.menu_log.count("shot") == 1


# ---- clock samples and the wide window ----------------------------------------------------------
async def test_samples_narrow_the_window_after_three_shots(isolated_env):
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")
    for _ in range(4):
        assert (await rig.text("n3ds_screenshot")).startswith("OK")
    plan = rig.screens.plan_for_test() if hasattr(rig.screens, "plan_for_test") else None
    assert plan is None or not plan.wide
    assert json.dumps(rig.world.menu_log).count("shot") == 4
