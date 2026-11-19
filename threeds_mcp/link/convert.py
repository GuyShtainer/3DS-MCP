"""Console framebuffer bytes to an RGB picture (PROTOCOL.md section 9).

The console sends a screen as it stores it: a quarter turn, each stored line is one screen column, pixel 0 of a line
is the bottom of the screen, and a line may be longer than its pixels (the stride; the pad is skipped here). The five
pixel formats follow the cases of Luma3DS v13.4 ``draw.c:288-350``, written out again here in Python so the C twin
(``pixfmt.c``) and this file cannot share a mistake.
"""

from __future__ import annotations

import sys
from array import array
from functools import cache

from threeds_mcp.link.frames import FORMAT_BYTES, ImageHeader
from threeds_mcp.screens.image import Pixels


class ConvertError(ValueError):
    """The header and the bytes do not describe a picture this module can build."""


def _expand5(value: int) -> int:
    return (value << 3) | (value >> 2)


@cache
def _table(fmt: int) -> tuple[bytes, bytes, bytes]:
    """Red, green and blue bytes for every 16-bit stored value of a 2-byte format (65,536 entries each)."""
    reds, greens, blues = bytearray(65536), bytearray(65536), bytearray(65536)
    for value in range(65536):
        if fmt == 2:  # RGB565
            red, green, blue = _expand5(value >> 11), ((value >> 5) & 0x3F) << 2 | ((value >> 5) & 0x3F) >> 4, _expand5(value & 0x1F)
        elif fmt == 3:  # RGB5A1
            red, green, blue = _expand5(value >> 11), _expand5((value >> 6) & 0x1F), _expand5((value >> 1) & 0x1F)
        else:  # RGBA4
            red, green, blue = (value >> 12) * 17, ((value >> 8) & 0xF) * 17, ((value >> 4) & 0xF) * 17
        reds[value], greens[value], blues[value] = red, green, blue
    return bytes(reds), bytes(greens), bytes(blues)


def _planes(fmt: int, packed: bytes) -> tuple[bytes, bytes, bytes]:
    """Red, green and blue planes (one byte per pixel, stored order) of ``packed`` pixels without padding."""
    if fmt == 0:  # bytes A B G R
        return packed[3::4], packed[2::4], packed[1::4]
    if fmt == 1:  # bytes B G R
        return packed[2::3], packed[1::3], packed[0::3]
    values = array("H")
    values.frombytes(packed)
    if sys.byteorder == "big":
        values.byteswap()
    reds, greens, blues = _table(fmt)
    return (
        bytes(map(reds.__getitem__, values)),
        bytes(map(greens.__getitem__, values)),
        bytes(map(blues.__getitem__, values)),
    )


def to_pixels(header: ImageHeader, data: bytes) -> Pixels:
    """Convert one screen's bytes to row-major RGB, upright: width = stored lines, height = 240.

    Skips the stride pad and turns the picture a quarter turn. Raises ``ConvertError`` for an unknown format, a stride
    under the pixel bytes, or data of another length than the header declares.
    """
    bpp = FORMAT_BYTES.get(header.fmt)
    if bpp is None:
        raise ConvertError(f"pixel format {header.fmt} is not one of the five raw formats")
    if header.pixels < 1 or header.lines < 1 or header.stride < header.pixels * bpp:
        raise ConvertError("stride is shorter than the pixels of a line")
    if len(data) != header.stride * header.lines or header.length != len(data):
        raise ConvertError("the data length does not match stride x lines")
    row_bytes = header.pixels * bpp
    packed = b"".join(data[i * header.stride : i * header.stride + row_bytes] for i in range(header.lines))
    red, green, blue = _planes(header.fmt, packed)
    return upright(red, green, blue, header.pixels, header.lines)


def upright(red: bytes, green: bytes, blue: bytes, height: int, width: int) -> Pixels:
    """Turn colour planes in stored order (``width`` stored lines of ``height`` pixels each, no pad) into upright row-major
    RGB: pixel 0 of a stored line is the bottom of the screen."""
    out = bytearray()
    for y in range(height):
        start = height - 1 - y  # stored pixel 0 is the bottom of the screen
        row = bytearray(width * 3)
        row[0::3], row[1::3], row[2::3] = red[start::height], green[start::height], blue[start::height]
        out += row
    return Pixels(width, height, bytes(out))
