"""24-bit BMP reads by partial range, pixel crops, a zlib PNG writer and reader (no image dependency).

Copied from ``probe/bmp.py`` and made async-friendly: ``read_bmp_pixels`` takes an async range reader
and reads the 64-byte header, then ONE contiguous block that holds only the rows that were asked for
(PLAN 3.7: partial reads of only the needed rows). Geometry is bounded to the 3DS screens, which also
bounds every PNG far below ``MAX_PNG_BYTES``.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

HEADER_READ = 0x40  # bytes read at offset 0: the file header, the DIB header and a little slack
MAX_WIDTH = 400  # the top screen; the bottom is 320 wide
MAX_HEIGHT = 240
MAX_PNG_BYTES = 1_000_000  # every encoded PNG stays below this (R1-m4); checked on every encode
SCREEN_SIZES = {"top": (400, 240), "top_right": (400, 240), "bottom": (320, 240)}

RangeReader = Callable[[int, int], Awaitable[bytes]]  # (offset, count) -> bytes


class ImageError(ValueError):
    """Not an image this module understands, or one outside the 3DS screen geometry."""


@dataclass(frozen=True)
class Region:
    """A pixel rectangle ``x, y, w, h`` (top-left origin) on one screen."""

    x: int
    y: int
    w: int
    h: int

    @classmethod
    def parse(cls, raw: object, screen: str = "top") -> Region:
        """Build a region from ``[x, y, w, h]`` and check it lies inside ``screen``; raise ``ImageError``."""
        if (
            not isinstance(raw, (list, tuple))
            or len(raw) != 4
            or not all(isinstance(v, int) and not isinstance(v, bool) for v in raw)
        ):
            raise ImageError("region must be four whole numbers [x, y, w, h]")
        region = cls(*raw)
        width, height = SCREEN_SIZES[screen]
        if region.x < 0 or region.y < 0 or region.w < 1 or region.h < 1:
            raise ImageError("region needs x, y >= 0 and w, h >= 1")
        if region.x + region.w > width or region.y + region.h > height:
            raise ImageError(f"region leaves the {screen} screen ({width}x{height})")
        return region

    def as_list(self) -> list[int]:
        """The ``[x, y, w, h]`` form."""
        return [self.x, self.y, self.w, self.h]


@dataclass(frozen=True)
class Pixels:
    """Row-major 8-bit RGB pixels, no padding."""

    width: int
    height: int
    rgb: bytes

    def __post_init__(self) -> None:
        if self.width < 1 or self.height < 1 or len(self.rgb) != self.width * self.height * 3:
            raise ImageError("pixel buffer size does not match the geometry")

    def crop(self, region: Region) -> Pixels:
        """Return the sub-rectangle ``region`` (it must lie inside this image)."""
        if region.x + region.w > self.width or region.y + region.h > self.height:
            raise ImageError("crop leaves the image")
        stride = self.width * 3
        rows = [
            self.rgb[(region.y + dy) * stride + region.x * 3 : (region.y + dy) * stride + (region.x + region.w) * 3]
            for dy in range(region.h)
        ]
        return Pixels(region.w, region.h, b"".join(rows))


def downscale(pixels: Pixels, factor: int) -> Pixels:
    """Box-filter ``pixels`` down by ``factor`` (I2): each output channel is the mean of its factor x factor block,
    rounded half up, ``(sum + n // 2) // n``. Width and height must divide by ``factor``, else ``ImageError``.

    The result is for an inline copy only. It is never matched, stored as a template or used by a closed check.
    """
    if isinstance(factor, bool) or not isinstance(factor, int) or factor < 1:
        raise ImageError("scale factor must be a whole number >= 1")
    if pixels.width % factor or pixels.height % factor:
        raise ImageError(f"{pixels.width}x{pixels.height} is not divisible by scale {factor}")
    if factor == 1:
        return pixels
    count, half = factor * factor, factor * factor // 2
    stride = pixels.width * 3
    rows = bytearray()
    for oy in range(pixels.height // factor):
        row = bytearray(pixels.width // factor * 3)
        for channel in range(3):
            planes = [
                pixels.rgb[(oy * factor + dy) * stride + channel : (oy * factor + dy + 1) * stride : 3]
                for dy in range(factor)
            ]
            columns = [sum(values) for values in zip(*planes, strict=True)]
            blocks = [sum(values) for values in zip(*(columns[k::factor] for k in range(factor)), strict=True)]
            row[channel::3] = bytes((total + half) // count for total in blocks)
        rows += row
    return Pixels(pixels.width // factor, pixels.height // factor, bytes(rows))


# ---------------------------------------------------------------- BMP
@dataclass(frozen=True)
class BmpHeader:
    """What the macro needs from a BMP: geometry and where the pixels start."""

    width: int
    height: int
    bits_per_pixel: int
    data_offset: int
    top_down: bool

    @property
    def row_bytes(self) -> int:
        """Bytes per stored row, padded to a multiple of 4."""
        return (self.width * self.bits_per_pixel // 8 + 3) & ~3


def parse_header(head: bytes) -> BmpHeader:
    """Parse the first ``HEADER_READ`` bytes of a BMP; raise ``ImageError`` for anything else."""
    if len(head) < 54 or head[:2] != b"BM":
        raise ImageError("not a BMP (bad magic or short header)")
    data_offset = struct.unpack_from("<I", head, 10)[0]
    width, height = struct.unpack_from("<ii", head, 18)
    bits = struct.unpack_from("<H", head, 28)[0]
    if bits != 24:
        raise ImageError(f"expected a 24-bit BMP, got {bits}")
    header = BmpHeader(width, abs(height), bits, data_offset, top_down=height < 0)
    if not 1 <= header.width <= MAX_WIDTH or not 1 <= header.height <= MAX_HEIGHT:
        raise ImageError(f"BMP geometry {header.width}x{header.height} is outside the 3DS screens")
    return header


def bgr_to_rgb(row: bytes) -> bytes:
    """Swap B and R in every pixel of one row."""
    swapped = bytearray(row)
    swapped[0::3], swapped[2::3] = row[2::3], row[0::3]
    return bytes(swapped)


async def read_bmp_pixels(pread: RangeReader, region: Region | None = None) -> Pixels:
    """Read a BMP through ``pread`` and return its pixels (or only ``region`` of them).

    Reads the header, then one contiguous block holding only the rows of ``region``.
    """
    header = parse_header(await pread(0, HEADER_READ))
    area = region or Region(0, 0, header.width, header.height)
    if area.x + area.w > header.width or area.y + area.h > header.height:
        raise ImageError("region leaves the BMP")
    first_stored = area.y if header.top_down else header.height - area.y - area.h
    block = await pread(header.data_offset + first_stored * header.row_bytes, area.h * header.row_bytes)
    if len(block) < area.h * header.row_bytes:
        raise ImageError("short pixel read")
    rows = []
    for dy in range(area.h):
        stored = dy if header.top_down else area.h - 1 - dy
        start = stored * header.row_bytes + area.x * 3
        rows.append(bgr_to_rgb(block[start : start + area.w * 3]))
    return Pixels(area.w, area.h, b"".join(rows))


def make_test_bmp(width: int, height: int, pixel: Callable[[int, int], tuple[int, int, int]]) -> bytes:
    """Build a bottom-up 24-bit BMP from an ``(x, y) -> (r, g, b)`` function (tests and fakes)."""
    row_bytes = (width * 3 + 3) & ~3
    data = bytearray()
    for y in range(height - 1, -1, -1):
        row = bytearray()
        for x in range(width):
            r, g, b = pixel(x, y)
            row += bytes((b, g, r))
        data += row + b"\x00" * (row_bytes - len(row))
    header = (
        b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54)
        + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(data), 2835, 2835, 0, 0)
    )  # fmt: skip
    return header + bytes(data)


# ---------------------------------------------------------------- PNG
def _chunk(tag: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(tag + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", crc)


def encode_png(pixels: Pixels) -> bytes:
    """Encode ``pixels`` as an 8-bit RGB PNG (filter 0, zlib level 6); raise if it exceeds ``MAX_PNG_BYTES``."""
    stride = pixels.width * 3
    raw = b"".join(b"\x00" + pixels.rgb[y * stride : (y + 1) * stride] for y in range(pixels.height))
    ihdr = struct.pack(">IIBBBBB", pixels.width, pixels.height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")
    )  # fmt: skip
    if len(png) >= MAX_PNG_BYTES:
        raise ImageError(f"PNG of {len(png)} bytes reaches the {MAX_PNG_BYTES} byte limit")
    return png


def decode_png(data: bytes) -> Pixels:
    """Decode a PNG written by :func:`encode_png` (8-bit RGB, filter 0 only); raise ``ImageError`` otherwise."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageError("not a PNG")
    pos, ihdr, idat = 8, None, []
    while pos + 8 <= len(data):
        (length,) = struct.unpack_from(">I", data, pos)
        tag = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        if len(body) != length:
            raise ImageError("truncated PNG chunk")
        if tag == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif tag == b"IDAT":
            idat.append(body)
        pos += 12 + length
    if ihdr is None or ihdr[2:] != (8, 2, 0, 0, 0):
        raise ImageError("only 8-bit RGB non-interlaced PNGs are supported")
    width, height = ihdr[0], ihdr[1]
    if not 1 <= width <= MAX_WIDTH or not 1 <= height <= MAX_HEIGHT:
        raise ImageError("PNG geometry is outside the 3DS screens")
    stride = width * 3
    expected = height * (stride + 1)
    inflater = zlib.decompressobj()
    try:  # at most one byte over what the geometry allows, so a decompression bomb never inflates
        raw = inflater.decompress(b"".join(idat), expected + 1)
    except zlib.error as exc:
        raise ImageError(f"bad PNG data: {exc}") from exc
    if len(raw) > expected or inflater.unconsumed_tail:
        raise ImageError("PNG data is larger than its geometry")
    if not inflater.eof:
        raise ImageError("bad PNG data: incomplete stream")
    if len(raw) != height * (stride + 1):
        raise ImageError("PNG data does not match its geometry")
    rows = []
    for y in range(height):
        line = raw[y * (stride + 1) : (y + 1) * (stride + 1)]
        if line[0] != 0:
            raise ImageError("unsupported PNG row filter")
        rows.append(line[1:])
    return Pixels(width, height, b"".join(rows))


def mean_abs_diff(a: Pixels, b: Pixels) -> float:
    """Mean absolute difference per channel (0..255) of two same-size images; raise ``ImageError`` if sizes differ."""
    if (a.width, a.height) != (b.width, b.height):
        raise ImageError("images differ in size")
    total = sum(abs(x - y) for x, y in zip(a.rgb, b.rgb, strict=True))
    return total / len(a.rgb)
