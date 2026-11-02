"""The frame section (Phase 3 PLAN 4.6): header decode and pixel decode to RGB.

Pure Python, standard library only. Width, height, format and layout come from the header, never from
constants. 5- and 6-bit channels are expanded exactly as Rosalina does (``draw.c``), so a probe frame and a
Rosalina screenshot compare byte for byte:

* RGB565 ``r=px>>11  g=(px>>5)&0x3F  b=px&0x1F``    -> ``(r<<3)|(r>>2)``, ``(g<<2)|(g>>4)``, ``(b<<3)|(b>>2)``
* RGB5A1 ``r=(px>>11)&0x1F g=(px>>6)&0x1F b=(px>>1)&0x1F`` -> all three ``(c<<3)|(c>>2)`` (green too)
* RGBA4  ``r=px>>12 g=(px>>8)&0xF b=(px>>4)&0xF`` -> ``(c<<4)|c`` (alpha dropped)
* RGBA8: memory bytes are A,B,G,R; BGR8: memory bytes are B,G,R.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from functools import lru_cache

from .abi import REASON_BAD_ANSWER, REASON_TORN, ProbeDecodeError

FRAME_HEADER_BYTES = 32
_STRUCT = struct.Struct("<IIIBBHHHHHII")

FMT_RGBA8, FMT_BGR8, FMT_RGB565, FMT_RGB5A1, FMT_RGBA4 = range(5)
FORMAT_NAMES = {0: "RGBA8", 1: "BGR8", 2: "RGB565", 3: "RGB5A1", 4: "RGBA4"}
BYTES_PER_PIXEL = {0: 4, 1: 3, 2: 2, 3: 2, 4: 2}
LAYOUT_GSP, LAYOUT_ROW_MAJOR = 0, 1
MAX_DIMENSION = 4096  # sanity bound; real frames are at most 800 x 240
TOP_WIDTHS = (400, 800)  # screen 0 (800 = wide mode), 240 high
BOTTOM_WIDTH = 320  # screen 1, 240 high
SCREEN_HEIGHT = 240


@dataclass(frozen=True)
class FrameHeader:
    copy_seq: int  # odd while the render thread copies, even when stable
    session: int
    req_seq: int  # seq of the request this frame answers
    screen: int
    eye: int
    format: int
    width: int
    height: int
    layout: int
    pad: int
    pixel_bytes: int
    app_frame: int


def _bad(text: str) -> ProbeDecodeError:
    return ProbeDecodeError(REASON_BAD_ANSWER, text)


def parse_frame_header(data: bytes) -> FrameHeader:
    """Decode and validate the 32-byte header (4.6): known format and layout, ``bytes == w*h*bpp``, and a shape
    the hardware can show: screen and eye 0/1, ``pad`` 0, 400 or 800 x 240 on the top screen, 320 x 240 on the
    bottom one, in either layout. The size still comes from the header, never from constants; this only checks
    it against what a screen can be, so an unswapped getter (240 x 400) is caught instead of drawn transposed."""
    data = bytes(data)
    if len(data) < FRAME_HEADER_BYTES:
        raise _bad("frame header too short")
    seq, session, req_seq, screen, eye, fmt, w, h, layout, pad, nbytes, app_frame = _STRUCT.unpack_from(data)
    if fmt not in BYTES_PER_PIXEL:
        raise _bad(f"unknown pixel format {fmt}")
    if layout not in (LAYOUT_GSP, LAYOUT_ROW_MAJOR):
        raise _bad(f"unknown pixel layout {layout}")
    if not (0 < w <= MAX_DIMENSION and 0 < h <= MAX_DIMENSION):
        raise _bad(f"frame size {w}x{h} out of range")
    if nbytes != w * h * BYTES_PER_PIXEL[fmt]:
        raise _bad(f"pixel bytes {nbytes} disagree with {w}x{h} {FORMAT_NAMES[fmt]}")
    if screen not in (0, 1) or eye not in (0, 1):
        raise _bad(f"screen {screen} / eye {eye} are not 0 or 1")
    if pad != 0:
        raise _bad(f"frame header pad is {pad:#x}, expected 0")
    if h in TOP_WIDTHS + (BOTTOM_WIDTH,) and w == SCREEN_HEIGHT:
        raise _bad(f"frame is {w}x{h}: the getter did not swap w/h (a screen is {h}x{w} as shown)")
    expected = TOP_WIDTHS if screen == 0 else (BOTTOM_WIDTH,)
    if h != SCREEN_HEIGHT or w not in expected:
        raise _bad(f"frame {w}x{h} is not a shape of screen {screen} ({' or '.join(map(str, expected))} x {SCREEN_HEIGHT})")
    return FrameHeader(seq, session, req_seq, screen, eye, fmt, w, h, layout, pad, nbytes, app_frame)


def encode_frame_header(h: FrameHeader) -> bytes:
    return _STRUCT.pack(
        h.copy_seq, h.session, h.req_seq, h.screen, h.eye, h.format, h.width, h.height,
        h.layout, h.pad, h.pixel_bytes, h.app_frame,
    )  # fmt: skip


@dataclass(frozen=True)
class Frame:
    header: FrameHeader
    pixels: bytes  # raw, exactly header.pixel_bytes, in the header's format and layout

    def to_rgb(self) -> bytes:
        return pixels_to_rgb(self.header, self.pixels)


def decode_frame(payload: bytes, *, session: int, seq: int, screen: int, eye: int, files: bool = True) -> Frame:
    """A ``frame`` answer's payload: header then exactly ``pixel_bytes`` of pixels.

    The header must answer *this* request: ``session``, ``seq``, ``screen`` and ``eye`` are the request's own
    and all four are checked (a frame left over from an earlier request, or of the other screen or eye, is
    BAD_ANSWER). An odd ``copy_seq`` means a copy in progress: ``PROBE_TORN`` from memory, but ``files=True``
    (the default: a frame answer is a file, a retry would re-read it) makes it BAD_ANSWER.
    """
    payload = bytes(payload)
    h = parse_frame_header(payload)
    if (h.session, h.req_seq) != (session, seq):
        raise _bad(f"frame answers session {h.session:#x} seq {h.req_seq}, not session {session:#x} seq {seq}")
    if (h.screen, h.eye) != (screen, eye):
        raise _bad(f"frame is screen {h.screen} eye {h.eye}, the request asked for screen {screen} eye {eye}")
    if h.copy_seq & 1:
        if files:
            raise _bad("frame copy was in progress (odd seq)")
        raise ProbeDecodeError(REASON_TORN, "frame copy was in progress (odd seq)")
    end = FRAME_HEADER_BYTES + h.pixel_bytes
    if len(payload) != end:
        raise _bad(f"frame payload is {len(payload)} bytes, header promises {end}")
    return Frame(h, payload[FRAME_HEADER_BYTES:])


def parse_too_big_payload(payload: bytes, *, session: int, seq: int, screen: int, eye: int) -> int:
    """A TOO_BIG ``frame`` answer's payload (ABI.md): a plain 32-byte frame header and nothing else, built in the probe's own
    memory with an EVEN ``seq``; its ``bytes of pixels`` is the size the frame needs. Returns that size.

    The header must be valid in its own right (known format, a shape of that screen, ``bytes == w*h*bpp``, pad 0) and must
    answer *this* request (session, seq, screen, eye), exactly as :func:`decode_frame` checks; an odd ``seq`` or any byte
    after the header is a BAD_ANSWER. The caller reports the size next to its own capacity; nothing is decoded."""
    payload = bytes(payload)
    if len(payload) != FRAME_HEADER_BYTES:
        raise _bad(f"TOO_BIG payload is {len(payload)} bytes, expected the {FRAME_HEADER_BYTES}-byte frame header only")
    h = parse_frame_header(payload)
    if h.copy_seq & 1:
        raise _bad("TOO_BIG header has an odd seq (the probe builds it outside the frame section, so it is always even)")
    if (h.session, h.req_seq) != (session, seq):
        raise _bad(f"TOO_BIG answers session {h.session:#x} seq {h.req_seq}, not session {session:#x} seq {seq}")
    if (h.screen, h.eye) != (screen, eye):
        raise _bad(f"TOO_BIG is for screen {h.screen} eye {h.eye}, the request asked for screen {screen} eye {eye}")
    return h.pixel_bytes


def encode_frame(h: FrameHeader, pixels: bytes) -> bytes:
    if len(pixels) != h.pixel_bytes:
        raise ValueError("pixel byte count disagrees with the header")
    return encode_frame_header(h) + bytes(pixels)


# --------------------------------------------------------------------------- pixels


def _x5(c: int) -> int:
    return (c << 3) | (c >> 2)


def _x6(c: int) -> int:
    return (c << 2) | (c >> 4)


def _x4(c: int) -> int:
    return (c << 4) | c


def expand_565(px: int) -> tuple[int, int, int]:
    """(r, g, b) of one RGB565 pixel."""
    return _x5(px >> 11), _x6((px >> 5) & 0x3F), _x5(px & 0x1F)


def expand_5551(px: int) -> tuple[int, int, int]:
    """(r, g, b) of one RGB5A1 pixel; green uses the 5-bit rule."""
    return _x5((px >> 11) & 0x1F), _x5((px >> 6) & 0x1F), _x5((px >> 1) & 0x1F)


def expand_4444(px: int) -> tuple[int, int, int]:
    """(r, g, b) of one RGBA4 pixel; alpha is dropped."""
    return _x4((px >> 12) & 0xF), _x4((px >> 8) & 0xF), _x4((px >> 4) & 0xF)


_EXPANDERS = {FMT_RGB565: expand_565, FMT_RGB5A1: expand_5551, FMT_RGBA4: expand_4444}


@lru_cache(maxsize=3)
def _lut16(fmt: int) -> tuple[bytes, ...]:
    ex = _EXPANDERS[fmt]
    return tuple(bytes(ex(px)) for px in range(65536))


def _source_pixels(fmt: int, pixels: bytes) -> list[bytes]:
    """One 3-byte RGB value per pixel, in storage order."""
    if fmt == FMT_RGBA8:  # memory A,B,G,R
        return [bytes((pixels[i + 3], pixels[i + 2], pixels[i + 1])) for i in range(0, len(pixels), 4)]
    if fmt == FMT_BGR8:  # memory B,G,R
        return [bytes((pixels[i + 2], pixels[i + 1], pixels[i])) for i in range(0, len(pixels), 3)]
    lut = _lut16(fmt)
    return [lut[v] for (v,) in struct.iter_unpack("<H", pixels)]


def pixels_to_rgb(h: FrameHeader, pixels: bytes) -> bytes:
    """``width * height * 3`` bytes of R,G,B, row-major, origin top-left, as the screen shows it.

    GSP layout: column-major, ``height`` pixels per column (240), pixel 0 of a column is the BOTTOM row, so
    the pixel at (x, y) is stored at ``x * height + (height - 1 - y)``. Row-major: ``y * width + x``.
    """
    if len(pixels) != h.pixel_bytes or h.pixel_bytes != h.width * h.height * BYTES_PER_PIXEL.get(h.format, 0):
        raise ValueError("pixels do not match the header")
    src = _source_pixels(h.format, bytes(pixels))
    if h.layout == LAYOUT_ROW_MAJOR:
        return b"".join(src)
    hh = h.height
    return b"".join(b"".join(src[hh - 1 - y :: hh]) for y in range(hh))
