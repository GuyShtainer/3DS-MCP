"""M8b-2: the JPEG SHOT on the Mac, against the real C core in the fake console: the route, the retry one quality lower on
TOO_BIG, the raw fallback on LOW_MEMORY, both eyes (mask 7) on every snapshot rung, and the header rules for format 16."""

import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


KEY = bytes(range(32))


def shoot(fake_port: int, screens: int = 3, **kw) -> link.ShotResult:
    with link.LinkClient("127.0.0.1", fake_port, KEY) as client:
        return client.shot(screens, **kw)


def target_for(monkeypatch, port: int) -> None:
    monkeypatch.setattr(link, "default_link_target", lambda: link.LinkTarget("127.0.0.1", KEY, port))


def mean_diff(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)


def test_jpeg_shot_decodes_and_resembles_the_raw_shot(fake):
    port = fake("--fmt", "2", "--jpeg").port
    raw = shoot(port)
    jpeg = shoot(port, fmt=1, quality=0)
    assert set(jpeg.pixels) == {"top", "bottom"}
    for name in ("top", "bottom"):
        assert (jpeg.pixels[name].width, jpeg.pixels[name].height) == (raw.pixels[name].width, raw.pixels[name].height)
        assert mean_diff(jpeg.pixels[name].rgb, raw.pixels[name].rgb) < 40
        assert jpeg.headers[name].fmt == frames.FORMAT_JPEG and jpeg.headers[name].stride == 0
        assert 1 <= jpeg.headers[name].length <= 65512
    assert jpeg.authenticated


def test_half_size_is_half(fake):
    jpeg = shoot(fake("--fmt", "2", "--jpeg").port, fmt=1, quality=2, scale=2)
    assert jpeg.pixels["top"].width == 200 and jpeg.pixels["top"].height == 120


@pytest.mark.parametrize("refuse", ["0", "1", "3"])  # whole, pair, strip
def test_both_eyes_on_every_rung(fake, refuse):
    port = fake("--fmt", "2", "--jpeg", "--top-3d", "--arena-refuse", refuse).port
    jpeg = shoot(port, 7, fmt=1, quality=0)
    assert set(jpeg.pixels) == {"top", "top_right", "bottom"}
    assert jpeg.pixels["top"].rgb != jpeg.pixels["top_right"].rgb


def test_too_big_raises_with_its_name(fake):
    port = fake("--fmt", "2", "--jpeg", "--jpeg-cap", "300").port
    with pytest.raises(link.ConsoleError) as err:
        shoot(port, fmt=1, quality=0)
    assert err.value.name == "TOO_BIG"
    assert shoot(port).pixels["top"].width == 400  # the connection and the console are fine afterwards


def test_low_memory_raises_with_its_name(fake):
    port = fake("--fmt", "2", "--jpeg", "--jpeg-lowmem", "--arena-refuse", "9").port
    with pytest.raises(link.ConsoleError) as err:
        shoot(port, fmt=1, quality=0)
    assert err.value.name == "LOW_MEMORY"


def test_no_jpeg_capability_is_unsupported(fake):
    with pytest.raises(link.ConsoleError) as err:
        shoot(fake("--fmt", "2").port, fmt=1)
    assert err.value.name == "UNSUPPORTED"


def test_a_bad_quality_is_a_value_error(fake):
    with pytest.raises(ValueError):
        shoot(fake("--fmt", "2", "--jpeg").port, fmt=1, quality=4)


def parser():
    client = link.LinkClient.__new__(link.LinkClient)
    client._violation = lambda text: RuntimeError(text)  # type: ignore[method-assign]
    return client


def header(fmt: int, length: int, stride: int = 0, screen: int = 0, lines: int = 400) -> bytes:
    return frames.encode_image_header(frames.ImageHeader(screen, fmt, 240, lines, stride, 0, length, 0))


def test_format_16_is_taken_only_when_jpeg_was_asked_and_only_within_the_cap():
    good = header(frames.FORMAT_JPEG, 65512)
    assert parser()._parse_headers(good, 1, jpeg=True)[0].length == 65512
    for bad in (header(frames.FORMAT_JPEG, 65513), header(frames.FORMAT_JPEG, 0), header(frames.FORMAT_JPEG, 100, stride=960)):
        with pytest.raises(RuntimeError):
            parser()._parse_headers(bad, 1, jpeg=True)
    with pytest.raises(RuntimeError):  # format 16 in a raw answer
        parser()._parse_headers(good, 1, jpeg=False)
    with pytest.raises(RuntimeError):  # a raw header in a JPEG answer
        parser()._parse_headers(header(0, 384000, stride=960), 1, jpeg=True)


def test_half_flag_must_match_the_scale_asked():
    """F7: a header whose HALF flag disagrees with the scale in the request is a protocol violation, both ways."""
    full = frames.encode_image_header(frames.ImageHeader(0, frames.FORMAT_JPEG, 240, 400, 0, 0, 5000, 0))
    half = frames.encode_image_header(frames.ImageHeader(0, frames.FORMAT_JPEG, 120, 200, 0, frames.IMAGE_FLAG_HALF, 2000, 0))
    assert parser()._parse_headers(full, 1, jpeg=True, scale=1)[0].length == 5000
    assert parser()._parse_headers(half, 1, jpeg=True, scale=2)[0].length == 2000
    with pytest.raises(RuntimeError):  # half asked, a full-size header came back
        parser()._parse_headers(full, 1, jpeg=True, scale=2)
    with pytest.raises(RuntimeError):  # full asked, a HALF header came back
        parser()._parse_headers(half, 1, jpeg=True, scale=1)


def test_a_console_that_answers_the_other_scale_breaks_the_rules(fake, monkeypatch):
    port = fake("--fmt", "2", "--jpeg").port
    real = frames.encode_shot_request
    monkeypatch.setattr(frames, "encode_shot_request", lambda screens, fmt=0, quality=0, scale=1: real(screens, fmt, quality, 3 - scale))
    for scale in (1, 2):
        with pytest.raises(link.LinkProtocolError):
            shoot(port, fmt=1, quality=0, scale=scale)


# ---- the tool -------------------------------------------------------------------------------------------------------
def _fits_at_best(port: int, screens: int) -> bool:
    try:
        shoot(port, screens, fmt=1, quality=3)
    except link.ConsoleError:
        return False
    return True


async def test_tool_jpeg_route(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    port = fake("--fmt", "2", "--jpeg").port
    target_for(monkeypatch, port)
    text = await rig.text("n3ds_screenshot", which="both", route="link", format="jpeg")
    assert text.startswith("OK") and "raw shot instead" not in text and "JPEG" in text
    assert '"jpeg_quality": null' not in text  # a JPEG was taken, so its quality is named
    fits = [w for w in ("top", "bottom") if _fits_at_best(port, 1 if w == "top" else 2)]
    if not fits:
        pytest.skip("the fake scene does not fit 65,512 B at quality 3 on either screen")
    text = await rig.text("n3ds_screenshot", which=fits[0], route="link", format="jpeg")
    assert '"jpeg_quality": 3' in text and "retried" not in text  # the best quality worked at the first try


async def test_tool_retries_one_quality_lower_then_goes_raw(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg", "--jpeg-cap", "300").port)
    text = await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")
    assert text.startswith("OK") and "retried at 2" in text and "retried at 0" in text and "raw shot instead" in text
    assert '"jpeg_quality": null' in text  # raw was taken: no JPEG quality


async def test_tool_reports_the_quality_that_worked_after_a_retry(fake, monkeypatch, isolated_env):
    best = max(h.length for h in shoot(fake("--fmt", "2", "--jpeg").port, 1, fmt=1, quality=3).headers.values())
    least = max(h.length for h in shoot(fake("--fmt", "2", "--jpeg").port, 1, fmt=1, quality=0).headers.values())
    assert least < best  # the scene compresses differently at the two ends, so a cap between them forces a step down
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg", "--jpeg-cap", str(least)).port)
    text = await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")
    assert text.startswith("OK") and "retried at" in text and "raw shot instead" not in text
    quality = int(text.split('"jpeg_quality": ')[1].split(",")[0].split("}")[0])
    assert 0 <= quality < 3 and f"retried at {quality}" in text


@pytest.mark.parametrize("detail", ["1", "2"])
async def test_tool_goes_raw_when_the_encoder_is_busy(fake, monkeypatch, isolated_env, detail):
    """F7: BUSY is treated like LOW_MEMORY: the raw shot, a note with the detail, and no JPEG quality in the reply."""
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg", "--jpeg-busy", detail).port)
    text = await rig.text("n3ds_screenshot", which="both", route="link", format="jpeg")
    assert text.startswith("OK"), text
    assert f"JPEG busy (detail {detail}); raw shot instead" in text and '"jpeg_quality": null' in text


async def test_tool_one_deadline_for_the_whole_chain(fake, monkeypatch, isolated_env):
    """F7: every attempt of the retry chain is given what is left of one 20 s budget, not 20 s each."""
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg", "--jpeg-cap", "300").port)
    seen: list[float] = []
    real = link.LinkClient.shot
    clock = [100.0]
    monkeypatch.setattr("threeds_mcp.screens.tools.time.monotonic", lambda: clock[0])

    def shot(self, screens=3, **kw):
        seen.append(kw["deadline_s"])
        clock[0] += 4.0  # every attempt "takes" 4 s
        return real(self, screens, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", shot)
    text = await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")
    assert text.startswith("OK")
    assert seen[0] == pytest.approx(link.SHOT_DEADLINE_S) and seen == sorted(seen, reverse=True)
    assert seen[1] == pytest.approx(link.SHOT_DEADLINE_S - 4.0) and seen[-1] < link.SHOT_DEADLINE_S - 4.0 * (len(seen) - 2)


async def test_tool_raw_fallback_on_low_memory(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg", "--jpeg-lowmem", "--arena-refuse", "9").port)
    text = await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")
    assert text.startswith("OK") and "JPEG refused (LOW_MEMORY); raw shot instead" in text


async def test_tool_jpeg_right_eye(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg", "--top-3d").port)
    text = await rig.text("n3ds_screenshot", which="both", right_eye=True, route="link", format="jpeg")
    assert text.startswith("OK") and '"right_eye_sent": true' in text and "left eye only" not in text
