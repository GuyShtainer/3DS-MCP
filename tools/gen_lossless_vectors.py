#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writes the host fixtures of the lossless screenshot format (S2-1, PLAN 5.2) from the Python model.

  rosalina-mcp/host/lossless_vectors.bin   the model's wire bytes of the pre-gate's synthetic screens (both screens, both
                                           depths); the C test decodes each with its own reference decoder, runs the result
                                           through the console's encoder and compares with these bytes
  rosalina-mcp/host/lossless_scenes.sha    one line per stored screen (committed): screen bpp lines name wire-length sha256-of-wire;
                                           the generator verifies it on every run, and the C test checks every record it loads against it
  rosalina-mcp/host/lossless_vectors.txt   one line per generated case: name bpp lines mode seed wire-length sha256-of-wire;
                                           the C test builds the same pixels with the generator below (xorshift32)

The wire format of a screen: per strip of 16 stored lines, tag 0 + pixels (when coded + 2 is not smaller) or tag 1 + u16 LE
length + coded body. Standard library only. Default: writes the .bin and VERIFIES the committed .sha and .txt (exit 1 on drift); the one argument,
--write-sums, rewrites those two on purpose. The .bin is git-ignored (895 KB, reproducible): run
python3 -I tools/gen_lossless_vectors.py before any host test that needs it (rosalina-mcp/build.sh does it before shipping the
tree to the PC; the lane scripts do too).
"""
from __future__ import annotations

import hashlib
import os
import random
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lossless_pregate as lp  # noqa: E402

HOST = Path(__file__).resolve().parent.parent / "rosalina-mcp" / "host"
SEED = 20261120
SCENES = ("home", "card", "menu", "game")  # noise is the xorshift cases below (a stored noise screen would be a raw copy)
# (name, bpp, lines, mode, seed): mode 0 flat, 1 noise, 2 gradient, 3 palette, 4 mixed strips (strip index % 4 picks 0..3)
CASES = [
    ("flat24", 3, 400, 0, 11), ("flat16", 2, 320, 0, 12),
    ("noise24", 3, 320, 1, 13), ("noise16", 2, 400, 1, 14),
    ("grad24", 3, 400, 2, 15), ("grad16", 2, 320, 2, 16),
    ("pal24", 3, 320, 3, 17), ("pal16", 2, 400, 3, 18),
    ("mix24", 3, 400, 4, 19), ("mix16", 2, 320, 4, 20), ("mix24b", 3, 320, 4, 21), ("mix16b", 2, 400, 4, 22),
    ("short24", 3, 8, 4, 23), ("short16", 2, 24, 4, 24),
]


def wire(native: bytes, bpp: int) -> bytes:
    """The model's wire for one screen: the strip rule of lossless_pregate.run_codec."""
    strip = lp.STRIP_LINES * 240 * bpp
    out = bytearray()
    for o in range(0, len(native), strip):
        chunk = native[o : o + strip]
        body = lp.qoi_encode(chunk, bpp)
        if len(body) + 2 >= len(chunk):
            out += b"\x00" + chunk
        else:
            out += b"\x01" + struct.pack("<H", len(body)) + body
    return bytes(out)


class Xs:
    """xorshift32, the same in test_lossless.c."""

    def __init__(self, seed: int) -> None:
        self.s = seed or 1

    def next(self) -> int:
        x = self.s
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        self.s = x
        return x


def gen_pixels(bpp: int, lines: int, mode: int, seed: int) -> bytes:
    """lines x 240 pixels in stored order; mirrors gen_pixel in test_lossless.c."""
    rng = Xs(seed)
    pal = [(rng.next() & 255, rng.next() & 255, rng.next() & 255) for _ in range(8)]
    base = (rng.next() & 255, rng.next() & 255, rng.next() & 255)
    out = bytearray()
    for ln in range(lines):
        for x in range(240):
            m = mode if mode != 4 else (ln // lp.STRIP_LINES) % 4
            if m == 0:
                r, g, b = base
                if rng.next() % 97 == 0:
                    r = (r + 1) & 255
            elif m == 1:
                v = rng.next()
                r, g, b = v & 255, (v >> 8) & 255, (v >> 16) & 255
            elif m == 2:
                r, g, b = (x * 2 + ln) & 255, (x + 3 * ln) & 255, (x * 5 + ln * 7) & 255
                if rng.next() % 13 == 0:
                    b = (b + (rng.next() & 3)) & 255
            else:
                v = rng.next()
                r, g, b = pal[(v >> 3) & 7] if (v & 7) < 5 else pal[0]
            if bpp == 3:
                out += bytes((b, g, r))
            else:
                out += struct.pack("<H", ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3))
    return bytes(out)


def main() -> int:
    write_sums = sys.argv[1:] == ["--write-sums"]
    if len(sys.argv) > 1 and not write_sums:
        print("usage: python3 tools/gen_lossless_vectors.py [--write-sums]   (writes the .bin under rosalina-mcp/host and verifies the "
              "committed .sha and .txt; --write-sums rewrites those two on purpose)", file=sys.stderr)
        return 2
    # the committed sums live next to the .bin; GEN_LOSSLESS_SUMS_DIR points the check at another folder (the Python test only)
    sums_dir = Path(os.environ.get("GEN_LOSSLESS_SUMS_DIR") or HOST)
    blob = bytearray(b"LZV1")
    recs = []
    for scene in SCENES:
        for sname, (w, h) in lp.SCREENS.items():
            for bpp in (3, 2):
                rng = random.Random(f"{SEED}-{scene}-{sname}")
                native = lp.pack(lp.SCENES[scene](w, h, rng).native(), bpp)
                recs.append((0 if sname == "top" else 1, bpp, w, scene, wire(native, bpp), hashlib.sha256(native).hexdigest()))
    blob += struct.pack("<H", len(recs))
    for screen, bpp, lines, scene, wr, _ in recs:
        blob += struct.pack("<BBH8sI", screen, bpp, lines, scene.encode().ljust(8, b"\0"), len(wr)) + wr
    (HOST / "lossless_vectors.bin").write_bytes(bytes(blob))
    sums = ["# generated by tools/gen_lossless_vectors.py: screen bpp lines name wire-bytes sha256(wire), in .bin order"]
    for screen, bpp, lines, scene, wr, _ in recs:
        sums.append(f"{screen} {bpp} {lines} {scene} {len(wr)} {hashlib.sha256(wr).hexdigest()}")
    sha_text = "\n".join(sums) + "\n"
    lines_out = ["# generated by tools/gen_lossless_vectors.py: name bpp lines mode seed wire-bytes sha256(wire)"]
    for name, bpp, lines, mode, seed in CASES:
        w = wire(gen_pixels(bpp, lines, mode, seed), bpp)
        lines_out.append(f"{name} {bpp} {lines} {mode} {seed} {len(w)} {hashlib.sha256(w).hexdigest()}")
    txt_text = "\n".join(lines_out) + "\n"
    drift = []
    for name, text in (("lossless_scenes.sha", sha_text), ("lossless_vectors.txt", txt_text)):
        target = sums_dir / name
        if write_sums:
            target.write_text(text)
        elif not target.exists() or target.read_text() != text:
            drift.append(name)
    for screen, bpp, lines, scene, wr, _ in recs:
        raw = lines * 240 * bpp
        print(f"{scene:5s} screen {screen} bpp {bpp}: {len(wr)} of {raw} ({len(wr) / raw:.3f})", file=sys.stderr)
    print(f"bin {len(blob)} bytes", file=sys.stderr)
    if drift:
        print(f"DRIFT: the generated {' and '.join(drift)} differ from the committed copy in {sums_dir.name}; the generator or its model "
              "changed the fixtures. If that is deliberate, rerun with --write-sums and commit the result.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
