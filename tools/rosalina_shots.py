#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Mac driver for the screenshot rows of sitting H1a (PLAN section 14): H1a-2, H1a-3, H1a-4, H1a-7, H1a-8, H1a-10.

  rosalina_shots.py shots N [--gap-ms G] [--screens both|top|bottom] [--out DIR] [--right-eye] [--timing]
                            [--format raw|jpeg|lossless] [--beside-raw] [--quality 0..3] [--scale 1|2]
                            [--hold-connection] [--levers MASK [--label TEXT]] [--sendtest BYTES] [--burst SPEC]
                                      N raw shots over the link; one line per shot, then median / p90 / max, failures,
                                      strip count and the still-screen check (all hashes equal). PNGs go to --out.
                                      --right-eye asks for the right eye too (mask bit 2): both eyes are essential for 3D.
                                      --timing writes timing.csv (one row per shot, PLAN 5.2's Mac-side columns).
                                      --format jpeg takes the JPEG SHOT (format 1) at --quality (default 3) and --scale (default 1);
                                      every row carries the format, quality, scale and each screen's header length, and with --timing
                                      the console's record of that shot. A TOO_BIG shot is printed as a failure; there is no step-down.
                                      --format lossless takes the lossless SHOT (format 2, capability bit 13; REFUSED-style error on a
                                      console without it). --beside-raw (lossless only) takes a raw shot right after each lossless one
                                      and compares the pixels byte for byte (H1c-16): one line per shot with the wire bytes of each, the
                                      ratio, the round-trip times, and with --timing the console's ENCODE ticks; exit 1 on any mismatch
                                      (a moving screen differs by itself: use a still card or HOME without the clock moving).
                                      --hold-connection takes every shot on one connection (H1c-3: held against new). Set the levers
                                      (--levers) before the held connection opens: an open connection keeps options a lever clears.
                                      --levers sets the send levers (SELFTEST 7, debug builds) before the shots, reads the
                                      console's timing record (SELFTEST 6) after, and appends this run to levers.csv
                                      (shot median, shot rate, the SELFTEST 8 rate beside it: H1c-2's keep rule).
                                      --sendtest sends BYTES of fixed data on a bulk connection (SELFTEST 8), prints the rate.
                                      --burst COUNT[:top|bottom][:half] runs SELFTEST 9 (H1c-5) with a PING and STATUS every second.
  rosalina_shots.py neutral           the neutral step (3 packets 20 ms apart, 50 ms wait), then "now turn input off" (PLAN 4.3)
  rosalina_shots.py keycheck          H1c-13's no-key-held check: two bottom-screen shots 5 s apart, compared
  rosalina_shots.py status            the STATUS fields
  rosalina_shots.py compare A B       pixel-equal, or the count and box of differing pixels (PNG or 24-bit BMP)

The host and the key come from the project's own config readers and are never printed. Run with the project's venv.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import statistics
import struct
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threeds_mcp.config import ir_port, resolve_host, state_dir  # noqa: E402
from threeds_mcp.ir import send_neutral_udp  # noqa: E402
from threeds_mcp.link import client as link_client  # noqa: E402
from threeds_mcp.link import frames  # noqa: E402
from threeds_mcp.link import timing  # noqa: E402
from threeds_mcp.screens.image import ImageError, Pixels, decode_png, encode_png  # noqa: E402

MEDIAN_LIMIT_MS = 700
SCREEN_BITS = {"both": frames.SCREEN_TOP | frames.SCREEN_BOTTOM, "top": frames.SCREEN_TOP, "bottom": frames.SCREEN_BOTTOM}
Connect = Callable[[], "link_client.LinkClient"]
SENDTEST_DEFAULT = 4 * 1024 * 1024
RIGHT_EYE_HINT = ("the top screen was in 3D; this shot has the left eye only; ask again with right_eye=true for both eyes "
                  "(this driver: --right-eye)")
# The console's SELFTEST 6 record (ticks, not ms), decoded; filled on the last good shot's row only (the record holds the last shot).
RECORD_COLUMNS = ("rec_mode", "rec_lever_mask", "rec_screens", "rec_total_ticks", "rec_arena_ticks", "rec_copy_ticks", "rec_convert_ticks",
                  "rec_encode_ticks", "rec_hash_ticks", "rec_send_ticks", "rec_send_calls", "rec_largest_call_bytes", "rec_idle_passes",
                  "rec_slept_ms", "rec_longest_send_ticks", "rec_bytes_sent", "rec_nodelay_code", "rec_sndbuf_code", "rec_ring_n")
TIMING_COLUMNS = ("index", "mask", "bytes", "connect_tcp_ms", "hello_auth_ms", "request_to_header_ms", "body_to_end_ms",
                  "convert_ms", "total_ms", *RECORD_COLUMNS, "format", "quality", "scale", "header_lens", "split_gap_ms", "held_at_take", "error")
LEVERS_COLUMNS = ("label", "mask", "shots_ok", "shots_failed", "shot_median_ms", "shot_bytes", "shot_rate_KBps",
                  "sendtest_bytes", "sendtest_rate_KBps", "record_file")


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
    right_eye_sent: bool = False
    right_eye_may_exist: bool = False
    split_gap_ms: float | None = None  # split shots only
    held_at_take: int | None = None  # not on the SHOT wire: empty until the timing record is read
    record: timing.TimingRecord | None = None  # SELFTEST 6, last good row only
    connect_tcp_ms: float = 0.0
    hello_auth_ms: float = 0.0
    phases: dict[str, float] = field(default_factory=dict)
    fmt: str = "raw"  # "raw", "jpeg" or "lossless"
    quality: int | None = None  # jpeg only
    scale: int = 1
    header_lens: dict[str, int] = field(default_factory=dict)  # each screen's header length (the JPEG bytes, or the raw size)
    payload_sha256: str = ""  # the received DATA bytes, hashed before the decode
    mismatch: bool = False  # --beside-raw: the lossless pixels differ from the raw shot taken right after, or that shot failed


@dataclass(frozen=True)
class ShotOptions:
    """What kind of SHOT to ask: raw, or JPEG at a quality and scale."""

    fmt: str = "raw"
    quality: int = 3
    scale: int = 1

    def kwargs(self) -> dict[str, int]:
        if self.fmt == "lossless":
            return {"fmt": 2}
        return {"fmt": 1, "quality": self.quality, "scale": self.scale} if self.fmt == "jpeg" else {}


def _describe(header: frames.ImageHeader) -> str:
    names = ((frames.IMAGE_FLAG_TORN, "torn"), (frames.IMAGE_FLAG_3D, "3d"), (frames.IMAGE_FLAG_HALF, "half"),
             (frames.IMAGE_FLAG_STRIP, "strip"), (frames.IMAGE_FLAG_SPLIT, "split"))
    flags = "+".join(n for bit, n in names if header.flags & bit) or "-"
    return f"{header.pixels}x{header.lines} stride={header.stride} fmt={header.fmt} flags={flags}"


def default_connect(role: int = frames.ROLE_CONTROL) -> Connect:
    """A factory of link clients for the stored target; exits with a message when nothing is paired."""
    target = link_client.default_link_target()
    if target is None:
        raise SystemExit("no link key is stored; pair the console first")
    return lambda: link_client.LinkClient(target.host, target.port, target.key, role=role)


class Held:
    """One connection reused for every shot (``--hold-connection``); reopened after a link error."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect
        self.link: link_client.LinkClient | None = None

    def get(self) -> tuple[link_client.LinkClient, bool]:
        """The held link, and whether this call opened it."""
        if self.link is not None:
            return self.link, False
        link = self._connect()
        link.__enter__()
        self.link = link
        return link, True

    def drop(self) -> None:
        link, self.link = self.link, None
        if link is not None:
            link.__exit__(None, None, None)


def _take(connect: Connect, wanted: int, held: Held | None, opts: ShotOptions = ShotOptions()) -> tuple[link_client.ShotResult, float, float]:
    """The shot, with the connect time (TCP, HELLO+AUTH) that belongs to it: zero when a held connection was reused."""
    if held is None:
        with connect() as link:
            tcp, auth = getattr(link, "connect_ms", {}).get("tcp", 0.0), getattr(link, "connect_ms", {}).get("hello_auth", 0.0)
            return link.shot(wanted, **opts.kwargs()), tcp, auth
    link, opened = held.get()
    tcp, auth = (getattr(link, "connect_ms", {}).get("tcp", 0.0), getattr(link, "connect_ms", {}).get("hello_auth", 0.0)) if opened else (0.0, 0.0)
    return link.shot(wanted, **opts.kwargs()), tcp, auth


def one_shot(connect: Connect, index: int, wanted: int, out: Path | None, held: Held | None = None,
             opts: ShotOptions = ShotOptions()) -> ShotRow:
    """Take one shot (on a fresh connection unless ``held``); a link error becomes ``error`` on the row."""
    start = time.perf_counter()
    try:
        shot, tcp, auth = _take(connect, wanted, held, opts)
    except link_client.LinkError as exc:
        if held is not None:
            held.drop()
        name = getattr(exc, "name", "")  # a ConsoleError names its code (TOO_BIG, BUSY ...)
        return ShotRow(index, (time.perf_counter() - start) * 1000, error=f"{type(exc).__name__}: {name or exc}",
                       fmt=opts.fmt, quality=opts.quality if opts.fmt == "jpeg" else None, scale=opts.scale)
    ms = (time.perf_counter() - start) * 1000
    row = ShotRow(index, ms, total_bytes=shot.total_bytes, authenticated=shot.authenticated, late_torn=shot.late_torn,
                  connect_tcp_ms=tcp, hello_auth_ms=auth, phases=dict(getattr(shot, "phases", {})), fmt=opts.fmt,
                  quality=opts.quality if opts.fmt == "jpeg" else None, scale=opts.scale,
                  payload_sha256=getattr(shot, "payload_sha256", ""))
    for name, pixels in shot.pixels.items():
        row.hashes[name] = hashlib.sha256(pixels.rgb).hexdigest()
        row.headers[name] = _describe(shot.headers[name])
        row.header_lens[name] = shot.headers[name].length
        if out is not None:
            (out / f"shot{index:03d}_{name}.png").write_bytes(encode_png(pixels))
    row.strip = any(h.flags & frames.IMAGE_FLAG_STRIP for h in shot.headers.values())
    row.right_eye_sent = "top_right" in shot.pixels
    row.split_gap_ms = shot.split_gap_ms
    row.held_at_take = shot.held_at_take
    top = shot.headers.get("top")
    row.right_eye_may_exist = bool(not wanted & frames.SCREEN_RIGHT_EYE and top is not None and top.flags & frames.IMAGE_FLAG_3D)
    return row


def run_shots(connect: Connect, count: int, gap_ms: int, screens: str, out: Path | None, *, right_eye: bool = False,
              hold: bool = False, opts: ShotOptions = ShotOptions(), record_each: bool = False,
              beside_raw: bool = False) -> list[ShotRow]:
    """``count`` shots, ``gap_ms`` apart (0: back to back), printing one line each. ``record_each``: after every good shot read
    the console's SELFTEST 6 record onto its row (JPEG and lossless runs with --timing: the record holds the last shot only, so it is
    read before the raw shot beside). ``beside_raw``: a raw shot after each good lossless one, pixels compared byte for byte."""
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
    wanted = SCREEN_BITS[screens] | (frames.SCREEN_RIGHT_EYE if right_eye and screens != "bottom" else 0)
    held = Held(connect) if hold else None
    rows: list[ShotRow] = []
    try:
        for index in range(count):
            row = one_shot(connect, index, wanted, out, held, opts)
            if record_each and not row.error:
                row.record = fetch_record(connect)
                row.held_at_take = row.record.held_at_take if row.record is not None else row.held_at_take
            rows.append(row)
            if row.error:
                print(f"shot {index:3d} {row.ms:7.1f} ms FAILED {row.error} | {_kind(row)}")
            else:
                heads = "; ".join(f"{n}: {h} sha={row.hashes[n][:12]}" for n, h in row.headers.items())
                hint = f" | {RIGHT_EYE_HINT}" if row.right_eye_may_exist else ""
                lens = " ".join(f"{n}={v}" for n, v in row.header_lens.items())
                print(f"shot {index:3d} {row.ms:7.1f} ms {_kind(row)} header_len[{lens}] bytes={row.total_bytes} "
                      f"auth={row.authenticated} late_torn={row.late_torn} right_eye_sent={row.right_eye_sent} | {heads}{hint}")
                if record_each and row.record is not None:
                    print(f"  console record: {_record_line(row.record)}")
                if beside_raw and opts.fmt == "lossless":
                    _beside(connect, index, wanted, held, row)
            if gap_ms and index + 1 < count:
                time.sleep(gap_ms / 1000)
    finally:
        if held is not None:
            held.drop()
    return rows


def _beside(connect: Connect, index: int, wanted: int, held: Held | None, row: ShotRow) -> None:
    """A raw shot right after the lossless one: compare the pixels of every screen byte for byte and print the cost of each."""
    raw = one_shot(connect, index, wanted, None, held, ShotOptions())
    if raw.error:
        row.mismatch = True
        print(f"  beside raw: MISMATCH the raw shot failed: {raw.error}")
        return
    same = row.hashes == raw.hashes
    row.mismatch = not same
    ratio = row.total_bytes / raw.total_bytes if raw.total_bytes else 0.0
    enc = f" encode_ticks={row.record.phase_ticks['encode']}" if row.record is not None else ""
    print(f"  beside raw: {'EQUAL' if same else 'MISMATCH'} wire lossless={row.total_bytes} raw={raw.total_bytes} ratio={ratio:.3f} "
          f"round_trip lossless={row.ms:.1f} ms raw={raw.ms:.1f} ms{enc}")


def _kind(row: ShotRow) -> str:
    return f"format={row.fmt} quality={'-' if row.quality is None else row.quality} scale={row.scale}"


def _record_line(rec: timing.TimingRecord) -> str:
    p = rec.phase_ticks
    return (f"mode={rec.mode_name} total={rec.total_ticks} arena={p['arena']} copy={p['copy']} convert={p['convert']} "
            f"encode={p['encode']} hash={p['hash']} send={p['send']} ticks")


def fetch_record(connect: Connect) -> timing.TimingRecord | None:
    """SELFTEST 6 decoded, or None (a release build has none; a failed read is not an error of the shot)."""
    try:
        with connect() as link:
            reply = link.selftest_small(frames.SELFTEST_TIMING, 0, read_data=True)
        return timing.decode(reply.body)
    except (link_client.LinkError, timing.TimingError):
        return None


def record_fields(rec: timing.TimingRecord | None) -> list[object]:
    """The RECORD_COLUMNS cells of one row (empty when the row has no decoded record)."""
    if rec is None:
        return [""] * len(RECORD_COLUMNS)
    p = rec.phase_ticks
    return [rec.mode_name, rec.lever_mask, rec.screens, rec.total_ticks, p["arena"], p["copy"], p["convert"], p["encode"], p["hash"],
            p["send"], rec.send_calls, rec.largest_call_bytes, rec.idle_passes, rec.slept_ms, rec.longest_send_ticks, rec.bytes_sent,
            rec.nodelay_code, rec.sndbuf_code, len(rec.ring)]


def write_timing_csv(path: Path, rows: list[ShotRow], mask: int | None) -> None:
    """``timing.csv``: one row per shot, the Mac-side columns of PLAN 5.2 (connect, HELLO and AUTH, request to first header,
    first byte to END, convert) and the lever mask in force (empty when this run did not set one)."""
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(TIMING_COLUMNS)
        for r in rows:
            writer.writerow([r.index, "" if mask is None else mask, r.total_bytes, f"{r.connect_tcp_ms:.1f}", f"{r.hello_auth_ms:.1f}",
                             f"{r.phases.get('request_to_header', 0.0):.1f}", f"{r.phases.get('body_to_end', 0.0):.1f}",
                             f"{r.phases.get('convert', 0.0):.1f}", f"{r.ms:.1f}",
                             *record_fields(r.record),
                             r.fmt, "" if r.quality is None else r.quality, r.scale, "|".join(f"{n}:{v}" for n, v in r.header_lens.items()),
                             "" if r.split_gap_ms is None else f"{r.split_gap_ms:.3f}", "" if r.held_at_take is None else r.held_at_take, r.error])


def append_levers_row(path: Path, row: dict[str, object]) -> None:
    """One row per run in ``levers.csv`` (header written when the file is new)."""
    new = not path.exists()
    with path.open("a", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=LEVERS_COLUMNS)
        if new:
            writer.writeheader()
        writer.writerow(row)


# ------------------------------------------------------------------------------------------ the debug levers
def apply_levers(connect: Connect, mask: int) -> bool:
    """SELFTEST 7: set the send-lever mask (debug builds; kept until the next reboot). False with a message when refused."""
    if not 0 <= mask <= frames.LEVER_MASK_MAX:
        print(f"FAIL levers: the mask is 0 to {frames.LEVER_MASK_MAX}")
        return False
    try:
        with connect() as link:
            link.selftest_small(frames.SELFTEST_LEVERS, mask)
    except link_client.ConsoleError as exc:
        print(f"FAIL levers: the console answered {exc.name} (a release build has no SELFTEST)")
        return False
    except link_client.LinkError as exc:
        print(f"FAIL levers: {type(exc).__name__}: {exc}")
        return False
    print(f"levers: mask {mask} set (s1={mask & 1} s2={mask >> 1 & 1} s3={mask >> 2 & 1} s4={mask >> 3 & 1})")
    return True


def read_record(connect: Connect, out: Path, label: str, rows: list[ShotRow] | None = None) -> str:
    """SELFTEST 6: the console's timing record and ring, saved raw to ``out``; returns the file name ('' when not read). When
    ``rows`` is given and the record decodes, it goes on the last good row, whose ``held_at_take`` it fills."""
    try:
        with connect() as link:
            reply = link.selftest_small(frames.SELFTEST_TIMING, 0, read_data=True)
    except link_client.LinkError as exc:
        print(f"timing record not read: {type(exc).__name__}: {exc}")
        return ""
    name = f"record-{label}.bin"
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_bytes(reply.body)
    print(f"timing record: {len(reply.body)} bytes saved as {name} (authenticated={reply.authenticated})")
    if rows is not None:
        good = [r for r in rows if not r.error]
        try:
            rec = timing.decode(reply.body)
        except timing.TimingError as exc:
            print(f"timing record not decoded: {exc}")
        else:
            if good:
                good[-1].record = rec
                good[-1].held_at_take = rec.held_at_take
    return name


def run_sendtest(connect_bulk: Connect, size: int) -> float | None:
    """SELFTEST 8 on a bulk connection: the console sends ``size`` fixed bytes; returns the rate in KB/s (None when it failed)."""
    if not 1 <= size <= frames.SENDTEST_MAX:
        print(f"FAIL sendtest: BYTES is 1 to {frames.SENDTEST_MAX}")
        return None
    try:
        with connect_bulk() as link:
            reply = link.selftest_small(frames.SELFTEST_SENDTEST, size, read_data=True)
    except link_client.LinkError as exc:
        print(f"FAIL sendtest: {type(exc).__name__}: {exc}")
        return None
    if len(reply.body) != size:
        print(f"FAIL sendtest: {len(reply.body)} bytes arrived, {size} were asked for")
        return None
    rate = size / 1024 / (reply.ms / 1000)
    print(f"sendtest: {size} bytes in {reply.ms:.0f} ms = {rate:.0f} KB/s (authenticated={reply.authenticated}); "
          f"this is the line-rate ceiling only, the shots are what the levers are judged on")
    return rate


def parse_burst(spec: str) -> tuple[int, bool, int]:
    """``COUNT[:top|bottom][:half]`` to (screen, half, count): screen 0 top, 1 bottom (the numbering of the image headers)."""
    parts = spec.split(":")
    try:
        count = int(parts[0])
    except ValueError as exc:
        raise ValueError(f"--burst {spec!r}: the first part is the frame count") from exc
    extra = parts[1:]
    if any(word not in ("top", "bottom", "half") for word in extra):
        raise ValueError(f"--burst {spec!r}: after the count only top, bottom and half are known")
    return (1 if "bottom" in extra else 0), "half" in extra, count


def run_burst(connect: Connect, connect_bulk: Connect, spec: str, say: Callable[[str], None] = print) -> bool:
    """H1c-5: SELFTEST 9 on a bulk connection. While it sends, a PING and a STATUS go out on the control connection every
    second; each must be answered within 1 s. The operator presses nothing (HOME included) until "burst sent"."""
    try:
        screen, half, count = parse_burst(spec)
        argument = frames.pack_burst_arg(screen, half, count)
    except (ValueError, frames.FrameError) as exc:
        say(f"FAIL burst: {exc}")
        return False
    slowest = [0.0]
    answered = [0, 0]  # answered in time, not
    stop = threading.Event()

    def watch() -> None:
        try:
            with connect() as control:
                while not stop.wait(1.0):
                    for call in (control.ping, control.status):
                        began = time.perf_counter()
                        call()
                        took = time.perf_counter() - began
                        slowest[0] = max(slowest[0], took)
                        answered[0 if took <= 1.0 else 1] += 1
        except link_client.LinkError as exc:
            answered[1] += 1
            say(f"burst watch: the control connection failed: {type(exc).__name__}: {exc}")

    watcher = threading.Thread(target=watch, daemon=True)
    say("press nothing until the burst is sent (HOME included: the console holds its memory until then)")
    watcher.start()
    began = time.perf_counter()
    try:
        with connect_bulk() as link:
            reply = link.selftest_small(frames.SELFTEST_BURST, argument, read_data=True)
    except link_client.LinkError as exc:
        stop.set()
        watcher.join(5)
        say(f"burst ended with {type(exc).__name__}: {exc}; check STATUS before you press anything")
        return False
    stop.set()
    watcher.join(5)
    secs = time.perf_counter() - began
    say("burst sent")
    say(f"burst: {count} frames asked, {len(reply.body)} bytes in {secs:.1f} s (screen {'bottom' if screen else 'top'}, {'half' if half else 'full'} size)")
    in_time = answered[1] == 0
    say(f"{'PASS' if in_time else 'FAIL'} H1c-5 every PING and STATUS during the send answered within 1 s "
        f"(slowest {slowest[0] * 1000:.0f} ms, {answered[0]} in time, {answered[1]} late or failed)")
    return in_time


# ------------------------------------------------------------------------------------------ neutral and key check
def cmd_neutral(host_override: str | None) -> int:
    """PLAN 4.3: the neutral step, then the line that tells Guy to turn input off. Nothing is sent to the host but the
    neutral packets (the host and port come from the project's readers and are not printed)."""
    host = resolve_host(host_override)
    sent = send_neutral_udp(host, ir_port(host))
    print(f"neutral step done: {sent} neutral packets 20 ms apart, then 50 ms waited")
    print("now turn input off")
    return 0


def cmd_keycheck(connect: Connect, out: Path, gap_s: float = 5.0) -> int:
    """H1c-13's named test: two link shots of the bottom screen ``gap_s`` apart, hands off the console. At HOME a held
    key moves the cursor by itself between them. In the test app read its key line in the saved pictures instead."""
    out.mkdir(parents=True, exist_ok=True)
    pictures: list[Pixels] = []
    for index in range(2):
        try:
            with connect() as link:
                shot = link.shot(frames.SCREEN_BOTTOM)
        except link_client.LinkError as exc:
            print(f"FAIL keycheck: {type(exc).__name__}: {exc}")
            return 1
        pictures.append(shot.pixels["bottom"])
        (out / f"keycheck{index}_bottom.png").write_bytes(encode_png(shot.pixels["bottom"]))
        if index == 0:
            time.sleep(gap_s)
    first, second = pictures
    if (first.width, first.height) != (second.width, second.height):
        print("FAIL keycheck: the two pictures differ in size")
        return 1
    count, box = diff_pixels(first, second)
    if count == 0:
        print("PASS keycheck: the two bottom-screen shots are equal; no key is held (at HOME)")
        return 0
    print(f"CHANGED keycheck: {count} pixels differ, box x {box[0]}..{box[2]} y {box[1]}..{box[3]}; at HOME that means the cursor "
          "moved by itself, so a key is held (look at the two PNGs; in the test app read its key line instead)")
    return 1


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
        print(f"{name} = {frames.memory_shown(value) if name.startswith('free_') else value}")
    print(f"RECORDED H1a-8/H1a-10: free_system={frames.memory_shown(info.free_system)} free_base={frames.memory_shown(info.free_base)} "
          f"free_application={frames.memory_shown(info.free_application)} last_error={info.last_error}")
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


def main(argv: list[str] | None = None, connect: Connect | None = None, connect_bulk: Connect | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--host", default=None, help="only for `neutral`: the console host (else the project's config)")
    sub = parser.add_subparsers(dest="command", required=True)
    shots = sub.add_parser("shots")
    shots.add_argument("count", type=int)
    shots.add_argument("--gap-ms", type=int, default=0)
    shots.add_argument("--screens", choices=tuple(SCREEN_BITS), default="both")
    shots.add_argument("--out", type=Path, default=None)
    shots.add_argument("--right-eye", action="store_true", help="ask for the right eye too (screens mask bit 2)")
    shots.add_argument("--timing", action="store_true", help="write timing.csv into --out")
    shots.add_argument("--format", choices=("raw", "jpeg", "lossless"), default="raw",
                       help="raw (default), the JPEG SHOT, or the lossless SHOT (format 2)")
    shots.add_argument("--beside-raw", action="store_true",
                       help="lossless only: a raw shot after each one, pixels compared byte for byte; exit 1 on a mismatch")
    shots.add_argument("--quality", type=int, choices=range(4), default=3, help="JPEG quality 0 (low) to 3 (best); default 3")
    shots.add_argument("--scale", type=int, choices=(1, 2), default=1, help="JPEG scale: 1 full size, 2 half size; default 1")
    shots.add_argument("--hold-connection", action="store_true", help="every shot on one connection")
    shots.add_argument("--levers", type=int, default=None, metavar="MASK", help="set the send levers first (SELFTEST 7, debug builds)")
    shots.add_argument("--label", default=None, help="name of this run in levers.csv (default: lever mask)")
    shots.add_argument("--sendtest", type=int, default=None, metavar="BYTES", help="then SELFTEST 8 with this many bytes (bulk)")
    shots.add_argument("--burst", default=None, metavar="SPEC", help="then SELFTEST 9: COUNT[:top|bottom][:half]")
    sub.add_parser("status")
    sub.add_parser("neutral")
    key = sub.add_parser("keycheck")
    key.add_argument("--out", type=Path, default=None)
    comp = sub.add_parser("compare")
    comp.add_argument("a", type=Path)
    comp.add_argument("b", type=Path)
    args = parser.parse_args(argv)
    if args.command == "compare":
        return cmd_compare(args.a, args.b)
    if args.command == "neutral":
        return cmd_neutral(args.host)
    connect = connect or default_connect()
    if args.command == "status":
        return cmd_status(connect)
    if args.command == "keycheck":
        return cmd_keycheck(connect, args.out or _run_folder())
    if args.beside_raw and args.format != "lossless":
        parser.error("--beside-raw needs --format lossless")
    if args.count < 0 or (args.count == 0 and args.sendtest is None and args.burst is None):
        parser.error("N must be at least 1 (0 only with --sendtest or --burst)")
    out = args.out or _run_folder()
    print(f"pictures: {out}")
    bulk = connect_bulk or (default_connect(frames.ROLE_BULK) if args.sendtest is not None or args.burst is not None else connect)
    if args.levers is not None and not apply_levers(connect, args.levers):
        return 1
    code = 0
    rows: list[ShotRow] = []
    if args.count:
        opts = ShotOptions(args.format, args.quality, args.scale)
        rows = run_shots(connect, args.count, args.gap_ms, args.screens, out, right_eye=args.right_eye, hold=args.hold_connection,
                         opts=opts, record_each=args.timing and args.format in ("jpeg", "lossless"),
                         beside_raw=args.beside_raw)
        code = summarize(rows)
        if args.beside_raw:
            bad = sum(r.mismatch or bool(r.error) for r in rows)  # a failed lossless shot has no partner: it counts
            print(f"{'FAIL' if bad else 'PASS'} H1c-16 lossless equals raw: {bad} of {len(rows)} shots differ, failed or lack a raw partner")
            code = 1 if bad else 0  # H1c-16 alone decides the exit code (the H1a lines above stay printed as records)
        sent = sum(r.right_eye_sent for r in rows if not r.error)
        asked = "asked" if args.right_eye else "not asked"
        print(f"right eye ({asked}): sent in {sent} of {sum(not r.error for r in rows)} shots"
              + (f"; {RIGHT_EYE_HINT}" if not args.right_eye and any(r.right_eye_may_exist for r in rows) else ""))
    label = args.label or (f"mask{args.levers}" if args.levers is not None else "run")
    record = read_record(connect, out, label, rows) if (args.levers is not None or (args.timing and rows)) else ""
    if args.timing and args.count:
        timing_path = out / (f"timing-{args.label}.csv" if args.label else "timing.csv")
        write_timing_csv(timing_path, rows, args.levers)
        print(f"timing: {timing_path}")
    rate = run_sendtest(bulk, args.sendtest) if args.sendtest is not None else None
    if args.levers is not None and rows:
        good = [r for r in rows if not r.error]
        median = statistics.median(r.ms for r in good) if good else 0.0
        shot_bytes = good[0].total_bytes if good else 0
        append_levers_row(out / "levers.csv", {
            "label": label, "mask": args.levers, "shots_ok": len(good), "shots_failed": len(rows) - len(good),
            "shot_median_ms": f"{median:.1f}", "shot_bytes": shot_bytes,
            "shot_rate_KBps": f"{shot_bytes / 1024 / (median / 1000):.0f}" if median else "",
            "sendtest_bytes": args.sendtest or "", "sendtest_rate_KBps": f"{rate:.0f}" if rate else "", "record_file": record,
        })
        print(f"levers row appended: {out / 'levers.csv'}")
    if args.sendtest is not None and rate is None:
        code = 1
    if args.burst is not None and not run_burst(connect, bulk, args.burst):
        code = 1
    return code


def _run_folder() -> Path:
    return state_dir() / "rosalina-shots" / datetime.now().strftime("%Y%m%d-%H%M%S")


if __name__ == "__main__":
    sys.exit(main())
