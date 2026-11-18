#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Mac driver for the screenshot rows of sitting H1a (PLAN section 14): H1a-2, H1a-3, H1a-4, H1a-7, H1a-8, H1a-10.

  rosalina_shots.py shots N [--gap-ms G] [--screens both|top|bottom] [--out DIR]
                                      N raw shots over the link; one line per shot, then median / p90 / max, failures,
                                      strip count and the still-screen check (all hashes equal). PNGs go to --out.
  rosalina_shots.py status            the STATUS fields
  rosalina_shots.py compare A B       pixel-equal, or the count and box of differing pixels (PNG or 24-bit BMP)

The host and the key come from the project's own config readers and are never printed. Run with the project's venv.
"""

from __future__ import annotations

import argparse
import hashlib
import statistics
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threeds_mcp.config import state_dir  # noqa: E402
from threeds_mcp.link import client as link_client  # noqa: E402
from threeds_mcp.link import frames  # noqa: E402
from threeds_mcp.screens.image import ImageError, Pixels, decode_png, encode_png  # noqa: E402

MEDIAN_LIMIT_MS = 700
SCREEN_BITS = {"both": frames.SCREEN_TOP | frames.SCREEN_BOTTOM, "top": frames.SCREEN_TOP, "bottom": frames.SCREEN_BOTTOM}
Connect = Callable[[], "link_client.LinkClient"]


@dataclass
class ShotRow:
    """One shot: wall time, the bytes, the headers and the picture hashes; ``error`` is set when it failed."""

    index: int
    ms: float
    error: str = ""
    total_bytes: int = 0
    authenticated: bool = False
    late_torn: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    hashes: dict[str, str] = field(default_factory=dict)
    strip: bool = False


def _describe(header: frames.ImageHeader) -> str:
    names = ((frames.IMAGE_FLAG_TORN, "torn"), (frames.IMAGE_FLAG_3D, "3d"), (frames.IMAGE_FLAG_HALF, "half"),
             (frames.IMAGE_FLAG_STRIP, "strip"), (frames.IMAGE_FLAG_SPLIT, "split"))
    flags = "+".join(n for bit, n in names if header.flags & bit) or "-"
    return f"{header.pixels}x{header.lines} stride={header.stride} fmt={header.fmt} flags={flags}"


def default_connect() -> Connect:
    """A factory of link clients for the stored target; exits with a message when nothing is paired."""
    target = link_client.default_link_target()
    if target is None:
        raise SystemExit("no link key is stored; pair the console first")
    return lambda: link_client.LinkClient(target.host, target.port, target.key)


def one_shot(connect: Connect, index: int, wanted: int, out: Path | None) -> ShotRow:
    """Take one shot on a fresh connection; a link error becomes ``error`` on the row."""
    start = time.perf_counter()
    try:
        with connect() as link:
            shot = link.shot(wanted)
    except link_client.LinkError as exc:
        return ShotRow(index, (time.perf_counter() - start) * 1000, error=f"{type(exc).__name__}: {exc}")
    ms = (time.perf_counter() - start) * 1000
    row = ShotRow(index, ms, total_bytes=shot.total_bytes, authenticated=shot.authenticated, late_torn=shot.late_torn)
    for name, pixels in shot.pixels.items():
        row.hashes[name] = hashlib.sha256(pixels.rgb).hexdigest()
        row.headers[name] = _describe(shot.headers[name])
        if out is not None:
            (out / f"shot{index:03d}_{name}.png").write_bytes(encode_png(pixels))
    row.strip = any(h.flags & frames.IMAGE_FLAG_STRIP for h in shot.headers.values())
    return row


def run_shots(connect: Connect, count: int, gap_ms: int, screens: str, out: Path | None) -> list[ShotRow]:
    """``count`` shots, ``gap_ms`` apart (0: back to back), printing one line each."""
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
    rows: list[ShotRow] = []
    for index in range(count):
        row = one_shot(connect, index, SCREEN_BITS[screens], out)
        rows.append(row)
        if row.error:
            print(f"shot {index:3d} {row.ms:7.1f} ms FAILED {row.error}")
        else:
            heads = "; ".join(f"{n}: {h} sha={row.hashes[n][:12]}" for n, h in row.headers.items())
            print(f"shot {index:3d} {row.ms:7.1f} ms bytes={row.total_bytes} auth={row.authenticated} "
                  f"late_torn={row.late_torn} | {heads}")
        if gap_ms and index + 1 < count:
            time.sleep(gap_ms / 1000)
    return rows


def summarize(rows: list[ShotRow]) -> int:
    """Print the statistics and the PASS / FAIL / RECORDED lines; return the exit code (1 on a FAIL)."""
    good = [r for r in rows if not r.error]
    failed = len(rows) - len(good)
    strips = sum(r.strip for r in good)
    times = sorted(r.ms for r in good)
    if times:
        median = statistics.median(times)
        p90 = times[min(len(times) - 1, int(0.9 * len(times)))]
        print(f"ms median={median:.1f} p90={p90:.1f} max={times[-1]:.1f}; failed={failed} strip={strips}")
    else:
        median = float("inf")
        print(f"no shot succeeded; failed={failed}")
    sets = {tuple(sorted(r.hashes.items())) for r in good}
    still = len(good) > 0 and len(sets) == 1
    print(f"all hashes equal: {still}")
    ok = bool(good) and median <= MEDIAN_LIMIT_MS and failed == 0 and strips == 0
    print(f"{'PASS' if ok else 'FAIL'} H1a-2 median<={MEDIAN_LIMIT_MS} ms, no failed shot, no strip at HOME "
          f"(n={len(rows)}; strip counts only at HOME)")
    print(f"{'PASS' if still else 'FAIL'} H1a-3 still screen: every shot byte-equal (only meaningful on a still screen)")
    print("RECORDED H1a-7/H1a-8/H1a-10: the lines above; judge the menu-open and debug-switch shots by eye in the PNGs")
    return 0 if ok else 1


def cmd_status(connect: Connect) -> int:
    """Print the STATUS fields; the key and the address are not among them."""
    try:
        with connect() as link:
            info = link.status_info()
    except link_client.LinkError as exc:
        print(f"FAIL status: {type(exc).__name__}: {exc}")
        return 1
    for name, value in vars(info).items():
        print(f"{name} = {value}")
    print(f"RECORDED H1a-8/H1a-10: free_system={info.free_system} free_base={info.free_base} "
          f"free_application={info.free_application} last_error={info.last_error}")
    return 0


# ------------------------------------------------------------------------------------------------------ compare
def read_bmp(data: bytes) -> Pixels:
    """Decode an uncompressed 24- or 32-bit BMP (bottom-up or top-down) to RGB."""
    if data[:2] != b"BM" or len(data) < 54:
        raise ImageError("not a BMP")
    offset, = struct.unpack_from("<I", data, 10)
    width, height, _planes, bpp, compression = struct.unpack_from("<iiHHI", data, 18)
    if bpp not in (24, 32) or compression not in (0, 3):
        raise ImageError(f"BMP {bpp} bit, compression {compression} is not supported (24 or 32 bit, uncompressed)")
    top_down = height < 0
    height = abs(height)
    step = bpp // 8
    stride = (width * step + 3) & ~3
    if len(data) < offset + stride * height:
        raise ImageError("truncated BMP")
    rgb = bytearray()
    for row in range(height):
        y = row if top_down else height - 1 - row
        line = data[offset + y * stride : offset + y * stride + width * step]
        for x in range(width):
            blue, green, red = line[x * step : x * step + 3]
            rgb += bytes((red, green, blue))
    return Pixels(width, height, bytes(rgb))


def load_picture(path: Path) -> Pixels:
    """A PNG written by this project or a BMP from the stock screenshot."""
    data = path.read_bytes()
    return read_bmp(data) if data[:2] == b"BM" else decode_png(data)


def diff_pixels(a: Pixels, b: Pixels) -> tuple[int, tuple[int, int, int, int] | None]:
    """Count of differing pixels and their box (x0, y0, x1, y1); sizes must match."""
    count, x0, y0, x1, y1 = 0, a.width, a.height, -1, -1
    for y in range(a.height):
        ra, rb = a.rgb[y * a.width * 3 : (y + 1) * a.width * 3], b.rgb[y * a.width * 3 : (y + 1) * a.width * 3]
        if ra == rb:
            continue
        for x in range(a.width):
            if ra[x * 3 : x * 3 + 3] != rb[x * 3 : x * 3 + 3]:
                count += 1
                x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
    return count, (x0, y0, x1, y1) if count else None


def cmd_compare(path_a: Path, path_b: Path) -> int:
    """H1a-4: pixel-equal or the difference."""
    try:
        a, b = load_picture(path_a), load_picture(path_b)
    except (ImageError, OSError) as exc:
        print(f"FAIL H1a-4 cannot read a picture: {exc}")
        return 1
    if (a.width, a.height) != (b.width, b.height):
        print(f"FAIL H1a-4 sizes differ: {a.width}x{a.height} vs {b.width}x{b.height}")
        return 1
    count, box = diff_pixels(a, b)
    if count == 0:
        print(f"PASS H1a-4 pixel-equal ({a.width}x{a.height})")
        return 0
    print(f"FAIL H1a-4 {count} of {a.width * a.height} pixels differ, box x {box[0]}..{box[2]} y {box[1]}..{box[3]}")
    return 1


def main(argv: list[str] | None = None, connect: Connect | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    shots = sub.add_parser("shots")
    shots.add_argument("count", type=int)
    shots.add_argument("--gap-ms", type=int, default=0)
    shots.add_argument("--screens", choices=tuple(SCREEN_BITS), default="both")
    shots.add_argument("--out", type=Path, default=None)
    sub.add_parser("status")
    comp = sub.add_parser("compare")
    comp.add_argument("a", type=Path)
    comp.add_argument("b", type=Path)
    args = parser.parse_args(argv)
    if args.command == "compare":
        return cmd_compare(args.a, args.b)
    connect = connect or default_connect()
    if args.command == "status":
        return cmd_status(connect)
    if args.count < 1:
        parser.error("N must be at least 1")
    out = args.out or state_dir() / "rosalina-shots" / datetime.now().strftime("%Y%m%d-%H%M%S")
    print(f"pictures: {out}")
    return summarize(run_shots(connect, args.count, args.gap_ms, args.screens, out))


if __name__ == "__main__":
    sys.exit(main())
