#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lossless pre-gate (slice S1-5, PLAN section 5.2): which lossless codec, if any, for `SHOT format=2`.

Python models of the three candidates, on synthetic 3DS screens (no retail picture is used or stored):

  A    QOI-style on the native pixels (index of 64, runs, small differences, raw pixel); pure-Python decoder.
  B    deflate with run matches only and the fixed Huffman codes (RFC 1951); decoded with the standard `zlib`.
       B1 matches at distance 1 (zlib's Z_RLE idea, byte runs); B2 at distance = bytes a pixel (pixel runs).
  C    B with a dynamic Huffman table per strip; modelled by `zlib` with `Z_RLE`, one stream per strip.

Every codec works on independent strips of 16 native lines (the framebuffer is column-major, so a native line is
one 240-pixel column), each with a one-byte tag: coded, or raw when coding would be larger. Every encode is
checked by a decode back to the original bytes.

  lossless_pregate.py [--repeat N] [--seed S] [--ui-only]      prints a Markdown report on stdout

Standard library only. The console's encode time is an ESTIMATE (cycles per unit, below); the Mac decode time is
measured here with the very decoders the server would use.
"""

from __future__ import annotations

import argparse
import random
import statistics
import struct
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass

STRIP_LINES = 16
SCREENS = {"top": (400, 240), "bottom": (320, 240)}
RATES = {"170 KB/s": 170e3, "0.55 MB/s": 0.55e6, "1.15 MB/s": 1.15e6}
CPU_HZ = 804e6
# Console encode cost estimates (UNVERIFIED until H1c-16), cycles per unit on the ARM11 at 804 MHz.
ENC_CYCLES = {"A": ("pixel", 40.0), "B1": ("byte", 15.0), "B2": ("byte", 15.0), "C": ("byte", 45.0)}
CODE_BYTES = {"A": 1024, "B1": 1536, "B2": 1600, "C": 3584}  # PLAN section 5.2's estimates; limit 4096
CODE_LIMIT = 4096
BEAT_RAW = 0.75  # a candidate must be 25 % faster than raw end to end at 0.55 MB/s


# ---------------------------------------------------------------- synthetic screens

Pixel = tuple[int, int, int]


class Canvas:
    """A W x H picture of 8-bit (r, g, b) pixels, drawn in row-major order, dumped in native column order."""

    def __init__(self, width: int, height: int, fill: Pixel) -> None:
        self.width, self.height = width, height
        self.rows = [[fill] * width for _ in range(height)]

    def rect(self, x0: int, y0: int, w: int, h: int, color: Pixel) -> None:
        for y in range(max(y0, 0), min(y0 + h, self.height)):
            row = self.rows[y]
            for x in range(max(x0, 0), min(x0 + w, self.width)):
                row[x] = color

    def put(self, x: int, y: int, color: Pixel) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.rows[y][x] = color

    def text(self, x0: int, y0: int, chars: int, color: Pixel, rng: random.Random, scale: int = 1) -> None:
        """Glyph-like noise: 5x7 random bitmaps stand in for text (no font needed)."""
        for c in range(chars):
            bits = [[rng.random() < 0.45 for _ in range(5)] for _ in range(7)]
            for gy in range(7):
                for gx in range(5):
                    if bits[gy][gx]:
                        self.rect(x0 + (c * 6 + gx) * scale, y0 + gy * scale, scale, scale, color)

    def native(self) -> list[Pixel]:
        """Column-major, bottom to top: the framebuffer order of the 3DS."""
        return [self.rows[y][x] for x in range(self.width) for y in range(self.height - 1, -1, -1)]


def clamp(v: float) -> int:
    return 0 if v < 0 else 255 if v > 255 else int(v)


def scene_home(w: int, h: int, rng: random.Random) -> Canvas:
    """HOME-menu-like: smooth wallpaper gradient, a status bar, a grid of flat icons with text labels."""
    cv = Canvas(w, h, (0, 0, 0))
    for y in range(h):
        base = (200 - y * 0.35, 215 - y * 0.30, 235 - y * 0.2)
        for x in range(w):
            wob = 6 * ((x * 7 + y * 3) % 17) / 17  # soft banding noise, like a dithered wallpaper
            cv.rows[y][x] = (clamp(base[0] + wob), clamp(base[1] + wob), clamp(base[2] + wob / 2))
    cv.rect(0, 0, w, 16, (40, 44, 52))
    cv.text(8, 4, 9, (235, 235, 235), rng)
    cell = 56
    for gy in range(3):
        for gx in range(w // cell):
            x, y = 12 + gx * cell, 30 + gy * 62
            col = (rng.randrange(60, 230), rng.randrange(60, 230), rng.randrange(60, 230))
            cv.rect(x, y, 44, 44, col)
            cv.rect(x + 4, y + 4, 36, 18, (255, 255, 255))
            cv.text(x, y + 50, 6, (30, 30, 30), rng)
    return cv


def scene_card(w: int, h: int, rng: random.Random) -> Canvas:
    """Test-app still card: flat background, colour bars, a ramp, a checker block, a few text lines."""
    cv = Canvas(w, h, (16, 16, 24))
    bars = [(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0), (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0)]
    for i, col in enumerate(bars):
        cv.rect(i * (w // 8), 24, w // 8, 50, col)
    for x in range(w):
        v = x * 255 // (w - 1)
        cv.rect(x, 84, 1, 24, (v, v, v))
    for cy in range(8):
        for cx in range(8):
            if (cx + cy) % 2:
                cv.rect(16 + cx * 8, 120 + cy * 8, 8, 8, (255, 255, 255))
    for line in range(4):
        cv.text(110, 124 + line * 14, 18, (230, 230, 80), rng, 1)
    cv.text(8, 6, 14, (200, 200, 200), rng, 2)
    return cv


def scene_menu(w: int, h: int, rng: random.Random) -> Canvas:
    """A settings menu: white page, header band, rows of text, buttons, list separators."""
    cv = Canvas(w, h, (244, 244, 244))
    cv.rect(0, 0, w, 28, (0, 140, 200))
    cv.text(10, 10, 12, (255, 255, 255), rng, 1)
    for row in range(8):
        y = 38 + row * 24
        cv.rect(0, y + 21, w, 1, (200, 200, 200))
        cv.text(12, y + 4, rng.randrange(8, 24), (20, 20, 20), rng, 1)
        cv.rect(w - 60, y + 2, 48, 16, (0, 160, 90) if row % 2 else (220, 220, 220))
    return cv


def scene_game(w: int, h: int, rng: random.Random) -> Canvas:
    """A game-like picture (a stand-in only): dithered sky, 16x16 textured tiles, sprites with shading, noise."""
    cv = Canvas(w, h, (0, 0, 0))
    bayer = [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]
    for y in range(h):
        for x in range(w):
            t = y / h * 255 + (bayer[y % 4][x % 4] - 7.5) * 2.5
            cv.rows[y][x] = (clamp(70 + t * 0.4), clamp(120 + t * 0.5), clamp(200 - t * 0.2))
    for ty in range(h // 16 - 5, h // 16):
        for tx in range(w // 16):
            base = (rng.randrange(60, 140), rng.randrange(90, 170), rng.randrange(30, 90))
            for y in range(16):
                for x in range(16):
                    n = rng.randrange(-14, 15)
                    cv.put(tx * 16 + x, ty * 16 + y, (clamp(base[0] + n), clamp(base[1] + n), clamp(base[2] + n)))
    for _ in range(12):
        sx, sy = rng.randrange(0, w - 24), rng.randrange(20, h - 100)
        col = (rng.randrange(50, 255), rng.randrange(50, 255), rng.randrange(50, 255))
        for y in range(24):
            for x in range(24):
                if (x - 12) ** 2 + (y - 12) ** 2 < 130:
                    k = 1.0 - 0.012 * ((x - 8) ** 2 + (y - 8) ** 2) / 4
                    cv.put(sx + x, sy + y, (clamp(col[0] * k), clamp(col[1] * k), clamp(col[2] * k)))
    return cv


def scene_noise(w: int, h: int, rng: random.Random) -> Canvas:
    """Worst case: a smooth image under sensor-like noise (a camera or a pre-rendered movie frame)."""
    cv = Canvas(w, h, (0, 0, 0))
    for y in range(h):
        for x in range(w):
            r = 128 + 100 * ((x / w) - 0.5) + rng.gauss(0, 9)
            g = 128 + 100 * ((y / h) - 0.5) + rng.gauss(0, 9)
            b = 128 + 60 * (((x + y) % 97) / 97 - 0.5) + rng.gauss(0, 9)
            cv.rows[y][x] = (clamp(r), clamp(g), clamp(b))
    return cv


SCENES: dict[str, Callable[[int, int, random.Random], Canvas]] = {
    "home": scene_home,
    "card": scene_card,
    "menu": scene_menu,
    "game": scene_game,
    "noise": scene_noise,
}
UI_SCENES = ("home", "card", "menu")


def pack(pixels: list[Pixel], bpp: int) -> bytes:
    """24-bit: B, G, R bytes. 16-bit: little-endian RGB565 (the low bits of each 8-bit channel are dropped)."""
    if bpp == 3:
        return b"".join(bytes((b, g, r)) for r, g, b in pixels)
    return b"".join(struct.pack("<H", ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)) for r, g, b in pixels)


# ---------------------------------------------------------------- codec A: QOI-style

# 24-bit is QOI's own RGB form (no alpha). 16-bit applies the same ideas to RGB565 channels (5, 6, 5 bits).
# Tags (both forms): 00iiiiii index; 01drdgdb small diff; 10gggggg luma (+ one byte); 110rrrrr run of 1..62 (0xC0..0xFD);
# 11111110 raw pixel follows (0xFF is unused). Same op set as QOI, bits differ for 565; tools/gen_lossless_vectors.py and
# rosalina-mcp/src/core/lossless.c are the twins.


def _qoi_hash(px: tuple[int, ...]) -> int:
    return (px[0] * 3 + px[1] * 5 + px[2] * 7) & 63


def qoi_encode(data: bytes, bpp: int) -> bytes:
    """Encode one strip. 24-bit uses QOI's exact opcodes (RGB only, run up to 62); 16-bit uses the 565 variant."""
    out = bytearray()
    index: list[tuple[int, ...]] = [(0, 0, 0)] * 64
    prev: tuple[int, ...] = (0, 0, 0)
    run = 0
    count = len(data) // bpp
    for i in range(count):
        if bpp == 3:
            px: tuple[int, ...] = (data[i * 3 + 2], data[i * 3 + 1], data[i * 3])  # r, g, b
        else:
            v = data[i * 2] | (data[i * 2 + 1] << 8)
            px = ((v >> 11) & 31, (v >> 5) & 63, v & 31)
        if px == prev:
            run += 1
            if run == 62 or i == count - 1:
                out.append(0xC0 | (run - 1))
                run = 0
            continue
        if run:
            out.append(0xC0 | (run - 1))
            run = 0
        h = _qoi_hash(px)
        if index[h] == px:
            out.append(h)
        else:
            index[h] = px
            dr, dg, db = px[0] - prev[0], px[1] - prev[1], px[2] - prev[2]
            if bpp == 3:  # QOI wraps byte differences
                dr, dg, db = ((dr + 128) & 255) - 128, ((dg + 128) & 255) - 128, ((db + 128) & 255) - 128
            if -2 <= dr <= 1 and -2 <= dg <= 1 and -2 <= db <= 1:
                out.append(0x40 | (dr + 2) << 4 | (dg + 2) << 2 | (db + 2))
            elif -32 <= dg <= 31 and -8 <= dr - dg <= 7 and -8 <= db - dg <= 7:
                out.append(0x80 | (dg + 32))
                out.append((dr - dg + 8) << 4 | (db - dg + 8))
            elif bpp == 3:
                out.append(0xFE)
                out += bytes(px)
            else:
                out.append(0xFE)
                out += data[i * 2 : i * 2 + 2]
        prev = px
    return bytes(out)


def qoi_decode(blob: bytes, bpp: int, count: int) -> bytes:
    """Pure-Python decode of one strip (the server has no numpy)."""
    out = bytearray()
    index: list[tuple[int, ...]] = [(0, 0, 0)] * 64
    prev: tuple[int, ...] = (0, 0, 0)
    pos = 0
    made = 0
    n = len(blob)
    mask = 255 if bpp == 3 else None
    while made < count and pos < n:
        b = blob[pos]
        pos += 1
        if b >= 0xC0 and b != 0xFE:
            run = (b & 0x3F) + 1
            out += _emit(prev, bpp) * run
            made += run
            continue
        if b == 0xFE:
            if bpp == 3:
                px = (blob[pos], blob[pos + 1], blob[pos + 2])
                pos += 3
            else:
                v = blob[pos] | (blob[pos + 1] << 8)
                pos += 2
                px = ((v >> 11) & 31, (v >> 5) & 63, v & 31)
        elif b < 0x40:
            px = index[b]
        elif b < 0x80:
            px = (prev[0] + ((b >> 4) & 3) - 2, prev[1] + ((b >> 2) & 3) - 2, prev[2] + (b & 3) - 2)
        else:
            dg = (b & 0x3F) - 32
            b2 = blob[pos]
            pos += 1
            px = (prev[0] + dg + (b2 >> 4) - 8, prev[1] + dg, prev[2] + dg + (b2 & 15) - 8)
        if mask is not None:
            px = (px[0] & 255, px[1] & 255, px[2] & 255)
        else:
            px = (px[0] & 31, px[1] & 63, px[2] & 31)
        index[_qoi_hash(px)] = px
        out += _emit(px, bpp)
        prev = px
        made += 1
    return bytes(out)


def _emit(px: tuple[int, ...], bpp: int) -> bytes:
    if bpp == 3:
        return bytes((px[2], px[1], px[0]))
    return struct.pack("<H", (px[0] << 11) | (px[1] << 5) | px[2])


# ---------------------------------------------------------------- codec B: deflate, run matches, fixed Huffman


class BitWriter:
    """LSB-first bit packer, as deflate wants (Huffman codes are sent most significant bit first)."""

    def __init__(self) -> None:
        self.out = bytearray()
        self.acc = 0
        self.nbits = 0

    def bits(self, value: int, count: int) -> None:
        self.acc |= value << self.nbits
        self.nbits += count
        while self.nbits >= 8:
            self.out.append(self.acc & 255)
            self.acc >>= 8
            self.nbits -= 8

    def huff(self, code: int, length: int) -> None:
        rev = int(format(code, f"0{length}b")[::-1], 2)
        self.bits(rev, length)

    def finish(self) -> bytes:
        if self.nbits:
            self.out.append(self.acc & 255)
        return bytes(self.out)


_LEN_BASE = [3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258]
_LEN_EXTRA = [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0]


def _fixed_symbol(bw: BitWriter, sym: int) -> None:
    if sym < 144:
        bw.huff(0x30 + sym, 8)
    elif sym < 256:
        bw.huff(0x190 + sym - 144, 9)
    elif sym < 280:
        bw.huff(sym - 256, 7)
    else:
        bw.huff(0xC0 + sym - 280, 8)


def rle_deflate(data: bytes, dist: int) -> bytes:
    """One final fixed-Huffman block. A match is taken only against the byte `dist` back (dist 1: byte runs)."""
    bw = BitWriter()
    bw.bits(1, 1)  # BFINAL
    bw.bits(1, 2)  # BTYPE 01: fixed codes
    n = len(data)
    i = 0
    while i < n:
        run = 0
        if i >= dist:
            while i + run < n and run < 258 and data[i + run] == data[i + run - dist]:
                run += 1
        if run >= 3:
            k = max(j for j, base in enumerate(_LEN_BASE) if base <= run)
            _fixed_symbol(bw, 257 + k)
            bw.bits(run - _LEN_BASE[k], _LEN_EXTRA[k])
            bw.huff(dist - 1, 5)  # distance codes 0 to 3 are distances 1 to 4, no extra bits
            i += run
        else:
            _fixed_symbol(bw, data[i])
            i += 1
    _fixed_symbol(bw, 256)
    return bw.finish()


def rle_inflate(blob: bytes) -> bytes:
    return zlib.decompress(blob, -15)


def zrle_deflate(data: bytes) -> bytes:
    """Model of C: zlib's Z_RLE (dynamic Huffman tables when they pay, else fixed), one stream a strip."""
    co = zlib.compressobj(9, zlib.DEFLATED, -15, 9, zlib.Z_RLE)
    return co.compress(data) + co.flush()


# ---------------------------------------------------------------- strips, tags, timing


@dataclass
class Codec:
    name: str
    encode: Callable[[bytes, int], bytes]
    decode: Callable[[bytes, int, int], bytes]  # (blob, bpp, pixel count) -> strip bytes


CODECS = [
    Codec("A", qoi_encode, qoi_decode),
    Codec("B1", lambda d, bpp: rle_deflate(d, 1), lambda b, bpp, n: rle_inflate(b)),
    Codec("B2", lambda d, bpp: rle_deflate(d, bpp), lambda b, bpp, n: rle_inflate(b)),
    Codec("C", lambda d, bpp: zrle_deflate(d), lambda b, bpp, n: rle_inflate(b)),
]


@dataclass
class Result:
    size: int  # bytes on the wire: per strip, tag + body (+ a 2-byte length for a coded strip)
    decode_s: float  # best-of-repeat Mac decode time
    strips_raw: int
    strips: int


def run_codec(codec: Codec, native: bytes, width: int, height: int, bpp: int, repeat: int) -> Result:
    strip_bytes = STRIP_LINES * height * bpp
    chunks = [native[o : o + strip_bytes] for o in range(0, len(native), strip_bytes)]
    wire: list[tuple[bytes, bytes, int]] = []  # (tag, body, strip pixel count)
    raw_strips = 0
    for chunk in chunks:
        body = codec.encode(chunk, bpp)
        if len(body) + 2 >= len(chunk):
            wire.append((b"\x00", chunk, len(chunk) // bpp))
            raw_strips += 1
        else:
            wire.append((b"\x01", body, len(chunk) // bpp))
    best = float("inf")
    for _ in range(repeat):
        t0 = time.perf_counter()
        pieces = [
            body if tag == b"\x00" else codec.decode(body, bpp, count) for tag, body, count in wire
        ]
        result = b"".join(pieces)
        best = min(best, time.perf_counter() - t0)
    if result != native:
        raise AssertionError(f"{codec.name}: round trip differs ({width}x{height}, bpp {bpp})")
    size = sum(1 + (0 if tag == b"\x00" else 2) + len(body) for tag, body, _ in wire)
    return Result(size, best, raw_strips, len(wire))


def encode_estimate_s(codec: str, native_len: int, bpp: int) -> float:
    unit, cycles = ENC_CYCLES[codec]
    units = native_len // bpp if unit == "pixel" else native_len
    return units * cycles / CPU_HZ


# ---------------------------------------------------------------- report


def fmt_kb(n: float) -> str:
    return f"{n / 1024:.1f}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repeat", type=int, default=3, help="decode timing: best of N")
    ap.add_argument("--seed", type=int, default=20261119)
    args = ap.parse_args()

    # rows[(scene, bpp)] = {codec: [size, decode_s, enc_s]} summed over both screens
    table: dict[tuple[str, int], dict[str, list[float]]] = {}
    raw_total: dict[tuple[str, int], int] = {}
    raw_strip_note: dict[tuple[str, int], dict[str, int]] = {}
    for scene, make in SCENES.items():
        for bpp in (2, 3):
            cell: dict[str, list[float]] = {c.name: [0.0, 0.0, 0.0] for c in CODECS}
            rawsum = 0
            notes = {c.name: 0 for c in CODECS}
            for sname, (w, h) in SCREENS.items():
                rng = random.Random(f"{args.seed}-{scene}-{sname}")
                native = pack(make(w, h, rng).native(), bpp)
                rawsum += len(native)
                for codec in CODECS:
                    res = run_codec(codec, native, w, h, bpp, args.repeat)
                    cell[codec.name][0] += res.size
                    cell[codec.name][1] += res.decode_s
                    cell[codec.name][2] += encode_estimate_s(codec.name, len(native), bpp)
                    notes[codec.name] += res.strips_raw
            table[(scene, bpp)] = cell
            raw_total[(scene, bpp)] = rawsum
            raw_strip_note[(scene, bpp)] = notes

    print("# Lossless pre-gate numbers (generated by tools/lossless_pregate.py)\n")
    print("Both screens together (top 400x240 plus bottom 320x240). Sizes in KB (1024 B); ratio = coded / raw.\n")
    for bpp, label in ((2, "16-bit RGB565"), (3, "24-bit BGR")):
        print(f"## Sizes and times, {label}\n")
        print("| Scene | Raw KB | " + " | ".join(f"{c.name} KB (ratio)" for c in CODECS) + " | Mac decode ms " + "/".join(c.name for c in CODECS) + " | Console encode ms (est.) " + "/".join(c.name for c in CODECS) + " |")
        print("|" + "---|" * (3 + 2 + len(CODECS) - 1))
        for scene in SCENES:
            cell = table[(scene, bpp)]
            raw = raw_total[(scene, bpp)]
            sizes = " | ".join(f"{fmt_kb(cell[c.name][0])} ({cell[c.name][0] / raw:.2f})" for c in CODECS)
            dec = "/".join(f"{cell[c.name][1] * 1000:.0f}" for c in CODECS)
            enc = "/".join(f"{cell[c.name][2] * 1000:.0f}" for c in CODECS)
            print(f"| {scene} | {fmt_kb(raw)} | {sizes} | {dec} | {enc} |")
        print()

    print("## End to end (send + encode estimate + Mac decode), both screens, seconds\n")
    verdicts: dict[tuple[str, int, str], float] = {}
    for bpp, label in ((2, "16-bit"), (3, "24-bit")):
        for rate_name, rate in RATES.items():
            print(f"### {label} at {rate_name}\n")
            print("| Scene | Raw | " + " | ".join(c.name for c in CODECS) + " | Best |")
            print("|" + "---|" * (3 + len(CODECS)))
            for scene in SCENES:
                cell = table[(scene, bpp)]
                raw_t = raw_total[(scene, bpp)] / rate
                times = {c.name: cell[c.name][0] / rate + cell[c.name][2] + cell[c.name][1] for c in CODECS}
                for name, t in times.items():
                    verdicts[(scene, bpp, f"{rate_name}/{name}")] = t
                verdicts[(scene, bpp, f"{rate_name}/raw")] = raw_t
                best = min(times, key=times.get)
                cells = " | ".join(f"{times[c.name]:.2f}" for c in CODECS)
                print(f"| {scene} | {raw_t:.2f} | {cells} | {best} ({times[best] / raw_t:.2f}x raw) |")
            print()

    # The rule, at 0.55 MB/s, summed over a scene set and both depths (16- and 24-bit shots weigh equally).
    def total(scenes: tuple[str, ...], key: str) -> float:
        return sum(verdicts[(s, bpp, f"0.55 MB/s/{key}")] for s in scenes for bpp in (2, 3))

    print("## The rule: least time end to end at 0.55 MB/s among codecs of at most 4 KB; dropped if none is 25 % under raw\n")
    sets = {"all five scenes": tuple(SCENES), "UI scenes (home, card, menu)": UI_SCENES, "game and noise": ("game", "noise")}
    print("| Scene set | Raw s | " + " | ".join(f"{c.name} s (x raw)" for c in CODECS) + " | Pick |")
    print("|" + "---|" * (3 + len(CODECS)))
    picks: dict[str, str] = {}
    for label, scenes in sets.items():
        raw_t = total(scenes, "raw")
        times = {c.name: total(scenes, c.name) for c in CODECS if CODE_BYTES[c.name] <= CODE_LIMIT}
        best = min(times, key=times.get)
        ok = times[best] <= BEAT_RAW * raw_t
        picks[label] = best if ok else "dropped"
        cells = " | ".join(f"{times[c.name]:.2f} ({times[c.name] / raw_t:.2f})" for c in CODECS)
        print(f"| {label} | {raw_t:.2f} | {cells} | {picks[label]} |")
    print()
    print("Strips stored raw (tag 0) per scene, 16-bit / 24-bit, summed over both screens and codecs listed in order "
          + "/".join(c.name for c in CODECS) + ":\n")
    for scene in SCENES:
        print(f"- {scene}: " + "; ".join(
            "/".join(str(raw_strip_note[(scene, bpp)][c.name]) for c in CODECS) for bpp in (2, 3)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
