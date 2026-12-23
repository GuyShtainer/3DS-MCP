"""Amendment 1, I2: the scaled inline copy of ``n3ds_screenshot`` and the box filter ``image.downscale``."""

import ast
import base64
import json
import random
import time
from pathlib import Path

import pytest

from tests.fakes.screens import MenuConsole, make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens import tools as screen_tools
from threeds_mcp.screens.image import ImageError, Pixels, decode_png, downscale, make_test_bmp
from threeds_mcp.server.deadlines import screenshot_budget
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

PACKAGE = Path(screen_tools.__file__).resolve().parents[1]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def naive(pixels: Pixels, factor: int) -> Pixels:
    """The definition, one pixel and one channel at a time."""
    n = factor * factor
    out = bytearray()
    for oy in range(pixels.height // factor):
        for ox in range(pixels.width // factor):
            for c in range(3):
                total = sum(
                    pixels.rgb[((oy * factor + dy) * pixels.width + ox * factor + dx) * 3 + c]
                    for dy in range(factor)
                    for dx in range(factor)
                )
                out.append((total + n // 2) // n)
    return Pixels(pixels.width // factor, pixels.height // factor, bytes(out))


def noise(width: int, height: int, seed: int = 7) -> Pixels:
    rng = random.Random(seed)
    return Pixels(width, height, bytes(rng.randrange(256) for _ in range(width * height * 3)))


# ---- the filter ---------------------------------------------------------------------------------
def test_block_means_and_the_half_up_rounding():
    # One 2x2 block per output pixel; the red channel carries the case, green and blue stay independent.
    blocks = [
        ((1, 2, 3, 4), 3),  # 10 / 4 = 2.5 -> 3 (half up)
        ((1, 1, 1, 2), 1),  # 5 / 4 = 1.25 -> 1
        ((0, 0, 1, 1), 1),  # 2 / 4 = 0.5 -> 1 (half up)
        ((0, 0, 0, 1), 0),  # 1 / 4 = 0.25 -> 0
        ((255, 255, 255, 255), 255),
        ((255, 255, 254, 254), 255),  # 1018 / 4 = 254.5 -> 255
    ]
    width = 2 * len(blocks)
    rgb = bytearray(width * 2 * 3)
    for index, (values, _expected) in enumerate(blocks):
        for slot, value in enumerate(values):
            x, y = 2 * index + slot % 2, slot // 2
            rgb[(y * width + x) * 3 : (y * width + x) * 3 + 3] = bytes((value, 255 - value, 7))
    small = downscale(Pixels(width, 2, bytes(rgb)), 2)
    assert (small.width, small.height) == (len(blocks), 1)
    for index, (_values, expected) in enumerate(blocks):
        red, green, blue = small.rgb[index * 3 : index * 3 + 3]
        assert red == expected
        assert blue == 7
        assert green == (4 * 255 - sum(blocks[index][0]) + 2) // 4  # the green channel is its own mean


def test_factor_four_means_of_sixteen():
    # Left block all 0 except one 16, right block all 255 except one 254: sums 16 and 4079.
    rgb = bytearray()
    for y in range(4):
        for x in range(8):
            value = (16 if (x, y) == (0, 0) else 0) if x < 4 else (254 if (x, y) == (7, 3) else 255)
            rgb += bytes((value,) * 3)
    small = downscale(Pixels(8, 4, bytes(rgb)), 4)
    assert (small.width, small.height) == (2, 1)
    assert small.rgb == bytes((1, 1, 1, (4079 + 8) // 16,) + ((4079 + 8) // 16,) * 2)  # 1 and 255


@pytest.mark.parametrize("factor", [1, 2, 4])
def test_the_fast_filter_equals_the_definition(factor):
    image = noise(32, 16)
    assert downscale(image, factor) == naive(image, factor)


def test_scale_one_is_the_same_pixels():
    image = noise(12, 8)
    assert downscale(image, 1) is image


@pytest.mark.parametrize(("width", "height", "factor"), [(6, 4, 4), (5, 4, 2), (4, 6, 4), (7, 7, 2)])
def test_geometry_the_factor_does_not_divide_is_an_error(width, height, factor):
    with pytest.raises(ImageError, match="not divisible"):
        downscale(Pixels(width, height, bytes(width * height * 3)), factor)


@pytest.mark.parametrize("factor", [0, -2, True, 2.0, "2"])
def test_a_factor_that_is_not_a_whole_positive_number_is_an_error(factor):
    with pytest.raises(ImageError):
        downscale(Pixels(4, 4, bytes(48)), factor)


@pytest.mark.real_time
@pytest.mark.parametrize(("width", "height"), [(400, 240), (320, 240)])
@pytest.mark.parametrize("factor", [2, 4])
def test_every_whole_3ds_screen_divides(width, height, factor):
    start = time.monotonic()
    small = downscale(noise(width, height), factor)
    assert (small.width, small.height) == (width // factor, height // factor)
    assert time.monotonic() - start < 5  # pure Python, but a screen is only ~300k channel values


# ---- the screenshot tool --------------------------------------------------------------------------
def payload(text: str) -> dict:
    return json.loads(text.split("\n", 1)[1])


def blocks_of(result):
    texts = [b for b in result.content if b.type == "text"]
    images = [decode_png(base64.b64decode(b.data)) for b in result.content if b.type == "image"]
    return texts[0].text, images


async def ready(**kw):
    rig = make_screen_rig(state_dir(), **kw)
    await rig.text("n3ds_context", name="test_app")
    return rig


async def test_scale_one_is_today_and_reports_it(isolated_env):
    rig = await ready()
    text, images = blocks_of(await rig.call("n3ds_screenshot"))
    data = payload(text)
    assert (images[0].width, images[0].height) == (40, 24)
    assert data["inline_scale"] == 1 and data["inline_size"] == {"top": [40, 24]}
    assert data["inline"] == ["top"] and data["by_path_only"] == []


@pytest.mark.parametrize(("scale", "size"), [(2, (20, 12)), (4, (10, 6))])
async def test_the_inline_image_has_the_scaled_size(isolated_env, scale, size):
    rig = await ready()
    text, images = blocks_of(await rig.call("n3ds_screenshot", scale=scale))
    data = payload(text)
    assert [(i.width, i.height) for i in images] == [size]
    assert data["inline_scale"] == scale and data["inline_size"] == {"top": list(size)}


async def test_inline_all_scales_every_inline_copy(isolated_env):
    rig = await ready()
    text, images = blocks_of(await rig.call("n3ds_screenshot", which="both", inline_all=True, scale=2))
    assert [(i.width, i.height) for i in images] == [(20, 12), (16, 12)]
    assert payload(text)["inline_size"] == {"top": [20, 12], "bottom": [16, 12]}


async def test_the_full_png_on_disk_is_byte_for_byte_the_same_with_and_without_scale(isolated_env):
    rig = await ready()
    files = {}
    for scale in (1, 2, 4):
        data = payload(await rig.text("n3ds_screenshot", which="both", scale=scale))
        files[scale] = {name: Path(path).read_bytes() for name, path in data["paths"].items()}
    assert files[1] == files[2] == files[4]
    assert (decode_png(files[1]["top"]).width, decode_png(files[1]["bottom"]).width) == (40, 32)
    assert len({p for p in Path(data["paths"]["top"]).parent.glob("*_top.png")}) == 3  # three shots, three files


async def test_the_scaled_inline_copy_is_the_box_filter_of_the_full_image(isolated_env):
    rig = await ready()
    result = await rig.call("n3ds_screenshot", scale=4)
    text, images = blocks_of(result)
    full = decode_png(Path(payload(text)["paths"]["top"]).read_bytes())
    assert images[0] == downscale(full, 4)


async def test_a_failed_encode_of_the_scaled_copy_drops_only_that_copy(isolated_env, monkeypatch):
    rig = await ready()

    def broken(pixels):
        raise ImageError("cannot encode")

    monkeypatch.setattr(screen_tools, "encode_png", broken)
    result = await rig.call("n3ds_screenshot", scale=2)
    text, images = blocks_of(result)
    data = payload(text)
    assert text.startswith("OK") and images == []
    assert data["inline"] == [] and data["by_path_only"] == ["top"] and "inline copy dropped" in text
    assert decode_png(Path(data["paths"]["top"]).read_bytes()).width == 40  # the full PNG is untouched


class OddScreen(MenuConsole):
    """A 42-wide top screen: scale 4 does not divide it."""

    def __init__(self, clock, **kw):
        super().__init__(clock, **kw)
        self.top_img = make_test_bmp(42, 24, lambda x, y: (x * 5 % 256, y * 9 % 256, 33))


async def test_a_size_the_scale_does_not_divide_drops_the_copy_not_the_shot(isolated_env):
    rig = await ready(world_cls=OddScreen)
    text, images = blocks_of(await rig.call("n3ds_screenshot", scale=4))
    assert text.startswith("OK") and images == [] and "not divisible" in text
    assert decode_png(Path(payload(text)["paths"]["top"]).read_bytes()).width == 42
    text, images = blocks_of(await rig.call("n3ds_screenshot", scale=2))
    assert [(i.width, i.height) for i in images] == [(21, 12)]


async def test_a_scale_outside_1_2_4_is_not_a_shot(isolated_env):
    rig = await ready()
    shots = rig.world.menu_log.count("shot")
    with pytest.raises(Exception, match="1, 2 or 4"):  # the SDK's schema stops it before the gate
        await rig.call("n3ds_screenshot", scale=3)
    assert rig.world.menu_log.count("shot") == shots


@pytest.mark.parametrize("scale", [0, 3, 8, True, 2.0, "2", None])
def test_an_in_process_caller_with_a_bad_scale_is_refused(scale):
    with pytest.raises(Refused) as caught:
        screen_tools._check_scale(scale)
    assert caught.value.reason is Reason.BAD_ARGUMENT


def test_the_screenshot_budget_does_not_depend_on_scale():
    assert screenshot_budget("g_frame", 0).deadline_s == 15.0


# ---- lint ---------------------------------------------------------------------------------------
def test_downscale_is_used_only_by_the_screen_tools():
    """A scaled image is never matched, stored as a template or used by a closed check."""
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        if path.name == "image.py" and path.parent.name == "screens":
            continue
        if path in (PACKAGE / "screens" / "tools.py", PACKAGE / "screens" / "streamtools.py", PACKAGE / "link" / "streamview.py"):
            continue  # the live-screen tools and the contact sheet: inline views only, never matched or stored as templates
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            imported = isinstance(node, ast.ImportFrom) and any(a.name == "downscale" for a in node.names)
            named = isinstance(node, ast.Attribute) and node.attr == "downscale"
            if imported or named:
                offenders.append(str(path.relative_to(PACKAGE)))
    assert offenders == []
    assert "downscale" in (PACKAGE / "screens" / "tools.py").read_text(encoding="utf-8")
