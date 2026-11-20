"""S2-1: the lossless SHOT (format 2) on the Mac. The decoder against the Python model (tools/lossless_pregate.py) and the
host fixtures, malformed streams, the client against the real C core in the fake console (every pixel format, both eyes on
every snapshot rung, a padded stride, the capability bit), and the tool's argument and its refusal."""

import importlib.util
import random
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames, lossless

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[2]
KEY = bytes(range(32))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _model():
    spec = importlib.util.spec_from_file_location("lossless_pregate", ROOT / "tools" / "lossless_pregate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["lossless_pregate"] = module  # the module's dataclasses look themselves up here
    spec.loader.exec_module(module)
    return module


lp = _model()


def model_wire(native: bytes, bpp: int) -> bytes:
    """One screen as the console sends it: the strip rule of the model."""
    strip = lp.STRIP_LINES * 240 * bpp
    out = bytearray()
    for start in range(0, len(native), strip):
        chunk = native[start : start + strip]
        body = lp.qoi_encode(chunk, bpp)
        out += b"\x00" + chunk if len(body) + 2 >= len(chunk) else b"\x01" + struct.pack("<H", len(body)) + body
    return bytes(out)


def synth(bpp: int, lines: int, seed: int, kind: str) -> bytes:
    rng = random.Random(seed)
    out = bytearray()
    for line in range(lines):
        for x in range(240):
            if kind == "flat":
                r, g, b = 12, 200, 99
            elif kind == "noise":
                r, g, b = rng.randrange(256), rng.randrange(256), rng.randrange(256)
            else:  # ramp with a little noise: small differences, luma, indexes
                r, g, b = (x + line) & 255, (2 * x) & 255, (x * 3 + rng.randrange(3)) & 255
            out += bytes((b, g, r)) if bpp == 3 else struct.pack("<H", ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3))
    return bytes(out)


# ---- the decoder ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bpp", [3, 2])
@pytest.mark.parametrize("kind", ["flat", "noise", "ramp"])
@pytest.mark.parametrize("lines", [400, 320, 8, 24])
def test_decoder_reads_the_models_wire(bpp, kind, lines):
    native = synth(bpp, lines, 5, kind)
    wire = model_wire(native, bpp)
    assert len(wire) <= len(native) + -(-lines // 16)  # raw plus a byte a strip, at most
    pixels, end = lossless.decode_screen(wire, 0, lines, bpp)
    assert pixels == native and end == len(wire)


def test_decoder_reads_every_stored_screen_of_the_host_fixture():
    vectors = ROOT / "rosalina-mcp" / "host" / "lossless_vectors.bin"  # generated, git-ignored: make it when it is missing
    if not vectors.exists():
        subprocess.run([sys.executable, "-I", str(ROOT / "tools" / "gen_lossless_vectors.py")], check=True, cwd=ROOT, capture_output=True)
    data = vectors.read_bytes()
    assert data[:4] == b"LZV1"
    count = struct.unpack("<H", data[4:6])[0]
    pos, seen = 6, 0
    for _ in range(count):
        screen, bpp, lines, name, length = struct.unpack("<BBH8sI", data[pos : pos + 16])
        pos += 16
        wire = data[pos : pos + length]
        pos += length
        scene = name.rstrip(b"\0").decode()
        sname = "top" if screen == 0 else "bottom"
        width, height = lp.SCREENS[sname]
        native = lp.pack(lp.SCENES[scene](width, height, random.Random(f"20261120-{scene}-{sname}")).native(), bpp)
        assert lossless.decode_screen(wire, 0, lines, bpp) == (native, length)
        seen += 1
    assert seen == 16 and pos == len(data)


def test_several_screens_in_one_buffer_are_read_in_turn():
    a, b = synth(3, 320, 1, "ramp"), synth(2, 400, 2, "flat")
    buf = model_wire(a, 3) + model_wire(b, 2)
    first, mid = lossless.decode_screen(buf, 0, 320, 3)
    second, end = lossless.decode_screen(buf, mid, 400, 2)
    assert (first, second, end) == (a, b, len(buf))


def test_raw_blocks_of_a_format_with_no_coder():
    native = bytes(range(256)) * (400 * 240 * 4 // 256)
    wire = b"".join(b"\x00" + native[o : o + 16 * 960] for o in range(0, len(native), 16 * 960))
    assert lossless.decode_screen(wire, 0, 400, 4) == (native, len(wire))
    with pytest.raises(lossless.LosslessError):  # a coded block for a format the console has no coder for
        lossless.decode_screen(b"\x01\x00\x00", 0, 16, 4)


def test_worst_case_size():
    assert lossless.max_wire_bytes(400, 3) == 288000 + 25 and lossless.max_wire_bytes(320, 2) == 153600 + 20


def _one_coded_strip(body: bytes, bpp: int = 2, lines: int = 16, declared: int | None = None) -> bytes:
    return b"\x01" + struct.pack("<H", len(body) if declared is None else declared) + body


def test_malformed_streams_raise():
    """Each case must raise for its own reason (the message), so one case cannot stand in for another."""
    run61, full = bytes([0xC0 | 61]), 61 * bytes([0xC0 | 61]) + bytes([0xC0 | 57])  # 3840 pixels in 62 run opcodes
    assert len(full) == 62
    cases = {
        "empty": (b"", "data ends before the last strip"),
        "unknown tag": (b"\x02", "unknown strip tag"),
        "raw cut short": (b"\x00" + bytes(100), "raw strip is cut short"),
        "length cut short": (b"\x01\x05", "length is cut short"),
        "body cut short": (b"\x01\x40\x00" + bytes(10), "coded strip is cut short"),
        "length over what the console would code": (
            _one_coded_strip(bytes(16 * 240 * 2 - 2), declared=16 * 240 * 2 - 2),
            "longer than the console would have coded",
        ),
        "pixels run out": (_one_coded_strip(run61), "ends before its pixels are all made"),
        "run past the strip": (_one_coded_strip(run61 * 64 + run61), "run goes past the end"),
        "raw pixel cut short": (_one_coded_strip(bytes([0xFE, 1])), "raw pixel is cut short"),
        "luma cut short": (_one_coded_strip(bytes([0x80])), "luma opcode is cut short"),
        "bytes left over": (_one_coded_strip(full + b"\x00"), "bytes left over after its pixels"),
        "opcode 0xFF": (_one_coded_strip(bytes([0xFF]) * 60), "opcode 0xFF is not used"),
        "opcode 0xFF after a pixel": (_one_coded_strip(bytes([0xFE, 1, 2]) + bytes([0xFF])), "opcode 0xFF is not used"),
    }
    for name, (wire, why) in cases.items():
        for bpp in (2, 3):
            body = wire
            if name == "opcode 0xFF after a pixel" and bpp == 3:
                body = _one_coded_strip(bytes([0xFE, 1, 2, 3]) + bytes([0xFF]))
            if name.startswith("length over"):
                body = _one_coded_strip(bytes(16 * 240 * bpp - 2))
            with pytest.raises(lossless.LosslessError, match=re.escape(why)):
                lossless.decode_screen(body, 0, 16, bpp)
    with pytest.raises(lossless.LosslessError):
        lossless.decode_screen(b"\x00", 0, 16, 5)  # not a pixel size
    # 565 differences never leave the channels' range: red 0 minus 2 is not a pixel
    with pytest.raises(lossless.LosslessError, match="range of a 5-6-5 channel"):
        lossless.decode_screen(_one_coded_strip(bytes([0x40]) + run61 * 61 + bytes([0xC0 | 57])), 0, 16, 2)


def test_coded_or_raw_boundary_of_the_length():
    """A coded strip may be raw - 3 bytes long and no more (the console codes when length + 3 <= raw). The length check comes
    first: raw - 3 passes it (the zero bytes then leave bytes over), raw - 2 is refused for its length."""
    raw = 16 * 240 * 2
    with pytest.raises(lossless.LosslessError, match="bytes left over"):
        lossless.decode_screen(_one_coded_strip(bytes(raw - 3)), 0, 16, 2)
    with pytest.raises(lossless.LosslessError, match="longer than the console would have coded"):
        lossless.decode_screen(_one_coded_strip(bytes(raw - 2)), 0, 16, 2)


def test_a_valid_hand_made_strip():
    """Index, small difference, luma, raw pixel, run: 24-bit, 16 lines of 240 pixels (all the rest runs of the last pixel)."""
    ops = bytes([0x40 | (3 << 4) | (2 << 2) | 1])  # r+1 g+0 b-1 from black: (1, 0, 255) as 24-bit wraps
    ops += bytes([0x80 | (32 + 5), (8 + 1) << 4 | (8 - 1)])  # luma: dg 5, dr 6, db 4
    ops += bytes([0xFE, 10, 20, 30])
    total = 16 * 240
    made = 3
    run_bytes = bytearray()
    while made < total:
        run = min(62, total - made)
        run_bytes.append(0xC0 | (run - 1))
        made += run
    wire = _one_coded_strip(ops + bytes(run_bytes))
    pixels, end = lossless.decode_screen(wire, 0, 16, 3)
    px = [tuple(pixels[i * 3 : i * 3 + 3]) for i in range(4)]
    assert px[0] == (255, 0, 1)  # b, g, r
    assert px[1] == (3, 5, 7)
    assert px[2] == (30, 20, 10) and px[3] == (30, 20, 10) and end == len(wire)


# ---- the client against the real core ------------------------------------------------------------------------------
def shoot(port: int, screens: int = 3, **kw) -> link.ShotResult:
    with link.LinkClient("127.0.0.1", port, KEY) as client:
        return client.shot(screens, **kw)


def target_for(monkeypatch, port: int) -> None:
    monkeypatch.setattr(link, "default_link_target", lambda: link.LinkTarget("127.0.0.1", KEY, port))


@pytest.mark.parametrize("fmt", ["0", "1", "2", "3", "4"])
def test_lossless_shot_equals_the_raw_shot_in_every_pixel_format(fake, fmt):
    port = fake("--fmt", fmt, "--lossless").port
    raw = shoot(port)
    lz = shoot(port, fmt=2)
    assert set(lz.pixels) == {"top", "bottom"} and lz.authenticated
    for name in ("top", "bottom"):
        assert lz.pixels[name] == raw.pixels[name]
        assert lz.headers[name].fmt == frames.FORMAT_LOSSLESS_BASE + int(fmt)
        assert lz.headers[name].length == raw.headers[name].length
    assert lz.total_bytes <= raw.total_bytes + 45
    if fmt in ("1", "2"):
        assert lz.total_bytes < raw.total_bytes  # the fake's picture codes smaller


@pytest.mark.parametrize("refuse", ["0", "1", "3"])  # whole, pair, strip
@pytest.mark.parametrize("fmt", ["1", "2"])
def test_both_eyes_byte_equal_and_not_swapped_on_every_rung(fake, refuse, fmt):
    port = fake("--fmt", fmt, "--lossless", "--top-3d", "--arena-refuse", refuse).port
    raw = shoot(port, 7)
    lz = shoot(port, 7, fmt=2)
    assert set(lz.pixels) == {"top", "top_right", "bottom"}
    assert lz.pixels["top"].rgb != lz.pixels["top_right"].rgb
    for name in lz.pixels:
        assert lz.pixels[name] == raw.pixels[name]
    assert [h.screen for h in lz.headers.values()] == [h.screen for h in raw.headers.values()]


@pytest.mark.parametrize("option", [(), ("--menu",), ("--stride", "512"), ("--top-wide",), ("--free", "1500000")])
def test_other_shapes_equal_the_raw_shot(fake, option):
    port = fake("--fmt", "2", "--lossless", *option).port
    raw = shoot(port)
    lz = shoot(port, fmt=2)
    assert {k: v for k, v in lz.pixels.items()} == {k: v for k, v in raw.pixels.items()}
    if "--stride" in option:
        assert lz.headers["top"].stride == 480  # the pad is dropped from the wire


def test_unhashed_lossless_shot_is_unauthenticated_but_decodes(fake):
    port = fake("--fmt", "2", "--lossless").port
    assert shoot(port, fmt=2, hashed=False).authenticated is False


def test_no_bit_is_unsupported_before_anything_is_sent(fake):
    port = fake("--fmt", "2").port
    with link.LinkClient("127.0.0.1", port, KEY) as client:
        with pytest.raises(link.LinkUnsupported):
            client.shot(3, fmt=2)
        assert client.shot(3).pixels["top"].width == 400  # the connection was not touched


def test_a_console_that_says_unsupported_anyway_is_a_console_error(fake, monkeypatch):
    port = fake("--fmt", "2").port  # no bit on the fake, but the client is told there is one
    with link.LinkClient("127.0.0.1", port, KEY) as client:
        client.hello = type(client.hello)(**{**client.hello.__dict__, "caps": client.hello.caps | link.CAP_LOSSLESS_SHOT})
        with pytest.raises(link.ConsoleError) as err:
            client.shot(3, fmt=2)
        assert err.value.name == "UNSUPPORTED"
        got = client.shot_exact(3)  # the exact shot falls back to raw and says so
        assert got.pixels["top"].width == 400 and any("raw shot instead" in n for n in got.notes)


def test_shot_exact_takes_lossless_with_the_bit_and_raw_without(fake):
    with_bit = shoot_exact(fake("--fmt", "2", "--lossless").port)
    without = shoot_exact(fake("--fmt", "2").port)
    assert with_bit.headers["top"].fmt == frames.FORMAT_LOSSLESS_BASE + 2 and without.headers["top"].fmt == 2
    assert with_bit.pixels == without.pixels


def shoot_exact(port: int, screens: int = 3) -> link.ShotResult:
    with link.LinkClient("127.0.0.1", port, KEY) as client:
        return client.shot_exact(screens)


def test_the_capability_bit_is_named():
    from threeds_mcp.link import detect

    assert detect.CAP_NAMES[13] == "lossless_shot" and detect.CAP_LOSSLESS == 13 and link.CAP_LOSSLESS_SHOT == 1 << 13


def test_format_3_is_a_value_error(fake):
    with pytest.raises(ValueError):
        shoot(fake("--fmt", "2", "--lossless").port, fmt=3)


# ---- the header rules ----------------------------------------------------------------------------------------------
def parser():
    client = link.LinkClient.__new__(link.LinkClient)
    client._violation = lambda text: RuntimeError(text)  # type: ignore[method-assign]
    return client


def header(fmt: int, stride: int, length: int, lines: int = 400, screen: int = 0) -> bytes:
    return frames.encode_image_header(frames.ImageHeader(screen, fmt, 240, lines, stride, 0, length, 0))


def test_header_rules_of_format_2():
    good = header(34, 480, 480 * 400)
    assert parser()._parse_headers(good, 1, coded=True)[0].length == 192000
    for bad in (
        header(34, 512, 512 * 400),  # a padded stride: the pad is dropped from a lossless shot
        header(34, 480, 480 * 400 + 1),
        header(37, 480, 480 * 400),  # not a lossless pixel format
        header(2, 480, 480 * 400),  # a raw header in a lossless answer
        header(16, 0, 100),
    ):
        with pytest.raises(RuntimeError):
            parser()._parse_headers(bad, 1, coded=True)
    with pytest.raises(RuntimeError):  # format 34 in a raw answer
        parser()._parse_headers(good, 1, coded=False)


def test_a_coded_screen_that_leaves_bytes_over_breaks_the_rules(fake, monkeypatch):
    port = fake("--fmt", "2", "--lossless").port
    real = lossless.decode_screen

    def short(data, offset, lines, bpp, **kw):
        pixels, end = real(data, offset, lines, bpp, **kw)
        return pixels, end - 1

    monkeypatch.setattr(lossless, "decode_screen", short)
    with pytest.raises(link.LinkProtocolError):
        shoot(port, fmt=2)


# ---- the tool -------------------------------------------------------------------------------------------------------
async def test_tool_lossless_equals_raw_and_stock_route_is_refused(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--lossless").port)
    lossless_text = await rig.text("n3ds_screenshot", which="both", route="link", format="lossless")
    raw_text = await rig.text("n3ds_screenshot", which="both", route="link", format="raw")
    assert lossless_text.startswith("OK") and raw_text.startswith("OK")
    stock = await rig.text("n3ds_screenshot", which="top", route="stock", format="lossless")
    assert stock.startswith("REFUSED") and "link route" in stock


async def test_tool_without_the_bit_is_refused_with_a_reason(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2").port)
    text = await rig.text("n3ds_screenshot", which="top", route="link", format="lossless")
    assert text.startswith("REFUSED") and "capability bit 13" in text
    raw = await rig.text("n3ds_screenshot", which="top", route="link", format="raw")
    assert raw.startswith("OK")  # raw still works on that console


async def test_tool_right_eye_as_on_raw(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--lossless", "--top-3d").port)
    both = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="link", format="lossless")
    assert both.startswith("OK") and '"right_eye_sent": true' in both
    left = await rig.text("n3ds_screenshot", which="top", route="link", format="lossless")
    assert left.startswith("OK") and '"right_eye_sent": false' in left and "left eye only" in left


async def test_tool_raw_asks_the_console_for_a_raw_shot_even_with_the_bit(fake, monkeypatch, isolated_env):
    """format="raw" is format byte 0 on the wire when the console has bit 13 (PLAN 5.2: raw stays available)."""
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--lossless").port)
    asked: list[int] = []
    real = link.LinkClient.shot

    def spy(self, screens=3, *, fmt=0, **kw):
        asked.append(fmt)
        return real(self, screens, fmt=fmt, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", spy)
    text = await rig.text("n3ds_screenshot", which="both", route="link", format="raw")
    assert text.startswith("OK") and asked == [0]
    assert "lossless" not in text.lower()
    text = await rig.text("n3ds_screenshot", which="both", route="link", format="lossless")
    assert text.startswith("OK") and asked == [0, 2]


def test_generator_verifies_the_committed_sums_and_fails_on_drift(tmp_path):
    """S2-1 fix 2 NN1: the default run only checks the committed .sha/.txt; a tampered copy fails it, --write-sums repairs it."""
    gen = ROOT / "tools" / "gen_lossless_vectors.py"
    host = ROOT / "rosalina-mcp" / "host"
    for name in ("lossless_scenes.sha", "lossless_vectors.txt"):
        (tmp_path / name).write_bytes((host / name).read_bytes())
    env = {"GEN_LOSSLESS_SUMS_DIR": str(tmp_path)}
    run = lambda *a: subprocess.run([sys.executable, "-I", str(gen), *a], cwd=ROOT, capture_output=True, text=True, env=env)  # noqa: E731
    assert run().returncode == 0
    sha = tmp_path / "lossless_scenes.sha"
    sha.write_text(sha.read_text().replace("0", "1", 1) if "0" in sha.read_text().splitlines()[-1] else sha.read_text() + "x\n")
    bad = run()
    assert bad.returncode == 1 and "DRIFT" in bad.stderr and "lossless_scenes.sha" in bad.stderr
    assert run("--bogus").returncode == 2
    assert run("--write-sums").returncode == 0 and run().returncode == 0
    assert (tmp_path / "lossless_scenes.sha").read_bytes() == (host / "lossless_scenes.sha").read_bytes()
