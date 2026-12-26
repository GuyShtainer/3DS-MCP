"""A Python model of the probe app (lane D's core rules), its SD folder and a fake files service, on virtual time.

Not the C code: a model of PLAN 3's rules strong enough to drive the real server code through skewed and drifting
clocks, starved polls, wakes and a FREEZE of arbitrary length between every check and its action (review 2 B1). Byte
layouts are built here with ``struct`` straight from PLAN section 4 (not through the server's decoders).
"""

from __future__ import annotations

import heapq
import itertools
import re
import struct
import zlib
from collections.abc import Callable, Generator
from dataclasses import dataclass, field

from typing import Any

from threeds_mcp.appprobe import request as rq
from threeds_mcp.files.service import PUT_NEW_LIMITS, FilesFailed, ProbeNameTaken, PutNewResult, SdFiles
from threeds_mcp.server.results import Reason, Refused, Unknown

MAILBOX_TOTAL = 0x100 + 0x800 + 0x920 + 16 + 16384 + 32 + 288000
CHUNK_S = 0.04  # one answer chunk written
OP_S = 0.01  # one other FS op in the app
HOLD_S = 0.005  # how long the app holds the request open while it reads it
FRAME_PERIOD_S = 1 / 60
_REQ = re.compile(r"req-([0-9a-f]{8})-([0-9a-f]{8})\.bin")
_GO = re.compile(r"go-([0-9a-f]{8})-([0-9a-f]{8})-([0-9a-f]{8})-([0-9a-f]{8})")
FOLDER = "sdmc:/3ds-mcp/probe/0MCPTEST"


class World:
    """Virtual time and an event heap. ``mono`` / ``wall`` / ``sleep`` make it a ``Timebase``."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.wall_base = 1_800_000_000.0
        self._heap: list[tuple[float, int, Callable[[], None]]] = []
        self._count = itertools.count()

    def mono(self) -> float:
        return self.t

    def wall(self) -> float:
        return self.wall_base + (self.t - 1000.0)

    async def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def at(self, when: float, fn: Callable[[], None]) -> None:
        heapq.heappush(self._heap, (when, next(self._count), fn))

    def advance(self, dt: float) -> None:
        target = self.t + max(dt, 0.0)
        while self._heap and self._heap[0][0] <= target:
            when, _, fn = heapq.heappop(self._heap)
            self.t = max(self.t, when)
            fn()
        self.t = target


class Sd:
    """The probe folder: name -> bytes, with a log of what the app deleted and what the server opened."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.names: dict[str, bytes] = {}
        self.deleted: dict[str, float] = {}
        self.held: dict[str, int] = {}  # name -> how many handles the app holds right now
        self.server_opens: list[tuple[float, str]] = []
        self.violations: list[str] = []

    def app_hold(self, name: str, on: bool) -> None:
        self.held[name] = self.held.get(name, 0) + (1 if on else -1)

    def server_open(self, name: str) -> None:
        """The server opens ``name`` now: it must not be deleted and not held by the app."""
        self.server_opens.append((self.world.t, name))
        if name in self.deleted:
            self.violations.append(f"server opened {name}, which the app deleted at {self.deleted[name]:.3f}")
        if self.held.get(name, 0) > 0:
            self.violations.append(f"server opened {name} while the app holds it open")


def _hdr(app: FakeApp, t: float) -> bytes:
    h = bytearray(0x100)
    h[0:4] = b"MCPB"
    struct.pack_into("<HH", h, 4, 1, max(app.minor, 1 if app.gpu_hang is not None else 0))
    struct.pack_into("<II", h, 8, 0x100, MAILBOX_TOTAL)
    struct.pack_into("<II", h, 0x10, app.nonce, app.state_bits())
    struct.pack_into("<IIIIII", h, 0x18, app.poll_ms, app.app_ms(t), app.polls, app.poll_errors, app.poll_wall_ms, app.poll_us_max)
    struct.pack_into("<I", h, 0x30, app.fs_calls)
    struct.pack_into("<III", h, 0x34, app.session or 0, app.last_seq, app.last_result)
    struct.pack_into("<IIII", h, 0x40, app.rejected, app.expired, app.superseded, 0)
    struct.pack_into("<I", h, 0x50, app.hush_until)
    struct.pack_into("<IIII", h, 0x54, app.hush_polls_start, app.hush_polls_end, app.hush_fs_start, app.hush_fs_end)
    struct.pack_into("<III", h, 0x64, app.hush_count, app.clock_epoch, 1800)
    struct.pack_into("<III", h, 0x70, 900, 1100, app.hush_started)
    struct.pack_into("<I", h, 0x7C, 0)
    h[0x80 : 0x80 + len(app.build_id)] = app.build_id.encode()
    h[0xC0:0xC8] = app.proc8.encode()
    struct.pack_into("<IIIIIIII", h, 0xC8, 0x100, 0x800, 0x900, 0x920, 0x1220, 16 + app.ring_size, 0x1230 + app.ring_size, 32 + 288000)
    struct.pack_into("<I", h, 0xE8, 2000)
    return bytes(h)


def _counters(app: FakeApp, t: float) -> bytes:
    c = bytearray(0x800)
    struct.pack_into("<II", c, 0, 2, 1)
    struct.pack_into("<Q", c, 8, app.frames_at(t))
    struct.pack_into("<III", c, 0x10, 16650, app.frame_us_max, app.max_epoch)
    struct.pack_into("<7I", c, 0x1C, 0, 7300, 60, 12, 6, 1, 1)
    for i, (name, value) in enumerate((("frames", app.frames_at(t)), ("edges", 1234))):
        c[0x40 + 24 * i : 0x40 + 24 * i + len(name)] = name.encode()
        struct.pack_into("<Q", c, 0x50 + 24 * i, value)
    present = 0
    if app.gpu_hang is not None:  # K9a's ABI 1.1 GPU group: the helper's hang marker (count and the frame of the last hang)
        present |= 1 << 3
        struct.pack_into("<II", c, 0x4A0, *app.gpu_hang)
    if app.minor >= 2 and app.ovr_seen:  # K9b's ABI 1.2 group 7: the override state the helper publishes once cmds 6 to 9 ran
        present |= 1 << 7
        struct.pack_into("<IIIIII", c, 0x4F8, app.ovr_mask, (2 if app.ovr_playing else 0) | (0x40 if app.lid_sleep else 0), 0, 0, 0, 0)
    if app.sound_tap:
        present |= 1 << 9
        struct.pack_into("<IIIIII", c, 0x548, 1, 0, 0, 0, 0, 0)
    if present:
        struct.pack_into("<I", c, 0x440, present)
    c[0x340:0x346] = b"render"
    struct.pack_into("<QII", c, 0x350, 0x123456789, 7380, 16000)
    return bytes(c)


def _pub(app: FakeApp, t: float) -> bytes:
    p = bytearray(0x920)
    app.pubs += 1
    struct.pack_into("<II", p, 0, app.pubs, app.app_ms(t))
    p[0x10:0x110] = _hdr(app, t)
    p[0x110:0x910] = _counters(app, t)
    struct.pack_into("<I", p, 0x910, app.pubs)
    return bytes(p)


def response(cmd: int, result: int, nonce: int, session: int, seq: int, payload: bytes, app_ms: int) -> bytes:
    """A §4.8 answer file."""
    head = bytearray(32)
    head[0:4] = b"MCPR"
    struct.pack_into("<BBH", head, 4, 1, cmd, result)
    struct.pack_into("<IIIIII", head, 8, nonce, session, seq, len(payload), zlib.crc32(payload) & 0xFFFFFFFF, app_ms)
    return bytes(head) + payload


def pixel(screen: int, x: int, y: int) -> tuple[int, int, int]:
    """The test pattern both the fake app's buffer and the tests' expectations use (5/6-bit exact values)."""
    return (x * 3 + screen * 7) % 32, (y + x) % 64, (x * y + 5) % 32


def frame_payload(app: FakeApp, screen: int, eye: int, t: float) -> bytes:
    """A §4.6 frame section: RGB565, GSP layout (columns of ``height`` pixels, rotated)."""
    w, h = (400, 240) if screen == 0 else (320, 240)
    pix = bytearray(w * h * 2)
    for x in range(w):
        for y in range(h):
            r, g, b = pixel(screen, x, y)
            struct.pack_into("<H", pix, (x * h + (h - 1 - y)) * 2, r << 11 | g << 5 | b)
    head = struct.pack("<IIIBBHHHHHII", 2, app.session or 0, app.last_seq, screen, eye, 2, w, h, 0, 0, len(pix), app.frames_at(t))
    return head + bytes(pix)


@dataclass
class Candidate:
    session: int
    seq: int
    exp: int
    crc: int


class FakeApp:
    """The probe thread of an app: polls its folder, takes the newest candidate, answers, hushes, resets, cleans up."""

    def __init__(
        self, world: World, sd: Sd, *, proc8: str = "0MCPTEST", poll_s: float = 0.25, rate: float = 1.0, boot_t: float | None = None,
        nonce: int = 0x5EED1234, freeze: Callable[[str], float] | None = None, starve: float = 0.0, rng=None, ring_size: int = 16384,
        window_cap: int = 16000, is3d: bool = False, frames_enabled: bool = True, too_big: bool = False,
        minor: int = 0, idle_threads: int = 4, override_status: int = 0,
    ) -> None:  # fmt: skip
        self.world, self.sd, self.proc8, self.poll_s, self.rate = world, sd, proc8, poll_s, rate
        self.boot_t = world.t - 5.0 if boot_t is None else boot_t
        self.nonce, self.freeze, self.starve, self.rng = nonce, freeze or (lambda step: 0.0), starve, rng
        self.ring_size, self.window_cap, self.is3d, self.frames_enabled = ring_size, window_cap, is3d, frames_enabled
        self.too_big = too_big  # a frame request is answered TOO_BIG: a bare 32-byte header (RGBA8, more than the capacity)
        self.minor, self.idle_threads, self.override_status = minor, idle_threads, override_status  # ABI minor, cmd 5's thread count, cmd 6-9's status
        self.commands: list[tuple[int, int, bytes]] = []  # (cmd, arg, field bytes) of every cmd 5 to 9 the app acted on
        self.dumps: dict[int, Callable[[int], bytes]] = {}  # K9c: cmd 10 / 11 -> the dump payload for arg
        self.screen_slots = False
        self.sound_tap = False  # ABI 1.4: the counters carry the sound group and cmd 13 starts a capture (``on_sound``)
        self.on_sound: Callable[[int, int], None] | None = None  # (session, seq) of an accepted cmd 13 with seconds > 0
        self.ovr_mask, self.ovr_playing, self.ovr_seen = 0, False, False
        self.sense_status, self.lid_sleep = 0, False  # ABI 1.5: cmd 14's status word, and whether a closed lid with sleep is in force  # K9b: what the app would publish about cmds 6 to 9
        self.scripts: list[bytes] = []  # the scr- file each cmd 8 found
        self.mic_files: list[bytes] = []  # the mic- file each cmd 15 found
        self.cam_files: list[bytes] = []  # ... and the cam- file (ABI 1.7)
        self.feed_status = 0  # ABI 1.6: cmd 15's status word
        self.write_rec = True  # a cmd 9 makes the app write its rec- file (a test sets False for an app that never finishes)
        self.build_id = "0123456789ab+probe"
        self.poll_ms = int(poll_s * 1000)
        self.session: int | None = None
        self.last_seq = 0
        self.last_result = 0
        self.polls = self.poll_errors = self.poll_wall_ms = self.poll_us_max = self.fs_calls = 0
        self.rejected = self.expired = self.superseded = 0
        self.hush_until = self.hush_started = self.hush_count = 0
        self.hush_polls_start = self.hush_polls_end = self.hush_fs_start = self.hush_fs_end = 0
        self.hushed = False
        self.hush_intervals: list[tuple[float, float]] = []  # server time the app was hushed (start, end)
        self._hush_start_t = 0.0
        self.clock_epoch = 0
        self.needs_hello = False
        self.max_epoch = 0
        self.frame_us_max = 49900
        self.frame_period_s = FRAME_PERIOD_S  # K3: a slow app counts a frame every few seconds
        self.frozen_at: float | None = None  # K3: the world time the frame counter stops (a hung app); None = it keeps counting
        self.gpu_hang: tuple[int, int] | None = None  # K3: (gpu_hang_count, gpu_hang_frame); None = a minor-0 app that reports none
        self.pubs = 0
        self.log: list[bytes] = []
        self.log_head = 0
        self.log_dropped = 0
        self.remembered: set[tuple[int, int]] = set()
        self.suspended = False
        self.accepted: list[tuple[int, int, int]] = []  # (session, seq, cmd)
        self.effects: list[tuple[float, str]] = []  # (server time, what) for the late-effect assertions
        self.checks: dict[tuple[int, int], tuple[float, int]] = {}  # (session, seq) -> (server time of the hush check, arg)
        self.hush_spans: list[tuple[float, float, float, int]] = []  # (t_check, set_t, true end, arg) of every hush SET

    # ---- clock and state -------------------------------------------------------------------------------
    def app_ms(self, t: float | None = None) -> int:
        t = self.world.t if t is None else t
        return int((t - self.boot_t) * 1000 * self.rate) & 0xFFFFFFFF

    def frames_at(self, t: float) -> int:
        t = t if self.frozen_at is None else min(t, self.frozen_at)
        return int((t - self.boot_t) / self.frame_period_s)

    def state_bits(self) -> int:
        return 1 | (2 if self.hushed else 0) | (4 if self.frames_enabled else 0) | 8

    def log_line(self, text: str) -> None:
        line = f"{self.app_ms()} {text}\n".encode()
        self.log.append(line)
        self.log_head += len(line)

    def wake(self) -> None:
        """An APT wake: the clock epoch moves and only a hello is accepted until one is answered."""
        self.clock_epoch += 1
        self.needs_hello = True

    def start(self) -> None:
        self.world.at(self.world.t + self.poll_s, self._poll)

    # ---- the poll ---------------------------------------------------------------------------------------
    def _poll(self) -> None:
        if self.starve and self.rng is not None and self.rng.random() < self.starve:
            self.world.at(self.world.t + self.poll_s, self._poll)
            return
        now = self.app_ms()
        if self.hushed and now < self.hush_until:
            self.world.at(self.world.t + self.poll_s, self._poll)
            return
        if self.hushed:  # the hush is over: record the counters BEFORE the first FS call
            self.hushed = False
            self.hush_polls_end, self.hush_fs_end = self.polls, self.fs_calls
            self.hush_intervals.append((self._hush_start_t, self.world.t))
        self.polls += 1
        self.fs_calls += 1  # the listing
        sample_t = self.world.t
        names = sorted(self.sd.names)
        pick = self._choose(names)
        if pick is None:
            self.world.at(self.world.t + self.poll_s, self._poll)
            return
        self._run(self._serve(pick, sample_t))

    def _choose(self, names: list[str]) -> Candidate | None:
        reqs = {(int(m.group(1), 16), int(m.group(2), 16)) for n in names if (m := _REQ.fullmatch(n))}
        gos = {(int(m.group(1), 16), int(m.group(2), 16)): (int(m.group(3), 16), int(m.group(4), 16)) for n in names if (m := _GO.fullmatch(n))}
        cands = sorted(k for k in reqs if k in gos and k not in self.remembered)
        mine = [k for k in cands if k[0] == self.session]
        other = [k for k in cands if k[0] != self.session]
        if self.needs_hello:
            mine, other = [], other + mine
        pool = [k for k in mine if k[1] > self.last_seq]
        for k in mine:
            if k not in pool:
                self.remembered.add(k)
                self.superseded += 1
        if pool:
            for k in pool[:-1]:
                self.remembered.add(k)
                self.superseded += 1
            k = pool[-1]
            return Candidate(k[0], k[1], *gos[k])
        if other:
            k = other[-1]
            return Candidate(k[0], k[1], *gos[k])
        return None

    # ---- a generator is the probe thread; ``yield seconds`` is time passing ---------------------------------------
    def _run(self, gen: Generator[float, None, None]) -> None:
        def step() -> None:
            try:
                delay = next(gen)
            except StopIteration:
                self.world.at(self.world.t + self.poll_s, self._poll)
                return
            self.world.at(self.world.t + max(delay, 0.0), step)

        step()

    def _alive(self, exp: int) -> bool:
        return exp == 0 or 0 < (exp - self.app_ms()) % (1 << 32) < (1 << 31)  # the core's modular mcpprobe_before

    def _serve(self, cand: Candidate, sample_t: float) -> Generator[float, None, None]:
        name = f"req-{cand.session:08x}-{cand.seq:08x}.bin"
        self.remembered.add((cand.session, cand.seq))
        self.sd.app_hold(name, True)
        self.fs_calls += 1
        yield HOLD_S
        raw = self.sd.names.get(name, b"")
        self.sd.app_hold(name, False)
        req = self._parse(raw, cand)
        if req is None:
            self.rejected += 1
            return
        cmd, screen, eye, arg, nonce = req
        raw_fields = raw[0x18:0x34] if cmd == 6 else b""
        if cmd != 0 and (nonce != self.nonce or cand.session != self.session or self.needs_hello):
            self.rejected += 1
            return
        if cmd == 0 and cand.exp != 0 or cmd != 0 and cand.exp == 0:
            self.rejected += 1
            return
        if not self._alive(cand.exp):
            self.expired += 1
            return
        t_check = self.world.t
        # accept
        if cmd == 0:
            self.session, self.needs_hello = cand.session, False
        self.last_seq, self.last_result = cand.seq, 0
        self.accepted.append((cand.session, cand.seq, cmd))
        for n in list(self.sd.names):
            m = _REQ.fullmatch(n) or re.fullmatch(r"rsp-([0-9a-f]{8})-([0-9a-f]{8})\.bin", n) or re.fullmatch(r"go-([0-9a-f]{8})-([0-9a-f]{8})-.*", n)
            if m is None:
                continue
            s, q = int(m.group(1), 16), int(m.group(2), 16)
            if s != cand.session or q < cand.seq - 1:
                del self.sd.names[n]
                self.sd.deleted[n] = self.world.t
                self.fs_calls += 1
        tmp = f"rsp-{cand.session:08x}-{cand.seq:08x}.tmp"
        self.sd.names.pop(tmp, None)
        hush_until = 0
        result, payload = 0, b""
        yield self.freeze("after_check")
        if cmd in (0, 1):
            payload = _pub(self, sample_t)
            if cmd == 1:
                window = self._log_window()
                payload += struct.pack("<IIII", window[0], window[1], window[2], self.log_dropped) + window[3]
        elif cmd == 2:
            if not self.frames_enabled:
                result = 1
            elif eye == 1 and not self.is3d:
                result = 2
            elif self.too_big:
                w, h = (400, 240) if screen == 0 else (320, 240)
                payload = struct.pack("<IIIBBHHHHHII", 2, cand.session, cand.seq, screen, eye, 0, w, h, 0, 0, w * h * 4, self.frames_at(self.world.t))
                result = 3
            else:
                wait = FRAME_PERIOD_S - ((self.world.t - self.boot_t) % FRAME_PERIOD_S)
                yield wait
                if not self._alive(cand.exp):
                    self.expired += 1
                    return
                payload = frame_payload(self, screen, eye, self.world.t)
        elif cmd == 3:
            hush_until = (self.app_ms(t_check) + arg * 1000) & 0xFFFFFFFF
            self.checks[(cand.session, cand.seq)] = (t_check, arg)
            payload = struct.pack("<II", hush_until, self.clock_epoch)
            result = 5
        elif cmd == 4:
            payload = struct.pack("<I", self.max_epoch + 1)
        elif cmd == 5:
            payload = struct.pack("<II", arg, self.idle_threads)
            self.commands.append((cmd, arg, b""))
        elif cmd in (10, 11):  # ABI 1.3: the ring dumps; a test sets ``dumps[cmd](arg)`` to the payload it wants
            self.commands.append((cmd, arg, b""))
            payload = self.dumps[cmd](arg)
        elif cmd == 12:
            self.commands.append((cmd, arg, b""))
            self.screen_slots = bool(arg)
            payload = struct.pack("<II", 0, 1 if self.screen_slots else 0)
        elif 6 <= cmd <= 9:
            if cmd == 8:
                self.scripts.append(self.sd.names.get(f"scr-{cand.session:08x}-{cand.seq:08x}.bin", b""))
            if cmd == 9 and self.override_status == 0 and self.write_rec:  # the app writes the recording in place (the file the record tool names)
                frames = [(i & 0xFFF, 0, 0, 0, 0) for i in range(min(arg, 50) or 1)]
                self.sd.names[f"rec-{cand.session:08x}-{cand.seq:08x}.bin"] = rq.encode_script(frames, magic=rq.RECORD_MAGIC)
            payload = struct.pack("<II", self.override_status, arg if cmd in (8, 9) else 0)
            self.commands.append((cmd, arg, raw_fields))
            self.ovr_seen = True
            if self.override_status == 0:  # the app's own state, as the helper publishes it
                if cmd == 6:
                    self.ovr_mask |= struct.unpack_from("<I", raw_fields, 0)[0]
                elif cmd == 7:
                    self.ovr_mask, self.ovr_playing, self.lid_sleep = 0, False, False
                elif cmd == 8:
                    self.ovr_playing = True
        elif cmd == 13 and self.sound_tap:  # ABI 1.4: the sound tap (status, rate, channels, pad, chunk frames, keep, start tick)
            self.commands.append((cmd, arg, b""))
            if arg & 0xFFFF and self.on_sound is not None:
                self.on_sound(cand.session, cand.seq)
            payload = struct.pack("<IIHHIIQ", 0, 16364, 1, 0, 32728, 16, 0)
        elif cmd == 14:  # ABI 1.5: lid, sleep and headset
            self.commands.append((cmd, arg, b""))
            self.ovr_seen = True
            if self.sense_status == 0:
                lid = arg & 3
                if lid:
                    self.ovr_mask = self.ovr_mask & ~0x100 | (0x100 if lid != 3 else 0)
                    self.lid_sleep = lid == 2
                if arg & 0xC:
                    self.ovr_mask |= 0x200
            payload = struct.pack("<II", self.sense_status, self.ovr_mask)
        elif cmd == 15:  # ABI 1.6: the microphone's file; answered with its size, then deleted by the app
            kind = "cam" if arg >> 30 == 2 else "mic"
            name = f"{kind}-{cand.session:08x}-{cand.seq:08x}.bin"
            (self.cam_files if kind == "cam" else self.mic_files).append(self.sd.names.get(name, b""))
            self.commands.append((cmd, arg, b""))
            self.ovr_seen = True
            if self.feed_status == 0:
                self.ovr_mask |= 0x800 if kind == "cam" else 0x400
            payload = struct.pack("<II", self.feed_status, arg & 0x3FFFFFFF if self.feed_status == 0 else 0)
        data = response(cmd, result, self.nonce, cand.session, cand.seq, payload, self.app_ms(sample_t))
        # the answer file in chunks, the expiry checked before each
        self.sd.names[tmp] = b""
        for start in range(0, len(data), 16384):
            if not self._alive(cand.exp):
                self.expired += 1
                return
            yield CHUNK_S
            self.sd.names[tmp] = data[: start + 16384]
            self.fs_calls += 1
        if not self._alive(cand.exp):
            self.expired += 1
            return
        yield self.freeze("before_rename")
        done = f"rsp-{cand.session:08x}-{cand.seq:08x}.bin"
        self.sd.names[done] = self.sd.names.pop(tmp)
        self.fs_calls += 1
        self.effects.append((self.world.t, f"answer {cand.session:08x}-{cand.seq:08x}"))
        if cmd == 3:
            yield self.freeze("before_hush_set")
            now = self.app_ms()
            if now < hush_until:
                self.hushed, self.hush_started = True, now
                self.hush_until, self.hush_count = hush_until, self.hush_count + 1
                self.hush_polls_start = self.hush_polls_end = self.polls
                self.hush_fs_start = self.hush_fs_end = self.fs_calls
                self._hush_start_t = self.world.t
                self.hush_spans.append((t_check, self.world.t, self.boot_t + hush_until / (1000 * self.rate), arg))
        if cmd == 4:
            yield self.freeze("before_reset")
            self.frame_us_max, self.max_epoch = 0, self.max_epoch + 1
            self.effects.append((self.world.t, "reset"))

    def _log_window(self) -> tuple[int, int, int, bytes]:
        lines: list[bytes] = []
        total = 0
        for line in reversed(self.log):
            if total + len(line) > self.window_cap:
                break
            lines.append(line)
            total += len(line)
        lines.reverse()
        return self.log_head - total, self.log_head, len(self.log), b"".join(lines)

    def _parse(self, raw: bytes, cand: Candidate) -> tuple[int, int, int, int, int] | None:
        if len(raw) != 64 or raw[:4] != b"MCPQ" or raw[4] != 1 or raw[5] > (15 if self.minor >= 6 else 14 if self.minor >= 5 else 12 if self.minor >= 3 else 9 if self.minor >= 2 else 5 if self.minor >= 1 else 4):
            return None
        if any(raw[0x34:0x3C] if raw[5] == 6 else raw[0x18:0x3C]) or zlib.crc32(raw[:0x3C]) & 0xFFFFFFFF != struct.unpack_from("<I", raw, 0x3C)[0]:
            return None
        if struct.unpack_from("<I", raw, 0x3C)[0] != cand.crc:
            return None
        nonce, session, seq, arg = struct.unpack_from("<IIII", raw, 8)
        if (session, seq) != (cand.session, cand.seq):
            return None
        return raw[5], raw[6], raw[7], arg, nonce


@dataclass
class FakeProbeFiles:
    """The ``SdFiles`` probe surface over :class:`Sd`: ``put_new`` / ``exists`` / ``probe_size`` / ``get_probe_answer``.

    Knobs: ``stalls`` (step -> extra seconds), ``drop_marker_reply`` (the marker is created, the reply is lost),
    ``fail_next`` (step -> an exception to raise once), ``exists_error_after`` (server time from which ``exists`` of an
    answer raises), ``folder`` (does the folder exist). ``log`` lists every operation with its time."""

    world: World
    sd: Sd
    folder_exists: bool = True
    cap_bytes: int = 245760
    link: bool = False  # True: ``put_new_room`` and ``put_new`` answer as the link route does (no half-cap rule)
    stalls: dict[str, float] = field(default_factory=dict)
    fail_next: dict[str, Exception] = field(default_factory=dict)
    drop_marker_reply: bool = False
    exists_error_after: float | None = None
    log: list[tuple[str, str, float]] = field(default_factory=list)
    marker_calls: list[float] = field(default_factory=list)
    marker_sent: list[float] = field(default_factory=list)
    created: set[str] = field(default_factory=set)
    reads: list[str] = field(default_factory=list)
    stat_caps: list[tuple[str, float | None]] = field(default_factory=list)  # (name, the time cap the caller passed) of every exists
    on_step: Callable[[str, str], None] | None = None  # called at the start of every step (step, name)
    records: FakeProbeRecords = field(default_factory=lambda: FakeProbeRecords())  # the own_probe fence the transport's tidy reads
    tidy_calls: list[tuple[str, float]] = field(default_factory=list)  # (path, cap_s) of every delete_probe_own that was called

    def __post_init__(self) -> None:
        self.records.owner = self

    def _step(self, step: str, cost: float, name: str = "") -> None:
        self.log.append((step, name, self.world.t))
        if self.on_step is not None:
            self.on_step(step, name)
        self.world.advance(cost + self.stalls.get(step, 0.0))
        error = self.fail_next.pop(step, None)
        if error is not None:
            raise error

    async def exists(self, path: str, *, time_cap_s: float | None = None) -> bool:
        name = path.rsplit("/", 1)[-1]
        self.stat_caps.append((name, time_cap_s))
        if path == FOLDER:
            self._step("exists_folder", 0.02)
            return self.folder_exists
        if self.exists_error_after is not None and self.world.t >= self.exists_error_after:
            self.log.append(("exists_error", name, self.world.t))
            self.world.advance(0.02)
            raise FilesFailed("exists: ConnectionResetError: reset")
        self._step("exists", 0.02, name)
        return name in self.sd.names and not name.endswith(".tmp")

    async def probe_size(self, path: str, *, proc8: str = "", session: int | None = None, seq: int | None = None) -> int | None:
        name = path.rsplit("/", 1)[-1]
        self._step("size", 0.02, name)
        data = self.sd.names.get(name)
        return None if data is None else len(data)

    async def get_probe_answer(self, path: str, *, proc8: str = "", session: int | None = None, seq: int | None = None, offset: int = 0, count: int | None = None) -> bytes:
        name = path.rsplit("/", 1)[-1]
        self.sd.server_open(name)
        self.reads.append(name)
        self._step("get", 0.05, name)
        data = self.sd.names.get(name)
        if data is None:
            raise FileNotFoundError(path)
        return data[offset:] if count is None else data[offset : offset + count]

    async def put_new_room(self, kind: str) -> int:
        return PUT_NEW_LIMITS[kind] if self.link else await SdFiles.put_new_room(self, kind)  # type: ignore[arg-type]  # the real rule

    async def put_new(self, path, data, *, time_cap_s, session, seq, proc8, on_sent=None):  # type: ignore[no-untyped-def]
        name = path.rsplit("/", 1)[-1]
        kind = "go" if name.startswith("go-") else "scr" if name.startswith(("scr-", "mic-", "cam-")) else "req"
        if not self.link and name.startswith(("mic-", "cam-")) and 2 * len(data) > self.cap_bytes:  # SdFiles' half-cap rule
            raise Refused(Reason.BAD_ARGUMENT, f"put_new takes at most half the transfer cap, got {len(data)}")
        if kind == "go":
            self.marker_calls.append(self.world.t)
        self._step(f"{kind}_stat", 0.02, name)
        if name in self.sd.names:
            raise ProbeNameTaken(path)
        if kind in ("req", "scr"):
            self.sd.server_open(name)  # the create-write open and the read-back open
        self._step(f"{kind}_prepare", 0.01, name)
        if on_sent is not None:
            on_sent()
        if kind == "go":
            self.marker_sent.append(self.world.t)
        self.log.append((f"{kind}_open_sent", name, self.world.t))
        if self.on_step is not None:
            self.on_step(f"{kind}_open", name)  # the open packet is out and the reply has not come: a gate deadline can strike here
        self.world.advance(self.stalls.get(f"{kind}_open", 0.0) + 0.03)
        self.sd.names[name] = data
        self.created.add(name)
        if kind == "scr":
            self.records.entries[path] = {"path": path, "route": "stock"}  # the own_probe put line
        if kind == "go" and self.drop_marker_reply:
            error = Unknown(Reason.INTERNAL, "the open reply was lost")
            error.open_sent, error.open_confirmed = True, False  # type: ignore[attr-defined]
            raise error
        error = self.fail_next.pop(f"{kind}_open", None)
        if error is not None:
            error.open_sent, error.open_confirmed = True, False  # type: ignore[attr-defined]
            raise error
        if self.on_step is not None:
            self.on_step(f"{kind}_write", name)
        self.world.advance(self.stalls.get(f"{kind}_write", 0.0) + 0.05)
        error = self.fail_next.pop(f"{kind}_write", None)
        if error is not None:
            error.open_sent, error.open_confirmed = True, True  # type: ignore[attr-defined]
            raise error
        return PutNewResult(path, len(data), "x")


    async def delete_probe_own(self, path: str, *, proc8: str, session: int, cap_s: float, ask: Any = None) -> bool:
        """The ``SdFiles`` twin: a fenced delete of one own ``scr-``. Knobs: ``fail_next["tidy_delete"]`` raises, a
        ``stalls["tidy_delete"]`` longer than the cap is the files layer's DEADLINE (nothing more than the cap passes)."""
        self.tidy_calls.append((path, cap_s))
        if self.records.probe_entry(path) is None and (ask is None or self.records.ask_open(path)[0] != ask):
            raise Refused(Reason.PATH_POLICY, f"{path} has no own_probe put line")
        stall = self.stalls.get("tidy_delete", 0.0)
        self.log.append(("tidy_delete", path.rsplit("/", 1)[-1], self.world.t))
        error = self.fail_next.pop("tidy_delete", None)
        if stall > cap_s:
            self.world.advance(cap_s)
            raise FilesFailed("delete_probe_own passed its cap", Reason.DEADLINE)
        self.world.advance(0.02 + stall)
        if error is not None:
            raise error
        self.sd.names.pop(path.rsplit("/", 1)[-1], None)
        self.records.entries.pop(path, None)
        if self.records.asks is not None:
            self.records.asks.removed(path, "run-a")
        return True


class FakeProbeRecords:
    """The slice of the run records the tidy reads: ``probe_entry``."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, str]] = {}
        self.owner: Any = None
        self.fail_asked: Exception | None = None
        self.asks: Any = None  # a real ``AskLog`` when a test wants the ask log across sessions

    def ask_open(self, path: str) -> Any:
        from threeds_mcp.files.asklog import rec_fields

        found = rec_fields(path)
        if self.asks is None or found is None:
            return None, "there is no ask log"
        return self.asks.find_open(found)

    def probe_asked(self, path: str) -> None:
        """The ``asked`` line of a ``record`` request (SDL-A5); the owner's log shows when it was written."""
        if self.fail_asked is not None:
            raise self.fail_asked
        if self.owner is not None:
            self.owner.log.append(("asked", path.rsplit("/", 1)[-1], self.owner.world.t))
        self.entries[path] = {"path": path, "route": "app"}
        if self.asks is not None:
            self.asks.asked(path, "run-a")

    def probe_entry(self, path: str) -> dict[str, str] | None:
        return self.entries.get(path)

    async def refresh(self) -> None:
        return None


class FakeGdbList:
    """``processes()`` for the service: a mutable pid list."""

    def __init__(self, pid: int = 42, name: str = "0MCPTEST") -> None:
        from threeds_mcp.server.facade import ProcessInfo

        self.found = [ProcessInfo(pid, name), ProcessInfo(11, "menu")]
        self.calls = 0

    async def processes(self):  # type: ignore[no-untyped-def]
        self.calls += 1
        return list(self.found)


__all__ = ["FOLDER", "FakeApp", "FakeGdbList", "FakeProbeFiles", "Refused", "Sd", "World", "frame_payload", "pixel", "response"]
