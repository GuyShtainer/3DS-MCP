"""Fakes for the probe suite: virtual clock, a console (Rosalina menu + test app), a Luma RSP stub,
a guard, an FTP server, an FBI listener and an IR receiver.  All loopback, all deterministic.
"""
from __future__ import annotations

import hashlib
import math
import queue
import socket
import struct
import threading
from dataclasses import dataclass, field

from probe import bmp
from probe._b_api import PlayResult, ScriptError, to_steps
from probe.rsp import checksum, escape, frame, unescape
from tests.fakes import luma_rules as luma
from probe.shot import EPOCH_1900_TO_1970_S, shot_name_stem

TICK_S = 1.0 / 60.0
G_FRAME_ADDR = 0x00100000
G_LAST_SHOT_ADDR = 0x00100100   # the g_shot struct: u32 seq, char name[40]
G_LOSS_ADDR = 0x00100200
SHOT_DIR = "sdmc:/luma/screenshots"
EDGES_PATH = "sdmc:/3ds-mcp/testapp/edges.csv"
BOOT_PATH = "sdmc:/3ds-mcp/testapp/boot.txt"
ERRNO_ENOENT, ERRNO_EMFILE = 2, 24
TEST_NAME = "0MCPTEST"


# Luma's stat reply, byte for byte (tio.c, v13.4 and master): no size, no mode; "F0;" repeated for any existing path.
LUMA_STAT_REPLY = luma.STAT_REPLY


class LoopbackListener:
    """A loopback TCP listener whose accept thread hands each connection to ``on_conn``, with a ``close()`` that
    stops the accept thread before it frees the socket's file descriptor.

    Why: closing a listening socket does not wake a thread blocked in ``accept()`` (Linux), and the freed fd
    number goes to the next test's listener.  If a signal then interrupts that thread (a SIGCHLD from a killed
    child, routed to it while the main thread blocks signals around the next subprocess spawn), the kernel
    restarts ``accept4`` on the same fd number, now the next test's listener: the old fake steals a connection
    of a later test and serves it with the old console and clock.  So close() wakes the thread with one
    connection of its own, joins it, and only then closes the socket."""

    def __init__(self, on_conn, *, backlog: int, reuse_addr: bool = False):
        self.sock = socket.socket()
        if reuse_addr:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(backlog)
        self.port = self.sock.getsockname()[1]
        self.closing = False
        self._on_conn = on_conn
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self.closing:              # checked after every hand-off: no accept() once close() began
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            if self.closing:                 # close()'s wake-up connection, or one that raced it
                conn.close()
                return
            self._on_conn(conn)

    def close(self, join_s: float = 2.0) -> None:
        if self.closing:
            return
        self.closing = True
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=join_s).close()
            except OSError:
                pass
            # A thread still busy in on_conn after join_s is not in accept(), and the loop re-checks closing
            # before it accepts again, so the fd can be freed either way.
            self._thread.join(join_s)
        try:
            self.sock.close()
        except OSError:
            pass


class FakeClock:
    """Virtual time: sleep() and the fake devices advance it; nothing really waits."""

    def __init__(self, base_wall: float = 1_800_000_000.0):
        self._t = 0.0
        self.base_wall = base_wall
        self._lock = threading.Lock()

    def mono(self) -> float:
        with self._lock:
            return self._t

    def wall(self) -> float:
        return self.base_wall + self.mono()

    def wall_at(self, mono: float) -> float:
        return self.base_wall + mono

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._t += max(0.0, seconds)

    def advance_to(self, mono: float) -> None:
        with self._lock:
            self._t = max(self._t, mono)

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)


@dataclass
class Interval:
    start: float
    end: float
    buttons: frozenset


@dataclass
class ShotTiming:
    """Seconds: A seen -> _top created -> _bot created -> write done."""

    detect: float = 0.025
    top: float = 0.30
    bot: float = 0.10
    write: float = 0.60


class FakeConsole:
    """A console with a foreground test app and Rosalina's menu state machine (section 1 facts)."""

    COMBO_POLL_S = 0.100  # two Rosalina polls

    def __init__(self, clock: FakeClock, *, combo=("L", "Y"), tz_offset_ms: int = 7_200_000,
                 skew_ms: int = 137, timing: ShotTiming | None = None, slider_up: bool = False,
                 image_size=(40, 24)):
        self.clock = clock
        self.combo = frozenset(combo)
        self.offset_ms = tz_offset_ms + skew_ms
        self.timing = timing or ShotTiming()
        self.slider_up = slider_up
        self.state = "closed"
        self.intervals: list[Interval] = []
        self._processed = 0
        self.pauses: list[list[float | None]] = []
        self._held_sources: dict[str, float] = {}
        self.write_end = 0.0
        self.shot_files: dict[str, tuple[float, bytes]] = {}
        self.unlinked: list[str] = []
        self.files: dict[str, bytes] = {BOOT_PATH: b"build-id: TESTBUILD1\n", "sdmc:/3ds-mcp/testapp/frames.csv": b""}
        self.dirs = {"sdmc:", "sdmc:/3ds-mcp", "sdmc:/3ds-mcp/testapp", "sdmc:/luma", SHOT_DIR}
        self.menu_log: list[tuple[float, str]] = []
        self.app_edges: list[tuple[float, str, str]] = []
        self._prev_app_buttons: frozenset = frozenset()
        self.drop_press_indexes: set[int] = set()
        self._press_count = 0
        self._dropped_names: set[str] = set()
        self.process_alive = True
        self.app_in_front = True
        self.app_holds_files = True          # the test app has edges.csv / frames.csv open until it is closed
        self.pending_shots: list[tuple[float, str]] = []
        self.scan_delay_s = 0.5
        self.ignore_next_combo = 0
        self.b_closes = True
        self.loss = (0, 0, 0, 0, 0)
        self.top_img = bmp.make_test_bmp(image_size[0], image_size[1], lambda x, y: (x * 6 % 256, y * 10 % 256, 90))
        self.bot_img = bmp.make_test_bmp(image_size[0] * 4 // 5, image_size[1], lambda x, y: (200, x * 7 % 256, y))

    # ---- time helpers -----------------------------------------------------------------------
    def console_ms(self, mono: float) -> int:
        return int((self.clock.wall_at(mono) + EPOCH_1900_TO_1970_S) * 1000) + self.offset_ms

    def stem_at(self, mono: float) -> str:
        return shot_name_stem(self.console_ms(mono))

    # ---- pausing (menu or debugger halt) -------------------------------------------------------------
    def pause(self, source: str, at: float) -> None:
        if source not in self._held_sources:
            self._held_sources[source] = at
            if len(self._held_sources) == 1:
                self.pauses.append([at, None])

    def resume(self, source: str, at: float) -> None:
        if self._held_sources.pop(source, None) is not None and not self._held_sources:
            self.pauses[-1][1] = at

    def paused_total(self, until: float) -> float:
        total = 0.0
        for start, end in self.pauses:
            if start >= until:
                continue
            total += min(end if end is not None else until, until) - start
        return total

    def g_frame(self, at: float) -> int:
        return int(60 * (at - self.paused_total(at))) & 0xFFFFFFFF

    def g_ms(self, at: float) -> int:
        return self.console_ms(at) & 0xFFFFFFFF

    # ---- input ----------------------------------------------------------------------------------
    def input(self, buttons, start: float, end: float) -> None:
        self.intervals.append(Interval(start, end, frozenset(buttons)))

    def process(self) -> None:
        while self._processed < len(self.intervals):
            interval = self.intervals[self._processed]
            self._processed += 1
            self._step(interval)

    def _log(self, at: float, text: str) -> None:
        self.menu_log.append((at, text))

    def _step(self, iv: Interval) -> None:
        start, end, buttons = iv.start, iv.end, iv.buttons
        if self.state == "closed":
            if self.combo <= buttons and end - start >= self.COMBO_POLL_S:
                if self.ignore_next_combo:
                    self.ignore_next_combo -= 1
                    self._app_input(iv)
                    return
                self.state = "main"
                self.pause("menu", start + self.COMBO_POLL_S)
                self._log(start, "open")
            else:
                self._app_input(iv)
            return
        if self.state == "shooting":
            if end <= self.write_end:
                self._log(start, "ignored-during-write")
                return
            start = max(start, self.write_end)
            self.state = "result"
        if self.state == "result":
            if "B" in buttons:
                self.state = "main"
                self._log(start, "result->main")
            return
        if self.state == "main":
            if "A" in buttons and end - start >= 0.05:
                self._begin_shot(start + self.timing.detect)
            elif "B" in buttons and self.b_closes:
                self.state = "closed"
                self.resume("menu", end + 0.05)
                self._log(end, "closed")

    def _begin_shot(self, t_a: float) -> None:
        timing = self.timing
        top = t_a + timing.top
        bot = top + timing.bot
        self.write_end = bot + timing.write
        stem = self.stem_at(top)
        self.shot_files[f"{SHOT_DIR}/{stem}_top.bmp"] = (top, self.top_img)
        self.shot_files[f"{SHOT_DIR}/{stem}_bot.bmp"] = (bot, self.bot_img)
        if self.slider_up:
            self.shot_files[f"{SHOT_DIR}/{stem}_top_right.bmp"] = (bot, self.top_img)
        self.state = "shooting"
        self.pending_shots.append((self.write_end, stem))
        self._log(t_a, "shot")

    def last_shot(self, at: float) -> tuple[int, str]:
        """(published count, name).  The test app lists the folder once a second and is frozen while the
        menu is open, so a shot is published ``scan_delay_s`` after the menu resumes, never while it is open."""
        count, name = 0, ""
        for write_end, stem in self.pending_shots:
            resumes = [end for _start, end in self.pauses if end is not None and end >= write_end]
            if resumes and at >= resumes[0] + self.scan_delay_s:
                count, name = count + 1, stem + "_top.bmp"
        return count, name

    def _app_input(self, iv: Interval) -> None:
        if not self.app_in_front:                 # the app crashed or was closed: something else gets the keys
            return
        now = frozenset(iv.buttons)
        for name in sorted(now - self._prev_app_buttons):
            self._press_count += 1
            if (self._press_count - 1) in self.drop_press_indexes:
                self._dropped_names.add(name)
                continue
            self.app_edges.append((iv.start, name, "down"))
        for name in sorted(self._prev_app_buttons - now):
            if name in self._dropped_names:
                self._dropped_names.discard(name)
                continue
            self.app_edges.append((iv.start, name, "up"))
        self._prev_app_buttons = now

    def edges_csv(self) -> bytes:
        lines = ["ms,frame,input,edge"]
        for at, name, edge in self.app_edges:
            lines.append(f"{self.console_ms(at) & 0xFFFFFFFF},{self.g_frame(at)},{name},{edge}")
        return ("\n".join(lines) + "\n").encode()

    # ---- file system view ---------------------------------------------------------------------------
    def read_path(self, path: str):
        """Returns bytes, 'dir' or None."""
        self.process()
        now = self.clock.mono()
        if path == EDGES_PATH:
            return self.edges_csv()
        if path in self.files:
            return self.files[path]
        if path in self.dirs:
            return "dir"
        entry = self.shot_files.get(path)
        if entry and entry[0] <= now and path not in self.unlinked:
            return entry[1]
        return None


class FakeGuard:
    """Stands in for threeds_mcp.guardclient: plays on the virtual clock and feeds the console."""

    def __init__(self, clock: FakeClock, console: FakeConsole, *, latency: float = 0.004):
        self.clock, self.console, self.latency = clock, console, latency
        self.plays: list[list[dict]] = []
        self.aborts = 0
        self.fail_next = 0
        self.idle = True
        self.unreachable = False

    def status(self) -> dict:
        if self.unreachable:
            return {"ok": False, "reachable": False, "error": "guard unreachable"}
        return {"ok": True, "reachable": True, "host": "127.0.0.1", "lease_s": 3600.0, "playing": not self.idle,
                "tail": False, "send_errors": 0, "last_actions": []}

    def play(self, script: list[dict]) -> PlayResult:
        try:
            to_steps(script)          # B's real validation, via the same dict->Step adapter the probes use
        except ScriptError as exc:
            return PlayResult(False, f"invalid script: {exc}")
        self.plays.append(script)
        if self.fail_next:
            self.fail_next -= 1
            return PlayResult(False, "refused")
        t = self.clock.mono() + self.latency
        sent = []
        for step in script:
            duration = max(1, math.ceil(step["ms"] / (1000.0 / 60.0))) * TICK_S
            sent.append(t * 1000.0)
            self.console.input(step.get("buttons", []), t, t + duration)
            t += duration
        self.clock.advance_to(t)
        return PlayResult(True, "", sent, self.clock.wall(), self.clock.mono())

    def abort(self) -> dict:
        self.aborts += 1
        return {"ok": True}


# ================================ the RSP stub ====================================================
class FakeStub:
    """A Luma-like GDB stub on loopback, with Luma's vFile behaviour and a rule-7 tripwire."""

    def __init__(self, console: FakeConsole, clock: FakeClock, *, rtt: float = 0.002, open_limit: int = 32):
        self.console, self.clock, self.rtt, self.open_limit = console, clock, rtt, open_limit
        self.violations: list[str] = []
        self.log: list[str] = []
        self.connections = 0
        self.max_opens_seen = 0
        self.attached = False
        self.halted_at: float | None = None
        # Phase 2 errata: more than the test app can run.  ``others`` = running apps other than the test app
        # (name -> pid); ``title_names`` maps a title id to a process name for vRun (empty: every title is the test
        # app, as before); a vRun while anything runs is refused like Luma's (A2) unless ``refuse_vrun_when_busy`` is off.
        self.others: dict[str, int] = {}
        self.title_names: dict[str, str] = {}
        self.attached_name: str | None = None
        self.vrun_log: list[str] = []
        self.kill_log: list[str] = []
        self.refuse_vrun_when_busy = True
        self.vrun_spawns: list[str] = []          # extra processes that appear together with a vRun'd app
        self.vrun_spawns: list[str] = []          # extra processes that appear together with a vRun'd app
        self.threads: list[threading.Thread] = []
        self._live: set[socket.socket] = set()     # open connections; guarded by _live_lock with their close
        self._live_lock = threading.Lock()
        self.listener = LoopbackListener(self._accepted, backlog=8, reuse_addr=True)
        self.port = self.listener.port

    def close(self) -> None:
        """Stop accepting (see LoopbackListener), then end this test's open connections and their threads, so
        nothing of this rig is left serving once the test is over."""
        self.listener.close()
        with self._live_lock:
            for conn in self._live:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        for thread in self.threads:
            if thread is not threading.current_thread():
                thread.join(2.0)

    def _accepted(self, conn: socket.socket) -> None:
        self.connections += 1
        with self._live_lock:
            self._live.add(conn)
        thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
        thread.start()
        self.threads.append(thread)

    # ---- paths ---------------------------------------------------------------------------------------
    @staticmethod
    def norm(path: str) -> str:
        return path.rstrip("/") if path != "sdmc:/" else path

    def _stat(self, path: str):
        return self.console.read_path(self.norm(path))

    # ---- server loop ---------------------------------------------------------------------------------
    def _serve(self, conn: socket.socket) -> None:
        state = {"no_ack": False, "pending_noack": False, "opens": 0, "fds": {}, "next_fd": 3, "stat": set()}
        buf = bytearray()
        conn.settimeout(10)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # no Nagle stalls on Linux loopback

        def need() -> None:
            chunk = conn.recv(65536)
            if not chunk:
                raise EOFError
            buf.extend(chunk)

        try:
            while True:
                while not buf:
                    need()
                lead = buf[0]
                if lead in (0x2B, 0x2D):
                    if state["no_ack"]:
                        self.violations.append("stray ack in NoAck mode")
                        return
                    del buf[0]
                    if state["pending_noack"]:
                        state["no_ack"], state["pending_noack"] = True, False
                    continue
                if lead != 0x24:
                    del buf[0]
                    continue
                while b"#" not in buf or len(buf) < buf.index(b"#") + 3:
                    need()
                end = buf.index(b"#")
                if end >= luma.RECV_BUFFER:
                    return  # net.c:228-232: the '#' lies outside Luma's 1028-byte receive buffer; the connection is dropped
                payload, got = bytes(buf[1:end]), int(bytes(buf[end + 1:end + 3]), 16)
                del buf[:end + 3]
                if got != checksum(payload):
                    conn.sendall(b"-")
                    continue
                if not state["no_ack"]:
                    conn.sendall(b"+")
                self.clock.advance(self.rtt)
                reply = self._handle(payload, state)
                if reply is not None:
                    conn.sendall(frame(reply))
        except (OSError, ValueError, EOFError):
            return
        finally:
            with self._live_lock:              # never closed while close() shuts it down (no fd reuse race)
                self._live.discard(conn)
                conn.close()

    # ---- handlers ---------------------------------------------------------------------------------------
    def _handle(self, payload: bytes, state: dict) -> bytes | None:
        text = payload.decode(errors="replace") if not payload.startswith(b"vFile:pwrite") else "vFile:pwrite"
        self.log.append(text[:60])
        if payload.startswith(b"qSupported"):
            return b"PacketSize=400;qXfer:features:read+;qXfer:osdata:read+;QStartNoAckMode+;multiprocess+;swbreak+"
        if payload == b"QStartNoAckMode":
            state["pending_noack"] = True
            return b"OK"
        if payload == b"!":
            return b"OK"
        if payload.startswith(b"qXfer:osdata:read:"):
            return self._osdata(payload)
        if payload.startswith(b"vAttach;"):
            pid = int(payload[len(b"vAttach;"):].decode(), 16)
            self.attached_name = next((n for n, p in self._process_table() if p == pid), None)
            self.attached, self.halted_at = True, self.clock.mono()
            self.console.pause("gdb", self.halted_at)
            return b"S05"
        if payload.startswith(b"vRun;"):
            title = bytes.fromhex(payload[len(b"vRun;"):].decode().split(";")[0]).decode()
            self.vrun_log.append(title)
            name = self.title_names.get(title, TEST_NAME) if not self.title_names else self.title_names.get(title)
            busy = self.console.process_alive or bool(self.others)
            if name is None or (busy and self.refuse_vrun_when_busy):
                return b"E01"
            if name == TEST_NAME:
                self.console.process_alive = True
            else:
                self.others[name] = 100 + len(self.vrun_log)
            for extra in self.vrun_spawns:
                self.others[extra] = 700 + len(self.others)
            self.attached_name = name
            self.attached, self.halted_at = True, self.clock.mono()
            self.console.pause("gdb", self.halted_at)
            return b"S05"
        if payload == b"c":
            self.console.resume("gdb", self.clock.mono())
            return None
        if payload in (b"D", b"k"):
            self.console.resume("gdb", self.clock.mono())
            if payload == b"k":
                self.kill_log.append(str(self.attached_name))
                if self.attached_name in self.others:
                    del self.others[self.attached_name]
                elif self.attached_name in (TEST_NAME, None):
                    self.console.process_alive = False
            self.attached, self.attached_name = False, None
            return b"OK"
        if payload.startswith(b"m"):
            return self._memory(payload)
        if payload.startswith(b"vFile:"):
            return self._vfile(payload, state)
        return b""

    def _process_table(self) -> list[tuple[str, int]]:
        table = [(TEST_NAME, 42)] if self.console.process_alive else []
        return table + list(self.others.items()) + [("menu", 11)]

    def _osdata(self, payload: bytes) -> bytes:
        _, _, rest = payload.decode().partition("osdata:read:")
        annex, _, window = rest.rpartition(":")
        offset, length = (int(x, 16) for x in window.split(","))
        if annex == "":
            xml = ('<osdata type="types"><item><column name="type">processes</column></item>'
                   '<item><column name="type">cfwversion</column></item></osdata>')
        elif annex == "processes":
            items = "".join(f'<item><column name="pid">{pid}</column><column name="command">{name}</column></item>'
                            for name, pid in self._process_table())
            xml = f'<osdata type="processes">{items}</osdata>'
        else:
            xml = '<osdata type="cfwversion"><item><column name="version">Luma3DS v13.4</column></item></osdata>'
        data = xml.encode()
        piece = data[offset:offset + length]
        return (b"l" if offset + length >= len(data) else b"m") + escape(piece)

    def _memory(self, payload: bytes) -> bytes:
        address, length = (int(x, 16) for x in payload[1:].decode().split(","))
        if not self.console.process_alive:
            return b"E01"                    # Luma: the attached process is gone
        if length > 512:
            return b"E01"
        now = self.clock.mono()
        if G_FRAME_ADDR <= address < G_FRAME_ADDR + 8:
            self.console.process()
            blob = struct.pack("<II", self.console.g_frame(now), self.console.g_ms(now))
            return blob[address - G_FRAME_ADDR:][:length].hex().encode()
        if G_LOSS_ADDR <= address < G_LOSS_ADDR + 20:
            blob = struct.pack("<5I", *self.console.loss)
            return blob[address - G_LOSS_ADDR:][:length].hex().encode()
        if G_LAST_SHOT_ADDR <= address < G_LAST_SHOT_ADDR + 44:
            self.console.process()
            count, name = self.console.last_shot(now)
            blob = struct.pack("<I", 2 * count) + name.encode().ljust(40, b"\0")
            return blob[address - G_LAST_SHOT_ADDR:][:length].hex().encode()
        return b"E14"

    # ---- vFile --------------------------------------------------------------------------------------------
    def _wire_path(self, hex_path: str) -> tuple[str | None, int | None]:
        """(card path, errno): FS wants a path starting with ``/`` and without ``:`` (tio.c:165-184, Azahar path_parser.cpp:20,28)."""
        wire = bytes.fromhex(hex_path).decode()
        errno = luma.wire_path_errno(wire)
        return (None, errno) if errno else (self.norm(luma.wire_to_card(wire)), None)

    def _vfile(self, payload: bytes, state: dict) -> bytes:
        op, _, args = payload[len(b"vFile:"):].partition(b":")
        op = op.decode()
        if op not in luma.TIO_OPS:
            return b""  # tio.c:517-526 -> GDB_HandleUnsupported -> empty (gdb.c:191-194); `vFile:stat` lands here
        if op == "fstat":  # tio.c:380-390: `fstat` is the PATH stat (hex path), not a descriptor stat
            path, errno = self._wire_path(args.decode())
            if errno:
                return luma.reply_errno(errno)
            if self._stat(path) is None:
                state["stat"].discard(path)
                return luma.reply_errno(luma.ENOENT)
            state["stat"].add(path)
            return luma.STAT_REPLY
        if op == "open":
            hex_path, flags, _mode = args.decode().split(",")
            flags = int(flags, 16)
            if state["opens"] >= min(luma.MAX_TIO_OPEN_FILE, self.open_limit):
                return luma.reply_errno(luma.EMFILE)  # tio.c:223: the count is never decremented by a close
            path, errno = self._wire_path(hex_path)
            if errno:
                return luma.reply_errno(errno)
            parent = path.rsplit("/", 1)[0]
            if path not in state["stat"] and not (flags & 0x200 and parent in state["stat"]):
                self.violations.append(f"open without a fresh successful stat on this connection: {path}")
            # Luma's stat has no size, so a size is a read probe; only a write-open of a held log is a violation now
            if self.console.app_holds_files and flags & 0xE01 and path in (EDGES_PATH, "sdmc:/3ds-mcp/testapp/frames.csv"):
                self.violations.append(f"open of a file the running test app holds open: {path}")
            if self.console.read_path(path) == "dir":
                self.violations.append(f"open of a directory: {path}")  # on Luma a failed open that leaks a handle (tio.c:271-273)
                return luma.reply_errno(luma.ENOENT)
            state["stat"].discard(path)
            content = self.console.read_path(path)
            if content is None and not flags & 0x200:
                return luma.reply_errno(luma.ENOENT)
            state["opens"] += 1
            self.max_opens_seen = max(self.max_opens_seen, state["opens"])
            if flags & 0x400 or content is None:
                self.console.files[path] = b""
            fd = state["next_fd"]
            state["next_fd"] += 1
            state["fds"][fd] = path
            return b"F%x" % fd
        if op == "close":
            if int(args, 16) not in state["fds"]:
                return luma.reply_errno(luma.EBADF)
            state["fds"].pop(int(args, 16), None)
            return b"F0"
        if op == "pread":
            fd, count, offset = (int(x, 16) for x in args.decode().split(","))
            if fd not in state["fds"]:
                return luma.reply_errno(luma.EBADF)
            data = self.console.read_path(state["fds"][fd])
            return luma.pread_reply(data if isinstance(data, bytes) else b"", offset, count)
        if op == "pwrite":
            head, _, body = args.partition(b",")
            offset_hex, _, raw = body.partition(b",")
            fd, offset = int(head, 16), int(offset_hex, 16)
            if fd not in state["fds"]:
                return luma.reply_errno(luma.EBADF)
            data = unescape(raw)
            path = state["fds"][fd]
            current = bytearray(self.console.files.get(path, b""))
            current[offset:offset + len(data)] = data
            self.console.files[path] = bytes(current)
            return b"F%x" % len(data)
        if op == "unlink":
            path, errno = self._wire_path(args.decode())
            if errno:
                return luma.reply_errno(errno)
            if path not in state["stat"]:
                self.violations.append(f"unlink without a fresh successful stat: {path}")
            state["stat"].discard(path)
            self.console.unlinked.append(path)
            self.console.files.pop(path, None)
            return b"F0"
        return b"F0;" if op == "readlink" else b"F0"  # readlink / setfs: tio.c's stubs


# ================================ FTP / FBI / IR ====================================================
class FakeFtp:
    """Just enough FTP for ftplib: USER, PASS, TYPE, PASV, STOR, RETR, DELE, NLST, CWD, QUIT."""

    def __init__(self, console: FakeConsole):
        self.console = console
        self.store: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.listener = LoopbackListener(self._accepted, backlog=2)
        self.port = self.listener.port

    def close(self) -> None:
        self.listener.close()

    def _accepted(self, conn: socket.socket) -> None:
        threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn: socket.socket) -> None:
        reader = conn.makefile("rb")
        conn.sendall(b"220 fake ftpd\r\n")
        data_listener: socket.socket | None = None
        try:
            for raw in reader:
                line = raw.decode().strip()
                self.commands.append(line)
                cmd, _, arg = line.partition(" ")
                cmd = cmd.upper()
                if cmd == "USER":
                    conn.sendall(b"331 ok\r\n")
                elif cmd == "PASS":
                    conn.sendall(b"230 in\r\n")
                elif cmd in ("TYPE", "CWD", "NOOP"):
                    conn.sendall(b"200 ok\r\n")
                elif cmd == "PASV":
                    data_listener = socket.socket()
                    data_listener.bind(("127.0.0.1", 0))
                    data_listener.listen(1)
                    port = data_listener.getsockname()[1]
                    conn.sendall(b"227 Entering Passive Mode (127,0,0,1,%d,%d)\r\n" % (port >> 8, port & 255))
                elif cmd in ("STOR", "RETR", "NLST") and data_listener:
                    conn.sendall(b"150 go\r\n")
                    data, _ = data_listener.accept()
                    if cmd == "STOR":
                        chunks = []
                        while chunk := data.recv(65536):
                            chunks.append(chunk)
                        self.store[arg] = b"".join(chunks)
                    elif cmd == "RETR":
                        data.sendall(self.store.get(arg, b""))
                    else:
                        names = sorted(n.rsplit("/", 1)[1] for n in self.console.shot_files) + ["other-private-file.txt"]
                        data.sendall(("\r\n".join(names) + "\r\n").encode())
                    data.close()
                    data_listener.close()
                    data_listener = None
                    conn.sendall(b"226 done\r\n")
                elif cmd == "DELE":
                    self.store.pop(arg, None)
                    conn.sendall(b"250 gone\r\n")
                elif cmd == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"502 no\r\n")
        finally:
            conn.close()


class FakeFbi:
    """Listens on loopback like FBI's Receive URL(s) view: u32 big-endian length, then the bytes.

    ``fetch``: like the console, download each pushed URL (from a thread).  ``ack``: keep the connection open
    and send one ack byte when the install action ends (after the download on Yes, at once on No), as FBI does
    (Phase 2 A10).  ``gated``: wait for the operator (:meth:`release`) before acting on a push, so a test can
    model "the user answers the prompt later"; ``release("yes")`` fetches, ``release("no")`` does not."""

    def __init__(self, fetch: bool = False, *, ack: bool = False, gated: bool = False):
        self.received: list[bytes] = []
        self.fetch = fetch          # True: like the console, download each pushed URL (from a thread)
        self.ack, self.gated = ack, gated
        self.answers: queue.Queue = queue.Queue()
        self.acks_sent: list[str] = []         # "yes" / "no" per push that was acked
        self.fetches: list[str] = []           # URLs actually fetched
        self.listener = LoopbackListener(self._accepted, backlog=2)
        self.port = self.listener.port

    def close(self) -> None:
        self.listener.close()

    def release(self, answer: str = "yes") -> None:
        """The user answers the prompt (gated mode)."""
        self.answers.put(answer)

    def _accepted(self, conn: socket.socket) -> None:
        if self.ack or self.gated:
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()
            return
        with conn:
            try:
                body = self._read_push(conn)
            except ConnectionError:
                return                            # a port probe (banner check): connected and left
            self.received.append(body)
            if self.fetch:
                threading.Thread(target=self._download, args=(body.decode().strip(),), daemon=True).start()

    @staticmethod
    def _read_push(conn: socket.socket) -> bytes:
        head = b""
        while len(head) < 4:                         # recv may return fewer bytes under load
            piece = conn.recv(4 - len(head))
            if not piece:
                raise ConnectionError("push closed before its length")
            head += piece
        (length,) = struct.unpack(">I", head)
        body = b""
        while len(body) < length:
            piece = conn.recv(length - len(body))
            if not piece:
                raise ConnectionError("push closed mid-body")
            body += piece
        return body

    def _session(self, conn: socket.socket) -> None:
        with conn:
            try:
                body = self._read_push(conn)
            except ConnectionError:
                return                            # a port probe (banner check): connected and left
            self.received.append(body)
            answer = "yes"
            if self.gated:
                try:
                    answer = self.answers.get(timeout=30)
                except queue.Empty:
                    return
            if answer == "yes" and self.fetch:
                self.fetches.append(body.decode().strip())
                self._download(body.decode().strip())
            if self.ack:
                self.acks_sent.append(answer)     # before the byte: a client that got the ack sees it logged
                try:
                    conn.sendall(b"\x00")
                except OSError:
                    self.acks_sent.pop()

    @staticmethod
    def _download(url: str) -> None:
        import urllib.request
        try:
            with urllib.request.urlopen(url, timeout=10) as reply:
                while reply.read(65536):
                    pass
        except OSError:
            pass


class IrReceiver:
    """A loopback UDP socket standing in for the console's InputRedirection port."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]

    def drain(self) -> list[bytes]:
        packets = []
        while True:
            try:
                packets.append(self.sock.recv(64))
            except (TimeoutError, socket.timeout):
                return packets

    def close(self) -> None:
        self.sock.close()


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


@dataclass
class Rig:
    """Everything a test needs, wired together."""

    clock: FakeClock
    console: FakeConsole
    stub: FakeStub
    guard: FakeGuard
    extras: list = field(default_factory=list)
    ports_open: dict = field(default_factory=dict)

    def connect(self, host, port, timeout):
        """Replacement for socket.create_connection: any GDB port maps to the one fake stub.  One client per
        port at a time (Luma answers a port that is in use with a closed connection): a second one is a violation."""
        if self.ports_open.get(port):
            self.stub.violations.append(f"second simultaneous connection to port {port}")
        rig = self

        class Tracked(socket.socket):
            def close(self_inner):
                if not getattr(self_inner, "_released", False):
                    self_inner._released = True
                    rig.ports_open[port] = max(0, rig.ports_open.get(port, 0) - 1)
                super().close()

        sock = Tracked(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # no Nagle stalls on Linux loopback
        sock.connect(("127.0.0.1", self.stub.port))
        self.ports_open[port] = self.ports_open.get(port, 0) + 1
        return sock

    def close(self) -> None:
        self.stub.close()
        for extra in self.extras:
            extra.close()
