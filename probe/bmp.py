"""24-bit BMP header and row reads by partial pread, plus a zlib PNG writer."""
from __future__ import annotations

import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass

HEADER_READ = 0x40  # bytes read at offset 0: the file header, the DIB header and a little slack


class BmpError(ValueError):
    """Not a BMP this tool understands."""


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
    """Parse the first ``HEADER_READ`` bytes of a BMP."""
    if len(head) < 54 or head[:2] != b"BM":
        raise BmpError("not a BMP (bad magic or short header)")
    data_offset = struct.unpack_from("<I", head, 10)[0]
    width, height = struct.unpack_from("<ii", head, 18)
    bits = struct.unpack_from("<H", head, 28)[0]
    if bits != 24:
        raise BmpError(f"expected a 24-bit BMP, got {bits}")
    return BmpHeader(width, abs(height), bits, data_offset, top_down=height < 0)


PRead = Callable[[int, int], bytes]  # (count, offset) -> bytes


def read_header(pread: PRead) -> BmpHeader:
    """One partial read at offset 0."""
    return parse_header(pread(HEADER_READ, 0))


def read_row(pread: PRead, header: BmpHeader, y: int) -> bytes:
    """Read image row ``y`` (0 = top of the picture) as stored BGR bytes, without padding."""
    if not 0 <= y < header.height:
        raise BmpError("row out of range")
    stored = y if header.top_down else header.height - 1 - y
    offset = header.data_offset + stored * header.row_bytes
    raw = pread(header.row_bytes, offset)
    if len(raw) < header.width * 3:
        raise BmpError("short row read")
    return raw[:header.width * 3]


def bgr_rows_to_rgb(rows: list[bytes]) -> bytes:
    """Swap B and R in every pixel of the given rows and join them."""
    out = bytearray()
    for row in rows:
        swapped = bytearray(row)
        swapped[0::3], swapped[2::3] = row[2::3], row[0::3]
        out += swapped
    return bytes(out)


def bmp_bytes_to_png(bmp: bytes) -> bytes:
    """Convert a whole 24-bit BMP file to a PNG using only zlib and struct."""
    header = parse_header(bmp[:HEADER_READ])
    rows = []
    for y in range(header.height):
        stored = y if header.top_down else header.height - 1 - y
        start = header.data_offset + stored * header.row_bytes
        rows.append(bmp[start:start + header.width * 3])
    return encode_png(header.width, header.height, bgr_rows_to_rgb(rows))


def _chunk(tag: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(tag + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", crc)


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    """Encode 8-bit RGB pixels (row-major, no padding) as a PNG."""
    if len(rgb) != width * height * 3:
        raise BmpError("pixel buffer size does not match the geometry")
    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride:(y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b""))


def make_test_bmp(width: int, height: int, pixel: Callable[[int, int], tuple[int, int, int]]) -> bytes:
    """Build a bottom-up 24-bit BMP from an (x, y) -> (r, g, b) function (for tests and fakes)."""
    row_bytes = (width * 3 + 3) & ~3
    data = bytearray()
    for y in range(height - 1, -1, -1):
        row = bytearray()
        for x in range(width):
            r, g, b = pixel(x, y)
            row += bytes((b, g, r))
        data += row + b"\x00" * (row_bytes - len(row))
    header = (b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54)
              + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(data), 2835, 2835, 0, 0))
    return header + bytes(data)
