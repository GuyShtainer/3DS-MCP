"""Lane H1: the frame section decoder (PLAN 4.6): 5 formats x 2 layouts, Rosalina's colour expansion."""

from __future__ import annotations

import random
import struct

import pytest

from threeds_mcp.appprobe import frame as fr
from threeds_mcp.appprobe.abi import ProbeDecodeError

FORMATS = [fr.FMT_RGBA8, fr.FMT_BGR8, fr.FMT_RGB565, fr.FMT_RGB5A1, fr.FMT_RGBA4]
LAYOUTS = [fr.LAYOUT_GSP, fr.LAYOUT_ROW_MAJOR]


SESS, REQ_SEQ = 0xA1B2C3D4, 5


def header(fmt, w, h, layout, *, seq=2, screen=0, eye=0, app_frame=77, pad=0):
    return fr.FrameHeader(seq, SESS, REQ_SEQ, screen, eye, fmt, w, h, layout, pad, w * h * fr.BYTES_PER_PIXEL[fmt], app_frame)


def dec(payload, *, screen=0, eye=0, **kw):
    """decode_frame against the request (SESS, REQ_SEQ, screen, eye) the helper header() answers."""
    return fr.decode_frame(payload, session=SESS, seq=REQ_SEQ, screen=screen, eye=eye, **kw)


# --- an independent scalar reference, written straight from Rosalina's draw.c as the consult quotes it


def ref_rgb(fmt: int, raw: bytes) -> tuple[int, int, int]:
    if fmt == fr.FMT_RGBA8:  # memory A,B,G,R == little-endian u32 0xRRGGBBAA
        px = int.from_bytes(raw, "little")
        return (px >> 24) & 0xFF, (px >> 16) & 0xFF, (px >> 8) & 0xFF
    if fmt == fr.FMT_BGR8:
        return raw[2], raw[1], raw[0]
    px = int.from_bytes(raw, "little")
    if fmt == fr.FMT_RGB565:
        b, g, r = px & 0x1F, (px >> 5) & 0x3F, px >> 11
        return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)
    if fmt == fr.FMT_RGB5A1:
        b, g, r = (px >> 1) & 0x1F, (px >> 6) & 0x1F, (px >> 11) & 0x1F
        return (r << 3) | (r >> 2), (g << 3) | (g >> 2), (b << 3) | (b >> 2)
    b, g, r = (px >> 4) & 0xF, (px >> 8) & 0xF, (px >> 12) & 0xF
    return (r << 4) | r, (g << 4) | g, (b << 4) | b


def build(fmt, w, h, layout, rnd):
    """Random raw pixels per screen position, stored in ``layout``; returns (pixels, expected RGB bytes)."""
    bpp = fr.BYTES_PER_PIXEL[fmt]
    grid = [[rnd.randbytes(bpp) for _ in range(w)] for _ in range(h)]  # grid[y][x], y = 0 at the TOP
    store = bytearray(w * h * bpp)
    for y in range(h):
        for x in range(w):
            idx = x * h + (h - 1 - y) if layout == fr.LAYOUT_GSP else y * w + x
            store[idx * bpp : (idx + 1) * bpp] = grid[y][x]
    expected = bytes(c for y in range(h) for x in range(w) for c in ref_rgb(fmt, grid[y][x]))
    return bytes(store), expected


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("w,h,screen", [(400, 240, 0), (320, 240, 1)])
def test_every_format_and_layout_matches_the_reference(fmt, layout, w, h, screen):
    rnd = random.Random(fmt * 10 + layout + w)
    pixels, expected = build(fmt, w, h, layout, rnd)
    payload = fr.encode_frame(header(fmt, w, h, layout, screen=screen), pixels)
    f = dec(payload, screen=screen)
    assert (f.header.width, f.header.height, f.header.format, f.header.layout) == (w, h, fmt, layout)
    assert f.pixels == pixels
    assert f.to_rgb() == expected


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_pixel_decode_alone_stays_permissive_for_small_reference_sizes(fmt, layout):
    # pixels_to_rgb takes any consistent header (the screen-shape rule lives in parse_frame_header)
    rnd = random.Random(fmt * 10 + layout + 7)
    pixels, expected = build(fmt, 7, 5, layout, rnd)
    assert fr.pixels_to_rgb(header(fmt, 7, 5, layout), pixels) == expected


@pytest.mark.parametrize("fmt", [fr.FMT_RGB565, fr.FMT_BGR8])
def test_wide_top_screen_800_by_240(fmt):
    rnd = random.Random(800)
    pixels, expected = build(fmt, 800, 240, fr.LAYOUT_GSP, rnd)
    f = dec(fr.encode_frame(header(fmt, 800, 240, fr.LAYOUT_GSP, screen=0), pixels))
    assert f.header.width == 800 and len(f.to_rgb()) == 800 * 240 * 3
    assert f.to_rgb() == expected


def test_gsp_pixel_zero_of_a_column_is_the_bottom_row():
    # 2 columns x 3 rows; storage order is column 0 bottom-to-top, then column 1
    px = bytes([10, 11, 12, 20, 21, 22, 30, 31, 32, 40, 41, 42, 50, 51, 52, 60, 61, 62])  # BGR8
    h = header(fr.FMT_BGR8, 2, 3, fr.LAYOUT_GSP)
    rgb = fr.pixels_to_rgb(h, px)
    # BGR8 stores B,G,R; expect R,G,B. Top row is the LAST pixel of each column.
    assert rgb == bytes([32, 31, 30, 62, 61, 60,    # y=0: col0[2], col1[2]
                         22, 21, 20, 52, 51, 50,    # y=1
                         12, 11, 10, 42, 41, 40])   # y=2 (bottom)  # fmt: skip


def test_row_major_is_left_to_right_top_to_bottom():
    px = bytes(range(12))
    h = header(fr.FMT_BGR8, 2, 2, fr.LAYOUT_ROW_MAJOR)
    assert fr.pixels_to_rgb(h, px) == bytes([2, 1, 0, 5, 4, 3, 8, 7, 6, 11, 10, 9])


# --- the exact expansion, hand-computed


@pytest.mark.parametrize("px,rgb", [
    (0xFFFF, (255, 255, 255)),
    (0x0000, (0, 0, 0)),
    (0xF800, (255, 0, 0)),
    (0x07E0, (0, 255, 0)),
    (0x001F, (0, 0, 255)),
    (0x0821, (8, 4, 8)),  # r=1 g=1 b=1: 1<<3, 1<<2 (bit replication of 1 adds nothing), 1<<3
    (0x8410, (132, 130, 132)),  # r=16 g=32 b=16: 128|4, 128|2, 128|4
    (0x4208, (66, 65, 66)),  # r=8 g=16 b=8: 64|2, 64|1, 64|2
])
def test_rgb565_bit_replication(px, rgb):
    h = header(fr.FMT_RGB565, 1, 1, fr.LAYOUT_ROW_MAJOR)
    assert fr.pixels_to_rgb(h, struct.pack("<H", px)) == bytes(rgb)


def test_rgb565_exhaustive_against_the_formula():
    h = header(fr.FMT_RGB565, 256, 256, fr.LAYOUT_ROW_MAJOR)
    px = b"".join(struct.pack("<H", v) for v in range(65536))
    out = fr.pixels_to_rgb(h, px)
    for v in range(65536):
        r, g, b = v >> 11, (v >> 5) & 63, v & 31
        assert out[3 * v : 3 * v + 3] == bytes(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)))


def test_rgb5a1_uses_the_five_bit_rule_for_green():
    h = header(fr.FMT_RGB5A1, 1, 1, fr.LAYOUT_ROW_MAJOR)
    # r=0, g=31, b=0, alpha=1: green must be (31<<3)|(31>>2) = 255 (not the 6-bit rule's 252 | ...)
    assert fr.pixels_to_rgb(h, struct.pack("<H", (31 << 6) | 1)) == bytes((0, 255, 0))
    # g=1: 8 under the 5-bit rule (the 6-bit rule would give 4)
    assert fr.pixels_to_rgb(h, struct.pack("<H", 1 << 6)) == bytes((0, 8, 0))
    # r=16 g=16 b=16 alpha=0
    assert fr.pixels_to_rgb(h, struct.pack("<H", (16 << 11) | (16 << 6) | (16 << 1))) == bytes((132, 132, 132))
    # alpha bit ignored, blue in bits 1-5
    assert fr.pixels_to_rgb(h, struct.pack("<H", 0x003F)) == bytes((0, 0, 255))
    assert fr.pixels_to_rgb(h, struct.pack("<H", 0xF800)) == bytes((255, 0, 0))


def test_rgba4_replicates_nibbles_and_drops_alpha():
    h = header(fr.FMT_RGBA4, 1, 1, fr.LAYOUT_ROW_MAJOR)
    assert fr.pixels_to_rgb(h, struct.pack("<H", 0x1234)) == bytes((0x11, 0x22, 0x33))
    assert fr.pixels_to_rgb(h, struct.pack("<H", 0xF00F)) == bytes((255, 0, 0))
    assert fr.pixels_to_rgb(h, struct.pack("<H", 0x000F)) == bytes((0, 0, 0))


def test_rgba8_memory_order_is_a_b_g_r_and_bgr8_is_b_g_r():
    h = header(fr.FMT_RGBA8, 1, 1, fr.LAYOUT_ROW_MAJOR)
    assert fr.pixels_to_rgb(h, bytes((0xAA, 0xBB, 0xCC, 0xDD))) == bytes((0xDD, 0xCC, 0xBB))
    h = header(fr.FMT_BGR8, 1, 1, fr.LAYOUT_ROW_MAJOR)
    assert fr.pixels_to_rgb(h, bytes((1, 2, 3))) == bytes((3, 2, 1))


# --- header validation


def test_header_roundtrip_and_fields():
    h = header(fr.FMT_RGB565, 320, 240, fr.LAYOUT_GSP, screen=1, eye=0, app_frame=123456)
    raw = fr.encode_frame_header(h)
    assert len(raw) == 32
    assert fr.parse_frame_header(raw) == h
    assert raw[0x0C] == 1 and struct.unpack_from("<H", raw, 0x0E)[0] == 2
    assert struct.unpack_from("<HH", raw, 0x10) == (320, 240)
    assert struct.unpack_from("<I", raw, 0x18)[0] == 153600
    assert struct.unpack_from("<I", raw, 0x1C)[0] == 123456


def test_header_offsets_follow_the_abi_table():
    raw = struct.pack("<IIIBBHHHHHII", 4, 0x11, 0x22, 1, 1, 4, 320, 240, 1, 0, 320 * 240 * 2, 9)
    h = fr.parse_frame_header(raw)
    assert (h.copy_seq, h.session, h.req_seq, h.screen, h.eye) == (4, 0x11, 0x22, 1, 1)
    assert (h.format, h.width, h.height, h.layout, h.pixel_bytes, h.app_frame) == (4, 320, 240, 1, 153600, 9)


@pytest.mark.parametrize("mutate", [
    lambda h: fr.FrameHeader(**{**h.__dict__, "format": 5}),
    lambda h: fr.FrameHeader(**{**h.__dict__, "layout": 2}),
    lambda h: fr.FrameHeader(**{**h.__dict__, "width": 0}),
    lambda h: fr.FrameHeader(**{**h.__dict__, "height": 5000}),
    lambda h: fr.FrameHeader(**{**h.__dict__, "pixel_bytes": h.pixel_bytes + 2}),
])
def test_bad_headers_are_bad_answer(mutate):
    h = mutate(header(fr.FMT_RGB565, 4, 4, fr.LAYOUT_GSP))
    with pytest.raises(ProbeDecodeError) as e:
        fr.parse_frame_header(fr.encode_frame_header(h))
    assert e.value.reason == "PROBE_BAD_ANSWER"


def _raw_header(fmt, w, h, layout, **kw):
    return fr.encode_frame_header(header(fmt, w, h, layout, **kw))


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("w,h,screen", [(400, 240, 0), (800, 240, 0), (320, 240, 1)])
def test_every_real_screen_shape_is_accepted(layout, w, h, screen):
    assert fr.parse_frame_header(_raw_header(fr.FMT_RGB565, w, h, layout, screen=screen)).width == w


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("w,h", [(240, 400), (240, 800), (240, 320)])
@pytest.mark.parametrize("screen", [0, 1])
def test_an_unswapped_getter_is_named_and_refused(layout, w, h, screen):
    # gfxGetFramebuffer reports 240 x 400; a getter that does not swap writes w=240, h=400 (M4)
    with pytest.raises(ProbeDecodeError) as e:
        fr.parse_frame_header(_raw_header(fr.FMT_BGR8, w, h, layout, screen=screen))
    assert e.value.reason == "PROBE_BAD_ANSWER" and e.value.result_class == "FAILED"
    assert "did not swap" in e.value.text


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("w,h,screen", [
    (401, 240, 0), (400, 239, 0), (320, 240, 0), (400, 240, 1), (800, 240, 1), (7, 5, 0), (240, 240, 0), (4096, 240, 0),
])
def test_shapes_no_screen_can_show_are_refused(layout, w, h, screen):
    with pytest.raises(ProbeDecodeError) as e:
        fr.parse_frame_header(_raw_header(fr.FMT_RGB565, w, h, layout, screen=screen))
    assert e.value.reason == "PROBE_BAD_ANSWER"


@pytest.mark.parametrize("kw", [dict(screen=2), dict(eye=2), dict(screen=255), dict(pad=0xBEEF), dict(pad=1)])
def test_screen_eye_and_pad_are_validated(kw):
    with pytest.raises(ProbeDecodeError) as e:
        fr.parse_frame_header(_raw_header(fr.FMT_BGR8, 400, 240, fr.LAYOUT_GSP, **kw))
    assert e.value.reason == "PROBE_BAD_ANSWER"


# --- a frame answer must be the answer to THIS request (B1)


def _payload(**kw):
    return fr.encode_frame(header(fr.FMT_RGB565, 320, 240, fr.LAYOUT_GSP, **kw), bytes(153600))


def test_decode_frame_needs_the_request():
    with pytest.raises(TypeError):
        fr.decode_frame(_payload(screen=1))  # type: ignore[call-arg]


@pytest.mark.parametrize("what,args", [
    ("another session", dict(session=0x1111, seq=REQ_SEQ, screen=1, eye=0)),
    ("another seq", dict(session=SESS, seq=99, screen=1, eye=0)),
    ("the other screen", dict(session=SESS, seq=REQ_SEQ, screen=0, eye=0)),
    ("the other eye", dict(session=SESS, seq=REQ_SEQ, screen=1, eye=1)),
])
def test_a_frame_for_another_request_is_bad_answer(what, args):
    with pytest.raises(ProbeDecodeError) as e:
        fr.decode_frame(_payload(screen=1), **args)
    assert e.value.reason == "PROBE_BAD_ANSWER" and e.value.result_class == "FAILED", what
    f = fr.decode_frame(_payload(screen=1), session=SESS, seq=REQ_SEQ, screen=1, eye=0)  # the matching request passes
    assert f.header.screen == 1


def test_the_stale_frame_probe_from_the_review():
    # header session=0x1111 seq=99 screen=1 eye=1 used to decode with no request in sight
    h = fr.FrameHeader(2, 0x1111, 99, 1, 1, fr.FMT_RGB565, 320, 240, fr.LAYOUT_GSP, 0, 153600, 1)
    payload = fr.encode_frame(h, bytes(153600))
    assert fr.decode_frame(payload, session=0x1111, seq=99, screen=1, eye=1).header == h
    with pytest.raises(ProbeDecodeError):
        fr.decode_frame(payload, session=SESS, seq=REQ_SEQ, screen=0, eye=0)


# --- torn, short and long payloads


def test_odd_seq_is_bad_answer_in_a_file_and_torn_from_memory():
    h = header(fr.FMT_BGR8, 400, 240, fr.LAYOUT_GSP, seq=3)
    payload = fr.encode_frame(h, bytes(h.pixel_bytes))
    with pytest.raises(ProbeDecodeError) as e:
        dec(payload)  # a frame answer is a file: a retry would re-read it (m1)
    assert e.value.reason == "PROBE_BAD_ANSWER"
    with pytest.raises(ProbeDecodeError) as e:
        dec(payload, files=False)
    assert e.value.reason == "PROBE_TORN" and e.value.result_class == "FAILED"


def test_short_and_long_payloads_are_bad_answer():
    h = header(fr.FMT_BGR8, 400, 240, fr.LAYOUT_GSP)
    ok = fr.encode_frame(h, bytes(h.pixel_bytes))
    assert dec(ok).pixels == bytes(h.pixel_bytes)
    for bad in (ok[:-1], ok + b"t", ok + bytes(h.pixel_bytes), ok[:31], b""):
        with pytest.raises(ProbeDecodeError) as e:
            dec(bad)
        assert e.value.reason == "PROBE_BAD_ANSWER"
    with pytest.raises(ValueError):
        fr.encode_frame(h, bytes(11))
    with pytest.raises(ValueError):
        fr.pixels_to_rgb(h, bytes(11))


# --- fuzz: whatever a decoder accepts must encode back to the very same bytes


def test_fuzz_header_accept_implies_exact_roundtrip():
    rnd = random.Random(99)
    base = _raw_header(fr.FMT_BGR8, 400, 240, fr.LAYOUT_GSP, eye=1)
    accepted = 0
    for _ in range(6000):
        b = bytearray(base)
        for _ in range(rnd.randrange(1, 4)):
            b[rnd.randrange(32)] = rnd.randrange(256)
        raw = bytes(b) + rnd.randbytes(rnd.choice([0, 0, 5]))
        try:
            hd = fr.parse_frame_header(raw)
        except ProbeDecodeError:
            continue
        accepted += 1
        assert fr.encode_frame_header(hd) == raw[:32]
        assert hd.pad == 0 and hd.screen in (0, 1) and hd.eye in (0, 1)
        assert hd.pixel_bytes == hd.width * hd.height * fr.BYTES_PER_PIXEL[hd.format]
    assert accepted > 100
    for _ in range(500):
        try:
            fr.parse_frame_header(rnd.randbytes(rnd.randrange(0, 80)))
        except ProbeDecodeError:
            pass


def test_fuzz_frame_accept_implies_exact_roundtrip():
    rnd = random.Random(98)
    h0 = header(fr.FMT_BGR8, 400, 240, fr.LAYOUT_GSP, eye=1)
    base = fr.encode_frame(h0, rnd.randbytes(h0.pixel_bytes))
    accepted = rgb_checked = 0
    for _ in range(3000):
        b = bytearray(base)
        for _ in range(rnd.randrange(1, 5)):
            b[rnd.randrange(32 if rnd.random() < 0.7 else len(b))] = rnd.randrange(256)
        raw = bytes(b[: rnd.choice([len(b)] * 4 + [rnd.randrange(len(b) + 1), len(b) - 1])])
        if rnd.random() < 0.05:
            raw += b"x"
        try:
            f = fr.decode_frame(raw, session=SESS, seq=REQ_SEQ, screen=0, eye=1)
        except ProbeDecodeError:
            continue
        accepted += 1
        assert fr.encode_frame(f.header, f.pixels) == raw  # no byte of an accepted frame is ignored
        assert f.header.copy_seq % 2 == 0 and (f.header.session, f.header.req_seq) == (SESS, REQ_SEQ)
        if accepted % 40 == 0:
            rgb_checked += 1
            assert len(f.to_rgb()) == f.header.width * f.header.height * 3
    assert accepted > 100 and rgb_checked > 1


# --- TOO_BIG: a plain 32-byte frame header with an even seq (ABI.md); its pixel bytes are the size needed


def too_big(fmt=fr.FMT_RGBA8, w=400, h=240, **kw):
    return fr.encode_frame_header(header(fmt, w, h, fr.LAYOUT_GSP, **kw))


def toobig(payload, *, screen=0, eye=0):
    return fr.parse_too_big_payload(payload, session=SESS, seq=REQ_SEQ, screen=screen, eye=eye)


def test_a_too_big_payload_gives_the_size_needed():
    assert toobig(too_big()) == 400 * 240 * 4
    assert toobig(too_big(fr.FMT_BGR8, 320, 240, screen=1), screen=1) == 320 * 240 * 3
    assert toobig(too_big(fr.FMT_RGB565, 800, 240, eye=1), eye=1) == 800 * 240 * 2


@pytest.mark.parametrize("payload, why", [
    (too_big()[:31], "short"),
    (too_big() + b"\0", "a byte after the header"),
    (too_big() + bytes(384000), "pixels after the header (this is an OK frame, not TOO_BIG)"),
    (too_big(seq=3), "odd seq"),
    (too_big(pad=1), "nonzero pad"),
    (too_big(w=401), "a shape no screen has"),
    (b"", "empty"),
])  # fmt: skip
def test_a_malformed_too_big_payload_is_a_bad_answer(payload, why):
    with pytest.raises(ProbeDecodeError) as e:
        toobig(payload)
    assert e.value.reason == "PROBE_BAD_ANSWER", why


def test_a_too_big_payload_must_answer_this_request():
    for kw in ({"session": SESS ^ 1}, {"seq": REQ_SEQ + 1}, {"screen": 1, "eye": 0}):
        args = {"session": SESS, "seq": REQ_SEQ, "screen": 0, "eye": 0, **kw}
        with pytest.raises(ProbeDecodeError):
            fr.parse_too_big_payload(too_big(), **args)
    with pytest.raises(ProbeDecodeError):
        toobig(too_big(eye=1), eye=0)


def test_too_big_fuzz_only_probe_decode_errors_escape():
    rnd = random.Random(7)
    base = too_big()
    for _ in range(500):
        b = bytearray(base)
        for _ in range(rnd.randrange(1, 4)):
            b[rnd.randrange(len(b))] = rnd.randrange(256)
        try:
            needed = toobig(bytes(b)[: rnd.choice([32, 32, 31, 33])])
        except ProbeDecodeError:
            continue
        assert needed > 0


# --- the frozen frame goldens (review m8): the C core makes the first and the third byte for byte (debugprobe/tests/test_golden.c);
# the row-major RGBA8 one is read by the decoders only (the core never writes layout 1)
from pathlib import Path  # noqa: E402

from threeds_mcp.appprobe import request as rq  # noqa: E402

GOLDEN = Path(__file__).resolve().parent.parent / "debugprobe" / "tests" / "golden"
G_SESS, G_NONCE = 0xA1B2C3D4, 0x5EED1234


def golden(name: str) -> bytes:
    return bytes.fromhex("".join((GOLDEN / name).read_text().split()))


def test_the_gsp_rgb565_golden_decodes_to_the_pixels_of_the_cores_pattern():
    payload = golden("frame-gsp-rgb565.hex")
    f = fr.decode_frame(payload, session=G_SESS, seq=2, screen=1, eye=0)
    h = f.header
    assert (h.copy_seq, h.format, h.width, h.height, h.layout, h.pixel_bytes, h.app_frame) == (2, fr.FMT_RGB565, 320, 240, fr.LAYOUT_GSP, 153600, 2)
    pattern = bytes((7 * i + 3) & 0xFF for i in range(153600))  # the C rig's getter: byte i = 7 i + 3
    assert f.pixels == pattern and fr.encode_frame(h, f.pixels) == payload
    rgb = f.to_rgb()
    for x, y in ((0, 0), (319, 239), (17, 99), (200, 3)):  # (x, y) is stored at column x, row-from-the-bottom 239 - y
        at = (x * 240 + (239 - y)) * 2
        r, g, b = fr.expand_565(pattern[at] | pattern[at + 1] << 8)
        assert tuple(rgb[(y * 320 + x) * 3 : (y * 320 + x) * 3 + 3]) == (r, g, b), (x, y)


def test_the_row_major_rgba8_golden_decodes_row_by_row_with_the_a_b_g_r_memory_order():
    payload = golden("frame-row-rgba8.hex")
    f = fr.decode_frame(payload, session=G_SESS, seq=5, screen=1, eye=0)
    h = f.header
    assert (h.copy_seq, h.format, h.width, h.height, h.layout, h.pixel_bytes, h.app_frame) == (4, fr.FMT_RGBA8, 320, 240, fr.LAYOUT_ROW_MAJOR, 307200, 9000)
    pattern = bytes((11 * i + 1) & 0xFF for i in range(320 * 240 * 4))
    assert f.pixels == pattern
    rgb = f.to_rgb()
    assert len(rgb) == 320 * 240 * 3
    for x, y in ((0, 0), (319, 239), (17, 99), (200, 3), (1, 0)):
        at = (y * 320 + x) * 4  # row-major: no transposition; memory A,B,G,R -> R is byte 3, G byte 2, B byte 1
        assert tuple(rgb[(y * 320 + x) * 3 : (y * 320 + x) * 3 + 3]) == (pattern[at + 3], pattern[at + 2], pattern[at + 1]), (x, y)


def test_the_too_big_response_golden_carries_the_size_needed_in_an_even_seq_header():
    data = golden("response-too-big.hex")
    response = rq.decode_response(data, cmd=rq.CMD_FRAME, session=G_SESS, seq=2, nonce=G_NONCE)
    assert response.result == rq.RESULT_TOO_BIG and len(response.payload) == 32 and response.app_ms == 5004
    needed = fr.parse_too_big_payload(response.payload, session=G_SESS, seq=2, screen=0, eye=0)
    assert needed == 400 * 240 * 2
    head = fr.parse_frame_header(response.payload)
    assert (head.copy_seq, head.format, head.width, head.height, head.layout) == (0, fr.FMT_RGB565, 400, 240, fr.LAYOUT_GSP)
    with pytest.raises(ProbeDecodeError):  # for the other screen it is not this request's answer
        fr.parse_too_big_payload(response.payload, session=G_SESS, seq=2, screen=1, eye=0)
