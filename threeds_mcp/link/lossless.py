# SPDX-License-Identifier: GPL-3.0-or-later
"""The lossless screenshot format of ``SHOT format=2`` (PROTOCOL.md section 9; PLAN 5.2): the decoder.

A screen is a run of independent blocks, one per strip of 16 stored lines (the last may hold fewer). Each block is
``00`` + the strip's pixels (lines x 240 x bytes-per-pixel, no stride pad), or ``01`` + a u16 little-endian length n + n
coded bytes. The coder is QOI-style (the public QOI description; the console's ``lossless.c`` and
``tools/lossless_pregate.py`` are its twins): a 64-entry index of recent pixels, runs, small differences, a raw pixel.

  00iiiiii  index          01drdgdb  small difference (2 bits each, bias 2)   10gggggg rrrrbbbb  luma (dg bias 32, dr-dg and db-dg bias 8)
  110rrrrr  run of 1..62 (0xC0..0xFD; the field is run - 1; 0xFF is never used)       11111110  raw pixel (24-bit: r g b; 16-bit: the two stored bytes)

The index hash is (r*3 + g*5 + b*7) mod 64 on the channel values. 24-bit pixels are the stored bytes b, g, r and their
differences wrap at 8 bits; 16-bit pixels are little-endian RGB565 and the same opcodes work on the 5, 6, 5 bit channels
without wrapping. Standard library only. Every malformed stream raises ``LosslessError``; nothing is guessed.
"""

from __future__ import annotations

STRIP_LINES = 16
PIXELS = 240
OPCODE_RAW_PIXEL = 0xFE
OPCODE_UNUSED = 0xFF  # runs end at 0xFD; a decoder that read 0xFF as a run of 64 would hide a damaged 0xFE


class LosslessError(ValueError):
    """The coded bytes break the format (a short stream, a bad tag, a length that does not fit, a run past the strip)."""


def max_wire_bytes(lines: int, bpp: int) -> int:
    """The most bytes one screen of ``lines`` stored lines can take on the wire: raw plus one tag byte a strip."""
    return lines * PIXELS * bpp + -(-lines // STRIP_LINES)


def _strip(body: memoryview, pos: int, end: int, count: int, bpp: int, out: bytearray) -> None:
    """Decode the coded bytes ``body[pos:end]`` into ``count`` pixels appended to ``out``."""
    index = [(0, 0, 0)] * 64
    pr = pg = pb = 0
    made = 0
    if bpp == 3:
        while made < count:
            if pos >= end:
                raise LosslessError("a coded strip ends before its pixels are all made")
            op = body[pos]
            pos += 1
            if op == OPCODE_UNUSED:
                raise LosslessError("opcode 0xFF is not used")
            if op >= 0xC0 and op != OPCODE_RAW_PIXEL:
                run = (op & 0x3F) + 1
                if made + run > count:
                    raise LosslessError("a run goes past the end of its strip")
                out += bytes((pb, pg, pr)) * run
                made += run
                continue
            if op == OPCODE_RAW_PIXEL:
                if pos + 3 > end:
                    raise LosslessError("a raw pixel is cut short")
                pr, pg, pb = body[pos], body[pos + 1], body[pos + 2]
                pos += 3
            elif op < 0x40:
                pr, pg, pb = index[op]
            elif op < 0x80:
                pr = (pr + ((op >> 4) & 3) - 2) & 255
                pg = (pg + ((op >> 2) & 3) - 2) & 255
                pb = (pb + (op & 3) - 2) & 255
            else:
                if pos >= end:
                    raise LosslessError("a luma opcode is cut short")
                dg = (op & 0x3F) - 32
                second = body[pos]
                pos += 1
                pr = (pr + dg + (second >> 4) - 8) & 255
                pg = (pg + dg) & 255
                pb = (pb + dg + (second & 15) - 8) & 255
            if op >= 0x40:
                index[(pr * 3 + pg * 5 + pb * 7) & 63] = (pr, pg, pb)
            out += bytes((pb, pg, pr))
            made += 1
    else:
        while made < count:
            if pos >= end:
                raise LosslessError("a coded strip ends before its pixels are all made")
            op = body[pos]
            pos += 1
            if op == OPCODE_UNUSED:
                raise LosslessError("opcode 0xFF is not used")
            if op >= 0xC0 and op != OPCODE_RAW_PIXEL:
                run = (op & 0x3F) + 1
                if made + run > count:
                    raise LosslessError("a run goes past the end of its strip")
                value = (pr << 11) | (pg << 5) | pb
                out += bytes((value & 255, value >> 8)) * run
                made += run
                continue
            if op == OPCODE_RAW_PIXEL:
                if pos + 2 > end:
                    raise LosslessError("a raw pixel is cut short")
                value = body[pos] | (body[pos + 1] << 8)
                pos += 2
                pr, pg, pb = (value >> 11) & 31, (value >> 5) & 63, value & 31
            elif op < 0x40:
                pr, pg, pb = index[op]
            elif op < 0x80:
                pr += ((op >> 4) & 3) - 2
                pg += ((op >> 2) & 3) - 2
                pb += (op & 3) - 2
            else:
                if pos >= end:
                    raise LosslessError("a luma opcode is cut short")
                dg = (op & 0x3F) - 32
                second = body[pos]
                pos += 1
                pr += dg + (second >> 4) - 8
                pg += dg
                pb += dg + (second & 15) - 8
            if not (0 <= pr <= 31 and 0 <= pg <= 63 and 0 <= pb <= 31):
                raise LosslessError("a difference leaves the range of a 5-6-5 channel")
            if op >= 0x40:
                index[(pr * 3 + pg * 5 + pb * 7) & 63] = (pr, pg, pb)
            value = (pr << 11) | (pg << 5) | pb
            out += bytes((value & 255, value >> 8))
            made += 1
    if pos != end:
        raise LosslessError("a coded strip has bytes left over after its pixels")


def decode_screen(
    data: bytes | memoryview, offset: int, lines: int, bpp: int, coded_ok: bool = True
) -> tuple[bytes, int]:
    """Decode one screen of ``lines`` stored lines of 240 pixels starting at ``data[offset]``.

    Returns the pixels (``lines`` x 240 x ``bpp`` bytes, no stride pad, in stored order) and the offset just past the
    screen's last block. ``coded_ok`` is False for a pixel format the console never codes (raw blocks only: tag 1 is then an error). ``bpp`` is 3 (BGR8), 2 (RGB565) or, for a pixel format with no coder (the console sends raw blocks), 4.
    """
    if bpp not in (2, 3, 4) or lines < 1:
        raise LosslessError("not a pixel size this format codes")
    body = memoryview(data)
    out = bytearray()
    pos = offset
    for first in range(0, lines, STRIP_LINES):
        count_lines = min(STRIP_LINES, lines - first)
        raw = count_lines * PIXELS * bpp
        if pos >= len(body):
            raise LosslessError("the data ends before the last strip")
        tag = body[pos]
        pos += 1
        if tag == 0:
            if pos + raw > len(body):
                raise LosslessError("a raw strip is cut short")
            out += body[pos : pos + raw]
            pos += raw
        elif tag == 1 and coded_ok and bpp != 4:
            if pos + 2 > len(body):
                raise LosslessError("a coded strip's length is cut short")
            length = body[pos] | (body[pos + 1] << 8)
            pos += 2
            if length > raw - 3:  # the console codes a strip only when length + 3 is no larger than the raw pixels
                raise LosslessError("a coded strip is longer than the console would have coded it")
            if pos + length > len(body):
                raise LosslessError("a coded strip is cut short")
            _strip(body, pos, pos + length, count_lines * PIXELS, bpp, out)
            pos += length
        else:
            raise LosslessError(f"unknown strip tag {tag}")
    return bytes(out), pos
