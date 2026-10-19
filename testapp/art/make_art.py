#!/usr/bin/env python3
"""Generate the 0MCPTEST icon (48x48), banner (256x128) and banner tone (WAV).

Original abstract art, standard library only. Run from testapp/:
    python3 art/make_art.py
Writes icon.png, banner.png, banner.wav next to the Makefile.
"""
import math
import struct
import sys
import zlib

FONT = {  # 5x7 blocky glyphs
    "M": ["10001", "11011", "10101", "10101", "10001", "10001", "10001"],
    "C": ["01110", "10001", "10000", "10000", "10000", "10001", "01110"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    " ": ["00000"] * 7,
}
BG = (16, 24, 48)
FG = (120, 220, 255)
ACC = (255, 190, 60)
GRID = (28, 40, 78)


def canvas(w, h):
    px = [[BG] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            if x % 8 == 0 or y % 8 == 0:
                px[y][x] = GRID
    return px


def text(px, s, x0, y0, scale, colour, gap):
    x = x0
    for ch in s:
        glyph = FONT[ch]
        for gy, row in enumerate(glyph):
            for gx, bit in enumerate(row):
                if bit == "1":
                    for dy in range(scale):
                        for dx in range(scale):
                            px[y0 + gy * scale + dy][x + gx * scale + dx] = colour
        x += 5 * scale + gap


def rect(px, x0, y0, x1, y1, colour):
    for y in range(y0, y1):
        for x in range(x0, x1):
            px[y][x] = colour


def write_png(path, px):
    h, w = len(px), len(px[0])
    raw = b"".join(b"\x00" + bytes(c for p in row for c in p) for row in px)

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    out = b"\x89PNG\r\n\x1a\n"
    out += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    out += chunk(b"IDAT", zlib.compress(raw, 9))
    out += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(out)


def icon():
    px = canvas(48, 48)
    text(px, "MCP", 3, 8, 2, FG, 2)      # width 3*10 + 2*2 = 34
    rect(px, 3, 28, 45, 31, ACC)
    text(px, "TEST", 3, 34, 1, ACC, 2)   # width 4*5 + 3*2 = 26
    return px


def banner():
    px = canvas(256, 128)
    text(px, "MCP TEST", 8, 30, 4, FG, 4)  # 8*20 + 7*4 = 188
    rect(px, 8, 76, 248, 84, ACC)
    rect(px, 8, 92, 128, 96, FG)
    return px


def tone(path):
    rate, secs, freq = 22050, 0.25, 660.0
    n = int(rate * secs)
    data = b""
    for i in range(n):
        env = min(1.0, i / 400.0, (n - i) / 2000.0)
        data += struct.pack("<h", int(9000 * env * math.sin(2 * math.pi * freq * i / rate)))
    hdr = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    hdr += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(data))
    with open(path, "wb") as f:
        f.write(hdr + data)


def main():
    write_png("icon.png", icon())
    write_png("banner.png", banner())
    tone("banner.wav")
    return 0


if __name__ == "__main__":
    sys.exit(main())
