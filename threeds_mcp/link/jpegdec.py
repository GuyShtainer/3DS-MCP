"""A baseline JPEG decoder in plain Python (no image dependency, like ``screens/image.py``).

The console's stream frames are baseline, sequential, 8-bit JPEGs (PROTOCOL.md 9; JPEGENC): one scan, 1 or 3 components,
4:4:4 or 4:2:0, optional restart intervals. Anything else (progressive, 12-bit, arithmetic coding, several scans) raises
``JpegError``. The result is three colour planes, row-major, one byte per pixel, which ``convert.upright`` turns into the
picture the SHOT converters give. A 400x240 picture takes about a second: decode lazily, once per frame.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import cache

ZIGZAG = (
    0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63,
)  # fmt: skip
MAX_SIDE = 2048  # far above the 800 x 240 of the widest screen; bounds the work a bad header can ask for


class JpegError(ValueError):
    """The bytes are not a baseline JPEG this decoder reads."""


@dataclass
class _Component:
    ident: int
    h: int
    v: int
    tq: int
    dc_table: int = 0
    ac_table: int = 0
    pred: int = 0
    width: int = 0  # plane width in samples (whole blocks)
    plane: bytearray | None = None


@cache
def _cosines() -> tuple[tuple[float, ...], ...]:
    """C[x][u] = c(u) / 2 * cos((2x + 1) u pi / 16), the 1-D inverse transform matrix."""
    return tuple(
        tuple((math.sqrt(0.5) if u == 0 else 1.0) / 2 * math.cos((2 * x + 1) * u * math.pi / 16) for u in range(8))
        for x in range(8)
    )


def _idct(coef: list[int]) -> list[int]:
    """The 8x8 inverse DCT of dequantised coefficients (natural order) to 64 samples, level-shifted and clamped."""
    cos = _cosines()
    if not any(coef[1:]):  # DC only: a flat block
        flat = min(255, max(0, round(coef[0] / 8 + 128)))
        return [flat] * 64
    tmp = [0.0] * 64
    for row in range(8):  # rows: tmp[row][x] = sum_u coef[row][u] C[x][u]
        base = row * 8
        line = coef[base : base + 8]
        if not any(line):
            continue
        for x in range(8):
            c = cos[x]
            tmp[base + x] = sum(line[u] * c[u] for u in range(8) if line[u])
    out = [0] * 64
    for x in range(8):  # columns
        column = [tmp[v * 8 + x] for v in range(8)]
        for y in range(8):
            c = cos[y]
            value = round(sum(column[v] * c[v] for v in range(8) if column[v]) + 128)
            out[y * 8 + x] = 255 if value > 255 else (0 if value < 0 else value)
    return out


class _Huffman:
    def __init__(self, counts: bytes, symbols: bytes) -> None:
        self.table: dict[tuple[int, int], int] = {}
        code = index = 0
        for length in range(1, 17):
            for _ in range(counts[length - 1]):
                self.table[(length, code)] = symbols[index]
                index += 1
                code += 1
            code <<= 1


class _Bits:
    """The entropy-coded bytes of one restart interval, with the 0xFF00 stuffing already removed."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0  # bit position

    def bit(self) -> int:
        byte = self.pos >> 3
        if byte >= len(self.data):
            raise JpegError("the entropy-coded data ends early")
        value = (self.data[byte] >> (7 - (self.pos & 7))) & 1
        self.pos += 1
        return value

    def bits(self, count: int) -> int:
        value = 0
        for _ in range(count):
            value = (value << 1) | self.bit()
        return value

    def symbol(self, huff: _Huffman) -> int:
        code = 0
        for length in range(1, 17):
            code = (code << 1) | self.bit()
            found = huff.table.get((length, code))
            if found is not None:
                return found
        raise JpegError("a Huffman code is not in its table")

    def receive_extend(self, count: int) -> int:
        if count == 0:
            return 0
        value = self.bits(count)
        return value if value >= 1 << (count - 1) else value - (1 << count) + 1


def _split_scan(data: bytes, start: int) -> tuple[list[bytes], int]:
    """The entropy-coded segments from ``start`` (cut at RSTn markers, unstuffed) and the offset of the marker that ends them."""
    segments: list[bytes] = []
    current = bytearray()
    i = start
    while i < len(data):
        byte = data[i]
        if byte != 0xFF:
            current.append(byte)
            i += 1
            continue
        if i + 1 >= len(data):
            raise JpegError("the data ends inside a marker")
        nxt = data[i + 1]
        if nxt == 0x00:
            current.append(0xFF)
            i += 2
        elif 0xD0 <= nxt <= 0xD7:
            segments.append(bytes(current))
            current = bytearray()
            i += 2
        elif nxt == 0xFF:
            i += 1
        else:
            segments.append(bytes(current))
            return segments, i
    raise JpegError("the scan has no end marker")


def _decode_block(bits: _Bits, comp: _Component, dc: _Huffman, ac: _Huffman, quant: list[int]) -> list[int]:
    coef = [0] * 64
    size = bits.symbol(dc)
    if size > 11:
        raise JpegError("a DC size is out of range")
    comp.pred += bits.receive_extend(size)
    coef[0] = comp.pred * quant[0]
    k = 1
    while k < 64:
        rs = bits.symbol(ac)
        run, size = rs >> 4, rs & 15
        if size == 0:
            if run != 15:
                break  # end of block
            k += 16
            continue
        k += run
        if k > 63:
            raise JpegError("an AC run leaves the block")
        coef[ZIGZAG[k]] = bits.receive_extend(size) * quant[k]
        k += 1
    return coef


def decode(data: bytes, expect: tuple[int, int] | None = None) -> tuple[int, int, bytes, bytes, bytes]:
    """Decode a baseline JPEG to ``(width, height, red, green, blue)``; each plane is ``width * height`` bytes, row-major.
    With ``expect`` ``(width, height)`` a frame header of another size is ``JpegError`` before any pixel work.

    Raises ``JpegError`` for anything that is not a baseline, 8-bit, single-scan JPEG of 1 or 3 components, or whose
    data is damaged or cut short.
    """
    if data[:2] != b"\xff\xd8":
        raise JpegError("no JPEG start marker")
    quants: dict[int, list[int]] = {}
    huffs: dict[tuple[int, int], _Huffman] = {}
    comps: list[_Component] = []
    width = height = restart = 0
    pos = 2
    scan_at = -1
    while pos + 4 <= len(data) and scan_at < 0:
        if data[pos] != 0xFF:
            raise JpegError("a marker is missing")
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        length = (data[pos + 2] << 8) | data[pos + 3]
        body = data[pos + 4 : pos + 2 + length]
        if length < 2 or len(body) != length - 2:
            raise JpegError("a segment is cut short")
        pos += 2 + length
        if marker == 0xDB:  # quantisation tables
            i = 0
            while i < len(body):
                precision, ident = body[i] >> 4, body[i] & 15
                size = 128 if precision else 64
                raw = body[i + 1 : i + 1 + size]
                if len(raw) != size:
                    raise JpegError("a quantisation table is cut short")
                values = [(raw[2 * j] << 8) | raw[2 * j + 1] for j in range(64)] if precision else list(raw)
                quants[ident] = values  # zigzag order
                i += 1 + size
        elif marker == 0xC4:  # Huffman tables
            i = 0
            while i + 17 <= len(body):
                kind, ident = body[i] >> 4, body[i] & 15
                counts = body[i + 1 : i + 17]
                total = sum(counts)
                symbols = body[i + 17 : i + 17 + total]
                if len(symbols) != total:
                    raise JpegError("a Huffman table is cut short")
                huffs[(kind, ident)] = _Huffman(counts, symbols)
                i += 17 + total
        elif marker == 0xC0:  # baseline frame
            if len(body) < 6 or body[0] != 8:
                raise JpegError("only 8-bit baseline frames are read")
            height, width = (body[1] << 8) | body[2], (body[3] << 8) | body[4]
            count = body[5]
            if count not in (1, 3) or len(body) != 6 + 3 * count:
                raise JpegError("only 1 or 3 components are read")
            comps = [_Component(body[6 + 3 * j], body[7 + 3 * j] >> 4, body[7 + 3 * j] & 15, body[8 + 3 * j]) for j in range(count)]
        elif marker in (0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            raise JpegError("only baseline sequential JPEGs are read")
        elif marker == 0xDD:
            restart = (body[0] << 8) | body[1] if len(body) == 2 else 0
        elif marker == 0xDA:  # start of scan
            if not comps or len(body) < 1 + 2 * len(comps) or body[0] != len(comps):
                raise JpegError("the scan does not cover the frame's components")
            for j, comp in enumerate(comps):
                if body[1 + 2 * j] != comp.ident:
                    raise JpegError("the scan names another component order")
                comp.dc_table, comp.ac_table = body[2 + 2 * j] >> 4, body[2 + 2 * j] & 15
            scan_at = pos
    if scan_at < 0 or not comps:
        raise JpegError("no frame and scan")
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise JpegError("the picture size is out of range")
    if expect is not None and (width, height) != tuple(expect):
        raise JpegError("the JPEG size is not the one its image header declares")
    hmax, vmax = max(c.h for c in comps), max(c.v for c in comps)
    if any(not (1 <= c.h <= 4 and 1 <= c.v <= 4 and hmax % c.h == 0 and vmax % c.v == 0) for c in comps):
        raise JpegError("the sampling factors are not whole ratios")
    mcus_x, mcus_y = -(-width // (8 * hmax)), -(-height // (8 * vmax))
    for comp in comps:
        comp.width = mcus_x * comp.h * 8
        comp.plane = bytearray(comp.width * mcus_y * comp.v * 8)
        if comp.tq not in quants or (0, comp.dc_table) not in huffs or (1, comp.ac_table) not in huffs:
            raise JpegError("a table the scan names was not sent")
    segments, _end = _split_scan(data, scan_at)
    interval = restart or mcus_x * mcus_y
    expected = -(-(mcus_x * mcus_y) // interval)
    if len(segments) < expected:
        raise JpegError("the scan has fewer restart intervals than the picture needs")
    for index in range(mcus_x * mcus_y):
        if index % interval == 0:
            bits = _Bits(segments[index // interval])
            for comp in comps:
                comp.pred = 0
        row, col = divmod(index, mcus_x)
        for comp in comps:
            dc, ac, quant = huffs[(0, comp.dc_table)], huffs[(1, comp.ac_table)], quants[comp.tq]
            for by in range(comp.v):
                for bx in range(comp.h):
                    block = _idct(_decode_block(bits, comp, dc, ac, quant))
                    top = (row * comp.v + by) * 8
                    left = (col * comp.h + bx) * 8
                    plane = comp.plane
                    for y in range(8):
                        at = (top + y) * comp.width + left
                        plane[at : at + 8] = bytes(block[y * 8 : y * 8 + 8])
    return (width, height, *_to_rgb(comps, width, height, hmax, vmax))


def _full_row(comp: _Component, y: int, width: int, hmax: int, vmax: int) -> bytes:
    """Row ``y`` of the full-size picture for one component (nearest-neighbour upsampling)."""
    assert comp.plane is not None
    src = (y * comp.v // vmax) * comp.width
    row = comp.plane[src : src + comp.width]
    ratio = hmax // comp.h
    if ratio == 1:
        return bytes(row[:width])
    wide = bytearray(len(row) * ratio)
    for i in range(ratio):
        wide[i::ratio] = row
    return bytes(wide[:width])


def _to_rgb(comps: list[_Component], width: int, height: int, hmax: int, vmax: int) -> tuple[bytes, bytes, bytes]:
    if len(comps) == 1:
        plane = b"".join(_full_row(comps[0], y, width, hmax, vmax) for y in range(height))
        return plane, plane, plane
    cr_r = [round(1.402 * (v - 128)) for v in range(256)]
    cb_b = [round(1.772 * (v - 128)) for v in range(256)]
    cr_g = [0.714136 * (v - 128) for v in range(256)]
    cb_g = [0.344136 * (v - 128) for v in range(256)]
    clamp = bytes([0] * 256 + list(range(256)) + [255] * 256)  # index value + 256
    reds, greens, blues = bytearray(), bytearray(), bytearray()
    for y in range(height):
        luma, cb, cr = (_full_row(c, y, width, hmax, vmax) for c in comps)
        reds += bytes(clamp[a + cr_r[r] + 256] for a, r in zip(luma, cr))
        greens += bytes(clamp[a - round(cb_g[b] + cr_g[r]) + 256] for a, b, r in zip(luma, cb, cr))
        blues += bytes(clamp[a + cb_b[b] + 256] for a, b in zip(luma, cb))
    return bytes(reds), bytes(greens), bytes(blues)
