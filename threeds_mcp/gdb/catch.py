"""A catch run: one RSP connection kept attached to a launched app so a crash is caught, not shown (KIT-PLAN 2.K1, R1, R2).

``CatchSession`` owns the stream from the handover on. Its ONE reader task is the only reader of the socket (R1.4 (f)): it
sorts each packet (``O`` to the log, ``F`` to the narrow HIO handler, stop replies to the stop handling, ``W``/``X`` to the end,
anything else to the one request waiting). Requests go out through ``request`` only, under the send lock, after ``_send``'s
packet check (R2.5). Every loss latches unless the resume proof shows the app moved (R1.4 (c)). The session imports nothing from
``client.py``; the client hands it callables (``latch``, ``proof``, ``lock``) so the two stay testable apart. The symbolizer is
K1-B's: ``symbolize`` is an optional hook until then.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import json
import re
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple

import anyio
import anyio.abc
import anyio.from_thread
import anyio.lowlevel

from threeds_mcp.gdb import catchfiles, catchrecord
from threeds_mcp.gdb.rsp import (
    MEM_READ_MAX,
    OSDATA_CHUNK,
    OSDATA_MAX_BYTES,
    OSDATA_MAX_CHUNKS,
    FileIo,
    RspError,
    RspReplyError,
    RspStream,
    Stop,
    decode_memory,
    is_stop_reply,
    parse_file_io,
    parse_memory_map_xml,
    parse_memregions,
    parse_output,
    parse_stop,
    parse_threads_xml,
    unescape,
)
from threeds_mcp.gdb.rsp import _FUNC_RE  # noqa: PLC2701 - the one name pattern of an F request
from threeds_mcp.gdb.stops import STAYS_STOPPED, WIDENING_KINDS, StopKind, classify
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

CATCH_DEFAULT: Final = False  # R1.1: opt in until the H3 sitting; the flip is its own commit
_H = r"[0-9a-fA-F]+"
_TID = rf"p{_H}\.{_H}"
#: R2.5: the WHOLE packets the catch connection may send, one pattern each (``packet_allowed``); anything else is REFUSED
#: ``catch_packet``. Whole, not heads: ``c<addr>`` sets the PC (Luma debug.c:224-264), so only a bare ``c`` is on the list.
#: Z/z are not on it: ``packet_allowed(..., breaks=True)`` adds them for a session the K6 break tools opened.
CATCH_PACKET_PATTERNS: Final[tuple[str, ...]] = (
    r"\?", r"!", r"\x03", r"c", r"g", r"D", rf"D;{_H}", rf"vKill;{_H}", rf"vAttach;{_H}", rf"vRun(?:;{_H})*",
    r"vCont;c", rf"Hg(?:{_TID}|-?{_H})", rf"Hc(?:{_TID}|-?{_H})", rf"p{_H}", rf"m{_H},{_H}",
    r"qSupported(?::[A-Za-z0-9_+.;=-]*)?", r"qfThreadInfo", r"qsThreadInfo",
    rf"qXfer:(?:osdata|threads|memory-map):read:[A-Za-z0-9_.-]*:{_H},{_H}",
    rf"F-?{_H}(?:,{_H})?(?:,C)?",
    r"qRcmd,6765746d656d726567696f6e73",  # R2.5a: ``getmemregions`` and nothing else (never ``toggleextmemaccess``)
)  # fmt: skip
_ALLOWED_RE: Final = re.compile("|".join(f"(?:{p})" for p in CATCH_PACKET_PATTERNS))
#: K6 (R3): the break and watch packets, allowed only on a session whose break tools passed the build-record check
_POINT_RE: Final = re.compile(rf"[Zz][0234],{_H},{_H}")  # N3: Luma answers Z1/z1 empty, so they never go
#: C1-B (bug 4): the one register write the catch connection may send, the pc (register ``f``) as 4 little-endian bytes (Luma regs.c:121-129).
#: Not in ``CATCH_PACKET_PATTERNS``: only ``packet_allowed(..., pc_write=True)``, which the session sets inside ``step_past_svcbreak``.
_PC_WRITE_RE: Final = re.compile(r"Pf=[0-9a-f]{8}")
SVC_ARM: Final = 0xEF00003C  # ``svc 0x3c`` (svcBreak), ARM
SVC_THUMB: Final = 0xDF3C  # the same, Thumb
USER_BREAK: Final = 2  # USERBREAK_USER: r0 of svcBreak when the app means to continue (0 is a panic, 1 an assert)
STOPPED_EXITS: Final = "svcBreak: n3ds_continue or n3ds_catch_end; our breakpoint: n3ds_step_over_break; fault: close it from HOME, or hold power (a faulted app is never detached)"
#: LF-7 ruling Q2: the stops a next_app session may detach before a close. A fault (and any other stop) is never detached: ``D`` would run the faulting instruction again.
DETACHABLE_STOPS: Final = frozenset({"breakpoint", "svcbreak", "interrupt"})
SVC_WATCH_S: Final = 0.3  # how long a continue past a svcBreak watches for a new stop
GETMEMREGIONS: Final = "qRcmd,6765746d656d726567696f6e73"
STACK_READ_MAX: Final = 0x4000  # R2.2: at most 16 KiB from a thread's sp upward
HIO_WRITE_MAX: Final = 4096  # R2.3
HIO_EUNKNOWN: Final = "F-1,270f"  # errno 9999 (EUNKNOWN) in GDB's File-I/O errno table; it has no ENOSYS (S2). Luma maps it (hio.c)
READER_POLL_S: Final = 0.05  # also how soon the reader serves an F request a read held back (N-K1-4)
LOG_TAIL: Final = 2000
LOG_LINE_MAX: Final = 512
LOG_FILE_MAX: Final = 8 * 1024 * 1024
KEEPALIVE: Final = (10, 5, 3)  # TCP_KEEPALIVE idle s, interval s, count: a silent Wi-Fi drop is seen in about 25 s (R1.4 (c))
G_HEX_CHARS = 17 * 8  # r0-r12, sp, lr, pc, cpsr: 17 words (N4)
THREAD_LIST_MAX_PACKETS = 16
SAMPLE_REFRESH_EVERY: Final = 50  # B3: a sample run re-reads the thread list and the memory map every this many samples
SAMPLE_THREADS_MAX: Final = 16  # B3: the stop thread plus at most 15 others are read in one sample
_THREAD_ID = re.compile(r"p[0-9a-fA-F]+\.[0-9a-fA-F]+")
_THREAD_LIST = re.compile(r"^m((?:p[0-9a-fA-F]+\.[0-9a-fA-F]+,?)+)$")


#: LF-4: a session on Luma's next-application port (BASE+3, ``mode="next_app"``) never sends these: ``!`` (Luma answers it empty
#: outside BASE..BASE+2), ``vKill`` (an application is ended by APP_CLOSE, never ``k``/``vKill``), ``vAttach`` and ``vRun``.
_NEXT_APP_BLOCKED: Final = re.compile(rf"!|vKill;{_H}|vAttach;{_H}|vRun(?:;{_H})*")
NEXT_APP: Final = "next_app"
NEXT_APP_EXIT_WAIT_S: Final = 8.0  # APP_CLOSE of a stopped app: how long ``W``/``X`` may take on BASE+3 (PLAN 5, close state table)


def packet_allowed(packet: bytes | str, breaks: bool = False, pc_write: bool = False, mode: str = "vrun") -> bool:
    """R2.5: True when the whole packet matches one of ``CATCH_PACKET_PATTERNS``; ``Z``/``z`` also when ``breaks`` (K6); the
    one ``Pf=<8 hex>`` pc write also when ``pc_write`` (C1-B, only inside ``step_past_svcbreak``). ``mode="next_app"`` (LF-4) drops
    ``!``, ``vKill``, ``vAttach`` and ``vRun``."""
    text = packet.decode("latin-1") if isinstance(packet, bytes) else packet
    if mode == NEXT_APP and _NEXT_APP_BLOCKED.fullmatch(text) is not None:
        return False
    if pc_write and _PC_WRITE_RE.fullmatch(text) is not None:
        return True
    if breaks and _POINT_RE.fullmatch(text) is not None:
        return True
    return _ALLOWED_RE.fullmatch(text) is not None


def packet_head(packet: bytes | str) -> str:
    """The head ``CATCH_PACKETS`` is checked against: ``qXfer:<object>``, ``vCont;c``, ``Z``/``z`` plus the kind digit, the
    ``v``/``q`` command name, ``Hg``/``Hc``, or the first character."""
    text = packet.decode("latin-1") if isinstance(packet, bytes) else packet
    if text.startswith("qXfer:"):
        return ":".join(text.split(":", 2)[:2])
    if text.startswith("vCont;"):
        return text[:7]
    if text[:1] in ("Z", "z"):
        return text[:2]
    if text[:2] in ("Hg", "Hc"):
        return text[:2]
    if text[:1] in ("v", "q"):
        return re.split(r"[;:]", text, maxsplit=1)[0]
    return text[:1]


def _mapping_end_in(regions: list[Any] | tuple[Any, ...] | None, sp: int) -> int | None:
    """The end of the region of ``regions`` that holds ``sp`` (a local lookup, no packet)."""
    for region in regions or ():
        if region.start <= sp < region.start + region.length:
            return region.start + region.length
    return None


def _is_hio_request(packet: bytes) -> bool:
    """A stop-time ``F`` packet is a request when its name (up to the first comma) is a ``parse_file_io`` function name, so
    ``Fclose`` and ``Ffstat`` are requests and ``F5`` or ``F-1,9`` are not."""
    return _FUNC_RE.fullmatch(packet[1:].split(b",", 1)[0].decode("latin-1")) is not None


def set_keepalive(sock: socket.socket) -> None:
    """The keepalive options of R1.4 (c) on a catch socket; an option the platform lacks is skipped (the others still apply)."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    idle, interval, count = KEEPALIVE
    for name, value in (("TCP_KEEPALIVE", idle), ("TCP_KEEPIDLE", idle), ("TCP_KEEPINTVL", interval), ("TCP_KEEPCNT", count)):
        option = getattr(socket, name, None)
        if option is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, option, value)


# ---- the log ----------------------------------------------------------------------------------------------------------
class CatchLog:
    """``<run>/catch/log.jsonl``, append-only, with an in-memory tail; lines capped, the file capped (R1, K1's CatchLog)."""

    KINDS: Final = ("debug", "stdout", "stderr", "stop", "note")

    def __init__(self, path: Path | None, *, wall: Callable[[], float] = time.time) -> None:
        self._path = path
        self._wall = wall
        self.tail: collections.deque[dict[str, Any]] = collections.deque(maxlen=LOG_TAIL)
        self.number = 0  # lines added, kept or not
        self.bytes = 0
        self.dropped = 0
        self._full_noted = False

    def add(self, kind: str, text: str) -> None:
        if kind not in self.KINDS:
            raise ValueError(f"unknown log kind {kind!r}")
        self.number += 1
        row = {"n": self.number, "kind": kind, "t": round(self._wall(), 3), "text": text[:LOG_LINE_MAX]}
        self.tail.append(row)
        if self._path is None:
            return
        line = json.dumps(row) + "\n"
        if self.bytes + len(line) > LOG_FILE_MAX:
            self.dropped += 1
            if not self._full_noted:
                self._full_noted = True
                line = json.dumps({"n": self.number, "kind": "note", "t": row["t"], "text": "log full: new output is counted, not kept"}) + "\n"
            else:
                return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(line)
            self.bytes += len(line)
        except OSError:
            self.dropped += 1

    def lines(self, kind: str = "all", tail: int = 200, since: int = 0) -> list[dict[str, Any]]:
        wanted = {"all": None, "stdout": {"stdout", "stderr"}, "debug": {"debug"}, "stops": {"stop"}}[kind]
        rows = [r for r in self.tail if r["n"] > since and (wanted is None or r["kind"] in wanted)]
        return rows[-max(1, min(tail, LOG_TAIL)) :]


# ---- the session ------------------------------------------------------------------------------------------------------
@dataclass
class Ended:
    why: str  # "asked", "exited", "lost: <text>", "another launch", "idle"
    kind: str = ""  # the stop kind at the end, "" when none
    latched: bool = False
    result: str = ""  # "failed" when a loss was proven harmless, "unknown" when latched
    reason: Reason | None = None  # a loss's reason code: catch_lost or catch_lost_stopped


_HEX_RE = re.compile(rb"(?:[0-9a-fA-F]{2})*")


def reply_fits(expect: str, packet: bytes) -> bool:
    """N-K1-3: does ``packet`` have the shape a request of kind ``expect`` wants? An ``E`` error reply and the empty reply
    ("not supported") fit every kind."""
    if not packet or (packet[:1] == b"E" and len(packet) == 3):
        return True
    if expect == "ok":
        return packet == b"OK"
    if expect == "hex":
        return _HEX_RE.fullmatch(packet) is not None
    if expect == "xfer":
        return packet[:1] in (b"m", b"l")
    return True


@dataclass(frozen=True)
class ThreadSample:
    """One thread of one sample: its id, the registers the profiler wants (pc, lr, sp, fp, cpsr), its stack window and an error text."""

    tid: str
    registers: dict[str, int] = field(default_factory=dict)
    stack: bytes = b""
    error: str = ""


@dataclass(frozen=True)
class SampleRead:
    """What ``CatchSession.sample_interrupted`` read (B3-S1a). ``outcome``: ``taken``, ``raced`` (a fault, svcBreak or breakpoint answered
    our interrupt or arrived mid-read; the stop is kept, no ``c``), ``no_thread`` (Luma answered with no current thread; halted on our
    own interrupt, no ``c``), ``ended`` (the app exited) or ``skipped`` (nothing was
    read: no ``\\x03`` went out, or it found the app halted on its own F request). It does no symbolizing and no unwinding."""

    outcome: str
    threads: tuple[ThreadSample, ...] = ()
    regions: tuple[Any, ...] | None = None  # the map the stack windows were clamped to (pass it back next time)
    regions_refreshed: bool = False
    thread_ids: tuple[str, ...] = ()  # the thread list in use in all mode (pass it back next time)
    stop_thread: str = ""
    halted_s: float = 0.0  # our side: from the \x03 send to the ``c`` send
    cut: bool = False  # ``may_read`` said no: the rest of the reads were skipped
    refresh_threads: bool = False  # a thread's ``g`` answered an error: pass an empty list next time to re-read the list
    threads_lost: int = 0
    kind: str = ""  # the stop kind behind a ``raced`` outcome


def _sample_registers(regs: dict[str, int]) -> dict[str, int]:
    """The registers a sample keeps: pc, lr, sp, cpsr, r0-r12 and ``fp`` (an alias of r11); a missing one is left out. Thumb code keeps
    its frame pointer in r7 and any callee-saved register can be a CFA base, so the unwinder gets them all (they come free in the reply;
    the plan reads the full set, sections 2.4 and 3)."""
    names = (("pc", "pc"), ("lr", "lr"), ("sp", "sp"), ("fp", "r11"), ("cpsr", "cpsr"), *((f"r{i}", f"r{i}") for i in range(13)))
    return {out: regs[src] for out, src in names if src in regs}


class Restop(NamedTuple):
    """A stop that came inside the watch after a continue past a svcBreak: its kind, its pc, and whether it is the same svcBreak."""

    kind: str
    pc: int | None
    same: bool

    def text(self) -> str:
        where = "?" if self.pc is None else f"{self.pc:#x}"
        return "the app re-stopped at the same svcBreak" if self.same else f"the app stopped again: {self.kind} at {where}"


class _StopOver(Exception):  # noqa: N818 - no error: the app was let go
    """The stop that a thread read belongs to is over. ``listed``: how many threads that stop had (0: not known)."""

    def __init__(self, listed: int) -> None:
        super().__init__(listed)
        self.listed = listed


class PointRefused(RspError):
    """The stub answered a ``Z`` or ``z`` with something but ``OK``; ``reply`` is its answer (``E10`` is Luma's -EBUSY)."""

    def __init__(self, text: str, reply: str) -> None:
        super().__init__(text)
        self.reply = reply


@dataclass
class _Waiter:
    expect: str  # "ok", "hex", "stop", "xfer", "any"
    event: anyio.Event = field(default_factory=anyio.Event)
    reply: bytes | None = None
    stopped: bytes | None = None  # a stop reply arrived while a non-stop reply was expected
    error: BaseException | None = None
    owed: bool = False  # counted in ``CatchSession._owed``: the request ended and its reply is still to come


class CatchSession:
    """See the module docstring. ``latch(reason, text)`` writes the durable latch (``Gate.latch_from_task`` bound to the console
    id); ``proof()`` is the resume proof (empty string when the app is proven running); ``lock`` is the client's ``_lock``."""

    def __init__(
        self,
        stream: RspStream,
        *,
        pid: int,
        name: str,
        console_id: str,
        latch: Callable[[Reason, str], Awaitable[None]],
        proof: Callable[[], Awaitable[str]],
        lock: anyio.Lock | None = None,
        run_dir: Path | None = None,
        record_dir: Path | None = None,
        timeout: float = 5.0,
        halt_budget: float = 2.0,
        touch: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        symbolize: Callable[[Stop, list[dict[str, Any]]], list[str]] | None = None,
        before: frozenset[int] = frozenset(),
        boot_count: int | None = None,
        wall: Callable[[], float] = time.time,
        on_lost: Callable[[], None] | None = None,
        mode: str = "vrun",
        close_app: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.application = False  # set by the client: the process is an SD application (title high word 00040000); see ``kill_allowed``
        self.host = False  # set by the client: the process is the homebrew host (manifest kind hbldr_host); its kill is the run's fence
        self.mode = mode  # "vrun" (BASE: vRun / vAttach) or "next_app" (BASE+3: Luma's debug-next port, LF-4)
        self._close_app = close_app  # next_app only: APP_CLOSE through the link (raises Refused/Failed/Unknown); the end of an app
        self._eof_expected = False  # next_app: a non-extended ``D`` is answered ``OK`` and then Luma closes the socket
        self.stream, self.pid, self.name, self.console_id = stream, pid, name, console_id
        self._latch, self._proof, self._lock = latch, proof, lock or anyio.Lock()
        self._run_dir, self._record_dir = run_dir, record_dir
        self._timeout, self._halt_budget, self._touch, self._clock = timeout, halt_budget, touch, clock
        self._symbolize = symbolize
        self._on_lost = on_lost  # sync; marks the arming's DISARM owed (N4, R1.11): never sends it
        self.before, self.boot_count = before, boot_count
        self.log = CatchLog(run_dir / "catch" / "log.jsonl" if run_dir else None, wall=wall)
        self.state = "running"  # running / stopped / ended
        self.kind: StopKind | None = None
        self.last_stop: Stop | None = None
        self.last_summary: dict[str, Any] = {}  # of the newest stop that was collected, whichever collect ended last
        self._summary_number = 0  # the number of the collect that wrote it
        self.ended: Ended | None = None
        self.any_z = False
        self._pc_write = False  # C1-B: set only inside ``step_past_svcbreak``; the one ``Pf=`` packet goes only then
        self.allow_breaks = False  # K6: set by the break tools after the build-record, text and limit checks; ``Z``/``z`` go only then
        self.points: dict[tuple[int, int, int], str] = {}  # (kind, address, size) -> label, for each Z that is set
        self.break_history: set[int] = set()  # N3: addresses a user breakpoint was set at in this session (cleared ones stay)
        self.point_bytes: dict[tuple[int, int, int], bytes] = {}  # SO1: the original bytes read at a breakpoint before its Z
        self._stop_serial = 0
        self._regions: tuple[int, list[Any], bool] | None = None
        self.disarm_owed = False
        self.loss_reported = False  # the loss's one UNKNOWN is its written latch (B1); set when the write failed and a tool raised it
        self._collect_number = 0  # the number of the newest collect: its ``stop-<n>.json``, after those already in the run folder
        self.stops_collected = 0  # collects that are done (explore waits for it); two can run at once, so it names no file
        self.hangs = 0  # K3: hang reports of this session (a count: the file has its own number)
        self.started = self.last_used = clock()
        self.heard = self.started  # when the console last sent anything on this session: the age of what ``status_line`` says
        self.sent: list[str] = []  # every whole packet sent (R2.5's test reads it)
        self._send_lock = anyio.Lock()  # one packet and its reply
        # The packets that share the stub's one selected thread (``Hg`` then ``g`` or ``Pf=``; a ``c`` clears it) or its one place in the
        # thread list. Always taken BEFORE ``_send_lock``, never inside itself; the reader takes neither, so a stop inside a group is served.
        self._group_lock = anyio.Lock()
        self._list_unfinished = False  # the stub may still hold the rest of a thread list (``_thread_info``)
        self._waiter: _Waiter | None = None
        self._owed = 0  # replies still to come for requests that ended without them: dropped in order, never the next request's answer
        self._interrupt_sent = False
        self._deferred: list[bytes] = []
        self._interrupt_held = False  # K3: a hang snapshot holds the app on our interrupt, so its stack reads pass the fence
        self._hold_deferred = False  # a read holds the app halted: deferred F requests are served after it resumes it
        # Our \x03 found the app already halted by its own F request. The answer to that request is then the only thing that resumes the
        # app (Luma gdb/hio.c GDB_HANDLER(HioReply)); a c would run it on without the answer.
        self._halted_on_request = False
        self._sample_n = 0  # B3: samples taken (the refresh clock)
        self._sample_cursor = 0  # B3: where the round-robin over the other threads goes on
        self._no_xfer_threads = False  # B3: the stub answered no ``qXfer:threads`` once; never asked again this session
        self._no_xfer_map = False  # the same for ``qXfer:memory-map``
        self._lost_started = False
        self._unhooks: list[Callable[[], None]] = []
        self._scope: anyio.CancelScope | None = None
        self._reader_gone = False  # N2: set when the reader task has ended (its group was cancelled at shutdown); requests then read inline

    def heard_age_s(self) -> float:
        return self._clock() - self.heard

    def status_line(self, wall: Callable[[], float] = time.time) -> str:
        """The ``n3ds_status`` / ``n3ds_catch_log`` line: ``catch: <app> running since <t>``, ``catch: <app> STOPPED on <kind> since <t>``
        or ``catch: <app> ended (<why>)``."""
        since = time.strftime("%H:%M:%S", time.localtime(wall() - (self._clock() - self.started)))
        if self.ended is not None:
            return f"catch: {self.name} ended ({self.ended.why})"
        if self.state == "stopped":
            return f"catch: {self.name} STOPPED on {self.kind or 'a stop'} since {since}"
        return f"catch: {self.name} running since {since}"

    # -- start and hooks --------------------------------------------------------------------------------------------------
    @property
    def stop_serial(self) -> int:
        """How many stops this session has handled; a continue's watch compares it to see a new one."""
        return self._stop_serial

    def start(self, spawn: Callable[..., Any]) -> None:
        """Start the reader on the server's task group (``spawn`` is ``task_group.start_soon``)."""
        spawn(self._reader)

    def add_unhook(self, remove: Callable[[], None]) -> None:
        """Register a hook remover (LinkWatch.subscribe, Link.add_status_observer); all run at the end (S5)."""
        self._unhooks.append(remove)

    def on_link_lost(self, why: str) -> None:
        """The ``LinkWatch.subscribe`` callback (sync): the loss is handled where it is found, on the session's own task."""
        self._lost_from_hook(f"link lost: {why}", link_only=True)

    def on_status(self, boot_count: int) -> None:
        """The ``Link.add_status_observer`` callback: a new boot count ends the session (a reboot, a sleep, the radio off)."""
        if self.boot_count is not None and boot_count != self.boot_count:
            self._lost_from_hook("the console rebooted (new boot count)", link_only=True)

    def status_observer(self, token: Any = None) -> Callable[[Any], None]:
        """N8: the callback for ``Link.add_status_observer``. The link calls it from a worker thread with a ``frames.Status``;
        ``on_status`` wants the boot count and the event loop, so the call hops to the loop (``token`` is that loop's anyio token)."""

        def observe(status: Any) -> None:
            anyio.from_thread.run_sync(self.on_status, status.boot_count, token=token)

        return observe

    def _lost_from_hook(self, why: str, *, link_only: bool) -> None:
        if self.ended is None and not self._lost_started and self._spawn is not None:
            self._spawn(self.lost, why, link_only)

    _spawn: Callable[..., Any] | None = None

    def bind_spawn(self, spawn: Callable[..., Any]) -> None:
        self._spawn = spawn

    # -- the one way to send ---------------------------------------------------------------------------------------------
    async def _send(self, packet: bytes | str) -> None:
        """R2.5's one check, then the bytes. ``Refused(catch_packet)`` before any byte goes out."""
        head = packet_head(packet)
        if not packet_allowed(packet, self.allow_breaks, self._pc_write, self.mode):
            raise Refused(Reason.CATCH_PACKET, f"the catch connection never sends {head!r}")
        self.sent.append(packet.decode("latin-1") if isinstance(packet, bytes) else packet)
        if head == "\x03":
            await self.stream.send_interrupt()
        else:
            await self.stream.send_frame(packet)

    async def request(self, packet: str, expect: str = "any", timeout: float | None = None) -> bytes:
        """Send ``packet`` and return the reply of kind ``expect``; a stop reply that comes first is handled as that stop and the
        request raises ``Failed(catch_stopped)`` (the packet went out, the state is known: stopped, no latch). A timeout is the session's loss."""
        self._mark_used()
        async with self._send_lock:
            if self.ended is not None:
                raise Unknown(Reason.CATCH_LOST, f"the catch session ended: {self.ended.why}")
            if self._reader_gone:
                return await self._request_without_reader(packet, timeout)
            await anyio.lowlevel.checkpoint_if_cancelled()  # a cancel that is already here owes no reply: nothing was sent
            waiter = self._waiter = _Waiter(expect)
            try:
                await self._send(packet)
                with anyio.fail_after(timeout or self._timeout):
                    await waiter.event.wait()
            except TimeoutError:
                await self.lose(f"no reply to {packet_head(packet)!r}")
                raise Unknown(Reason.CATCH_LOST, "a request to the caught app timed out") from None
            except RspError as exc:
                await self.lose(f"transport: {exc}")
                raise Unknown(Reason.CATCH_LOST, str(exc)) from exc
            except anyio.get_cancelled_exc_class():
                self._owe(waiter)  # also when the cancel came inside the send: one reply too many dropped ends UNKNOWN, one too few is wrong data
                raise
            finally:
                self._waiter = None
            if waiter.error is not None:
                raise waiter.error
            if waiter.stopped is not None:
                raise Failed(Reason.CATCH_STOPPED, "the app stopped while the request waited")  # K6-F: bytes went out, so FAILED, never REFUSED
            assert waiter.reply is not None  # noqa: S101
            return waiter.reply

    def _owe(self, waiter: _Waiter) -> None:
        """The request ends without its reply. Luma still answers it, in order (gdb/server.c GDB_DoPacket: one packet, one reply; the
        stop came from its monitor thread), so the next reply that is no stop, ``O`` or ``F`` belongs to it. Counted once per request."""
        if waiter.reply is None and not waiter.owed:
            waiter.owed = True
            self._owed += 1

    async def _request_without_reader(self, packet: str, timeout: float | None) -> bytes:
        """N2: the reader is gone (the server is shutting down), so nothing would wake a waiter: send and read the reply here."""
        try:
            with anyio.fail_after(timeout or self._timeout):
                return await self._inline(packet)
        except TimeoutError:
            await self.lose(f"no reply to {packet_head(packet)!r}")
            raise Unknown(Reason.CATCH_LOST, "a request to the caught app timed out") from None
        except RspError as exc:
            await self.lose(f"transport: {exc}")
            raise Unknown(Reason.CATCH_LOST, str(exc)) from exc

    async def lose(self, why: str, *, force_latch: bool = False) -> None:
        """``lost`` for a caller that may hold the client's lock (a tool waiting in ``request``): ``lost`` takes that lock to latch, so
        with it held the loss runs on its own task (``bind_spawn``) after the caller lets go, and the caller returns UNKNOWN first."""
        if self._spawn is not None and self._lock.locked():
            marked = self._mark_lost(why)  # N5: ended is set here, before the task exists, so no gap and no sleep(0)
            if marked is not None:

                async def later() -> None:
                    await self._lost_body(why, marked, False, force_latch)

                self._spawn(later)
            return
        await self.lost(why, force_latch=force_latch)

    def _mark_used(self) -> None:
        self.last_used = self._clock()
        if self._touch is not None:
            self._touch()

    def touch(self) -> bool:
        """Mark the session used without sending a packet (K23, rev2 B1): a soak recipe's pass calls it, so the idle end
        (``idle_check``) does not take a catch that is live but quiet. Also feeds the machine lock's touch. An ended session
        is left as it is and a session that is not running never revives: True only when the session was live and running."""
        if self.ended is not None or self.state != "running":
            return False
        self._mark_used()
        return True

    # -- the reader -------------------------------------------------------------------------------------------------------
    async def _reader(self) -> None:
        """The only reader of the socket. Cancellation passes; every other error is the session's loss, never the server's."""
        try:
            with anyio.CancelScope() as scope:
                self._scope = scope
                while self.ended is None:
                    if self._deferred and self._may_serve() and await self._serve_on_own_turn():
                        continue
                    packet = await self.stream.poll_packet(READER_POLL_S)
                    if packet is None:
                        continue
                    self.heard = self._clock()
                    if self._touch is not None:
                        self._touch()
                    await self._sort(packet)
        except RspError as exc:
            if not self._eof_expected:  # LF-4: the EOF after the ``OK`` of a next_app ``D`` is the detach, not a loss
                await self.lost(f"transport: {exc}")
        except Exception as exc:  # noqa: BLE001 - the whole point: no exception from the reader reaches the task group
            await self.lost(f"reader error: {type(exc).__name__}")
        finally:
            self._reader_gone = True

    async def _sort(self, packet: bytes) -> None:
        head = packet[:1]
        if head == b"O" and len(packet) % 2 == 1:
            with contextlib.suppress(RspError):
                self.log.add("debug", parse_output(packet))
            return
        if head == b"F" and _is_hio_request(packet):
            self._deferred.append(packet)  # served by ``_reader`` or ``_release`` as soon as ``_may_serve`` says so
            return
        if is_stop_reply(packet):
            await self._route_stop(packet)
            return
        if self._owed:
            self._owed -= 1
            self.log.add("note", f"late reply {packet[:24]!r} dropped: its request had ended")
            return
        waiter = self._waiter
        if waiter is not None and waiter.reply is None and waiter.stopped is None:
            if not reply_fits(waiter.expect, packet):  # N-K1-3: a reply of the wrong kind is a protocol break, the session's loss
                raise RspError(f"a {waiter.expect!r} reply was expected, got {packet[:12]!r}")
            waiter.reply = packet
            self._interrupt_sent = False  # S4: a waiter's reply ends the question the \x03 asked
            await self._release(waiter)
        else:
            self.log.add("note", f"unexpected packet {packet[:24]!r} dropped")

    async def _release(self, waiter: _Waiter) -> None:
        """Serve the F requests that arrived while a request waited, BEFORE the requester can send again, then wake it. Never before a
        stop reply is handled: the answer to an F request resumes the app, and the requester would record a stop that is over."""
        if waiter.expect != "stop" and self._may_serve():
            await self._serve_deferred()
        waiter.event.set()

    def _may_serve(self) -> bool:
        """An F request may be answered now: the answer lets the app run, so not while a read holds it halted (N1, N-K1-4: also between
        the read's last reply and its ``finally``) and not while the session says it is stopped."""
        return self.state == "running" and not self._hold_deferred and not self._halted_on_request

    async def _serve_on_own_turn(self) -> bool:
        """The reader serves the waiting F requests with ``_send_lock`` held, so no ``\x03`` or request comes between the ``m`` of a write
        and its answer. False when another task has the lock: the reader must go on reading, for that task waits for its reply."""
        try:
            self._send_lock.acquire_nowait()
        except anyio.WouldBlock:
            return False
        try:
            await self._serve_deferred()
        finally:
            self._send_lock.release()
        return True

    async def _route_stop(self, reply: bytes) -> None:
        waiter = self._waiter
        if reply[:1] in (b"W", b"X"):
            await self.end_exited(reply)
            if waiter is not None:
                waiter.error = Failed(Reason.CATCH_STOPPED, "the process exited while the request waited")  # K6-G: the waiter is set before the send, so bytes may be out: FAILED, state known (exited), no latch
                waiter.event.set()
            return
        if waiter is not None and waiter.expect == "stop" and waiter.reply is None:
            waiter.reply = reply  # the request that wanted a stop takes it and handles it
            # Luma answers a \x03 with a bare S02 when the app is already halted, and it sent the F request that halted it before
            # (gdb/debug.c GDB_HANDLER(Break), GDB_HandleDebugEvents); with no F request the S02 stays a stop of unknown kind.
            self._halted_on_request = self._interrupt_sent and self.state == "running" and bool(self._deferred) and reply == b"S02"
            await self._release(waiter)
            return
        if waiter is not None:
            self._owe(waiter)  # before any await: the reply may be the very next packet
        await self.on_stop(reply, from_reader=True)
        if waiter is not None and waiter.reply is None:
            waiter.stopped = reply
            await self._release(waiter)

    # -- stops ------------------------------------------------------------------------------------------------------------
    async def on_stop(self, reply: bytes, *, entry: bool = False, from_reader: bool = False) -> StopKind:
        """Handle one stop reply: classify (R2.1), record, and collect on a fault, ``svcBreak`` or breakpoint. The reader cannot
        wait on itself, so ``from_reader`` hands the collect to its own task (``bind_spawn``)."""
        interrupt = self._interrupt_sent
        kind, stop = classify(reply, entry=entry, interrupt_sent=interrupt)
        self._halted_on_request = self._halted_on_request and kind == "other"
        if self._halted_on_request:
            kind = "interrupt"  # halted for us until ``continue_``, which lets the F answer resume it
        self._interrupt_sent = False  # S4: every stop answers the \x03 (Luma's S02 too), so a later svcBreak is not read as ours
        if kind == "other" and self.kind in STAYS_STOPPED and self.state == "stopped":  # B3 M3: a stray S02 never overwrites a fault's record
            self.log.add("note", "stray stop reply dropped: the app is already stopped")
            return self.kind
        self.kind, self.last_stop = kind, stop
        self._stop_serial += 1
        if kind == "exit":
            await self.end_exited(reply)
            return kind
        if kind in STAYS_STOPPED or kind in ("entry", "other"):  # N3: an "other" stop stays stopped (never auto-resumed)
            self.state = "stopped"
            self._record("stopped")
        self.log.add("stop", f"{kind}: signal {stop.signal if stop else '?'}")
        if kind in STAYS_STOPPED and stop is not None:
            if from_reader and self._spawn is not None:
                self._spawn(self.collect, kind, stop, self._stop_serial)
            else:
                await self.collect(kind, stop, self._stop_serial)
        return kind

    async def end_exited(self, reply: bytes) -> None:
        self.log.add("note", f"process ended ({reply[:3].decode('ascii', 'replace')})")
        await self._finish(Ended("exited", self.kind or "", False, "ok"), remove_record=True)

    async def continue_(self) -> None:
        """``c`` on the session's channel (the caller is the launch handover, a read, or a tool); records the running state. An app that
        is halted on its own F request gets no ``c``: from here on the reader may send the answer, and that resumes it."""
        self._interrupt_sent = False
        async with self._group_lock, self._send_lock:
            if self.ended is not None:  # lost while this waited: an ended session never says "running" or "stopped" again
                raise Unknown(Reason.CATCH_LOST, f"the catch session ended: {self.ended.why}")
            previous = self.state
            self._waiter = None
            self.state = "running"  # before the send, so a stop that comes at once is not overwritten; a send that fails undoes it (N2)
            self._record("running")
            if self._halted_on_request:
                self._halted_on_request = False
                return
            try:
                await self._send("c")  # Luma answers `c` with a stop reply only when the app stops; the ack is read by the reader
            except BaseException:
                if self.state == "running":
                    self.state = previous
                    self._record(previous)
                raise

    async def interrupt_and_wait(self) -> tuple[StopKind, bytes]:
        """``\\x03``, then the stop reply within the halt budget (R1.4 (a)); the reply is classified and, when it is not our
        interrupt, handled as that stop."""
        got = await self._interrupt(require_live=False)
        assert got is not None  # noqa: S101 - only ``require_live`` can skip
        return got

    async def _interrupt(self, *, require_live: bool) -> tuple[StopKind, bytes] | None:
        """The body of ``interrupt_and_wait``. ``require_live`` (the profiler's sample, B3-S1a): after the send lock is taken and before
        any byte, a session that ended, is not running, or has an F request waiting sends nothing and gives ``None``; and a transport
        error under the ``\\x03`` loses the session (UNKNOWN ``catch_lost``) instead of reaching the caller raw."""
        self._mark_used()
        cancelled: BaseException | None = None
        async with self._send_lock:
            if require_live and (self.ended is not None or self.state != "running" or self._deferred):
                return None
            if self.ended is not None:  # lost while this waited for its turn
                raise Unknown(Reason.CATCH_LOST, f"the catch session ended: {self.ended.why}")
            waiter = self._waiter = _Waiter("stop")
            self._interrupt_sent = True
            try:
                await self._send("\x03")
                try:
                    with anyio.fail_after(self._halt_budget):
                        await waiter.event.wait()
                except anyio.get_cancelled_exc_class() as exc:  # S-new: the \x03 is out, so the stop reply is waited for, shielded
                    cancelled = exc
                    await self._wait_shielded(waiter)
            except TimeoutError:
                await self.lose("no stop reply to the interrupt")
                raise Unknown(Reason.CATCH_LOST, "the caught app did not answer the interrupt") from None
            except (RspError, OSError, anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
                if not require_live:
                    raise
                await self.lose(f"transport: {exc}")
                raise Unknown(Reason.CATCH_LOST, f"the interrupt could not be sent: {exc}") from exc
            finally:
                self._waiter = None
            if waiter.error is not None and cancelled is None:
                raise waiter.error
        if cancelled is not None:
            await self._settle_cancelled_interrupt(waiter)
            raise cancelled
        assert waiter.reply is not None  # noqa: S101
        kind = await self.on_stop(waiter.reply)
        return kind, waiter.reply

    async def _wait_shielded(self, waiter: _Waiter) -> None:
        """After a cancel that came behind our ``\\x03``: wait for the stop reply, shielded and bounded by ``halt_budget``; a missed
        bound is the loss of the session (the app may be halted with the state saying "running")."""
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(self._halt_budget) as bound:
                await waiter.event.wait()
            if bound.cancelled_caught:
                await self.lose("no stop reply to the interrupt (the call was cancelled)")

    async def _settle_cancelled_interrupt(self, waiter: _Waiter) -> None:
        """The stop reply that came after the cancel is handled as any stop; when it is our interrupt the app is let go (a ``c``),
        so a cancelled call never leaves the app halted under a "running" state. A reply that never came already lost the session."""
        with anyio.CancelScope(shield=True):
            if waiter.reply is None:
                return
            kind = await self.on_stop(waiter.reply, from_reader=True)  # S-1: a fault's collect is spawned, not run inside the shield
            if kind == "interrupt":
                with contextlib.suppress(Unknown):  # the session is lost (latched) when the c cannot be sent
                    await self._resume_after_interrupt()

    # -- reads ------------------------------------------------------------------------------------------------------------
    async def _m(self, address: int, length: int, *, short_ok: bool = False) -> bytes:
        """``m`` in chunks. ``short_ok``: a short reply (or an error after some bytes) is the end of the mapping (S6, Luma mem.c:166-187
        answers what it could read), so the bytes that came are kept; with nothing read it is still the error."""
        out = b""
        while length > 0:
            count = min(length, MEM_READ_MAX)
            reply = await self.request(f"m{address:x},{count:x}", "hex")
            if short_ok and out and reply[:1] == b"E":
                break
            if short_ok and reply[:1] != b"E" and 0 < len(reply) < count * 2 and len(reply) % 2 == 0:
                out += decode_memory(reply, len(reply) // 2)
                break
            out += decode_memory(reply, count)
            address += count
            length -= count
        return out

    async def read(self, address: int, length: int) -> bytes:
        """R1.4 (a): a running app is interrupted, read, continued; a stopped one is read as it is and left stopped. The caller
        has already fenced the range to the manifest's regions (``GdbClient._in_regions``)."""
        if self.state == "stopped":
            return await self._m(address, length)
        self._hold_deferred = True
        try:
            kind, _ = await self.interrupt_and_wait()
            if kind != "interrupt":  # a fault or breakpoint raced the interrupt: that stop is handled, the read goes stopped, no c
                return await self._m(address, length)
            try:
                return await self._m(address, length)
            finally:
                await self._resume_after_interrupt()  # S5: a fault that arrived mid-read stays stopped, never resumed
        finally:
            self._hold_deferred = False  # N-K1-4: the reader serves the deferred F requests at its next turn, after the read's own ``c``

    async def snapshot_interrupted(self) -> tuple[Stop, list[dict[str, Any]]] | None:
        """K3: interrupt the running app, read every thread's registers and stack (R2.2), then continue (the ``c`` follows the read,
        also when the read failed, and is shielded: ``_resume_after_interrupt``). ``None`` when the interrupt raced a fault or breakpoint
        (also one that arrived mid-read): that stop is handled and stays stopped."""
        self._hold_deferred = True
        try:
            kind, _ = await self.interrupt_and_wait()
            stop = self.last_stop
            if kind != "interrupt" or stop is None:
                return None
            self._interrupt_held = True
            try:
                return stop, await self.read_threads(stop, halt_on_stop=True)
            except (Refused, Failed) as exc:
                if exc.reason is Reason.CATCH_STOPPED:  # N8: a fault came in mid-snapshot; its own collect reads the threads now
                    return None
                raise
            finally:
                self._interrupt_held = False
                await self._resume_after_interrupt()
        finally:
            self._hold_deferred = False

    async def _resume_after_interrupt(self) -> None:
        """The ``c`` that lets the app go after our own interrupt, shielded from a cancelled deadline and bounded by the request timeout (B1).
        A ``c`` that cannot be sent leaves the app halted on our ``\\x03`` with the session saying "running": the session is lost
        (a latched UNKNOWN) rather than left to say so. Nothing is sent when the stop is no longer ours (a fault stays stopped)."""
        if not self._still_our_interrupt():
            return
        why = ""
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(self._timeout) as bound:
                try:
                    await self.continue_()
                except (Unknown, Refused, RspError, OSError, anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
                    why = type(exc).__name__
            if bound.cancelled_caught:
                why = "no send within the request timeout"
            if why:
                await self.lose(f"the continue after an interrupt was not sent ({why})")
        if why:
            raise Unknown(Reason.CATCH_LOST, f"the app may still be halted: the continue after our interrupt was not sent ({why})")

    def hook_frames(self, stop: Stop, threads: list[dict[str, Any]], what: str = "symbolizing failed") -> list[str] | None:
        """The session's frame hook on ``stop`` and ``threads`` (``None`` when there is no hook); a raising hook gives no frames."""
        if self._symbolize is None:
            return None
        try:
            return self._symbolize(stop, threads)
        except Exception as exc:  # noqa: BLE001 - as in collect: a raising hook must not end the call
            self.log.add("note", f"{what}: {type(exc).__name__}")
            return []

    async def while_halted(self, work: Callable[[], Awaitable[Any]]) -> Any:
        """Run ``work`` with the app halted: a stopped app as it is (and left stopped); a running one is interrupted first and
        continued after (``read``'s way, R1.4 (a)). A fault or break that raced the interrupt is handled, ``work`` runs stopped and
        nothing is continued."""
        if self.state == "stopped":
            return await work()
        self._hold_deferred = True
        try:
            kind, _ = await self.interrupt_and_wait()
            if kind != "interrupt":
                return await work()
            try:
                return await work()
            finally:
                await self._resume_after_interrupt()  # K3 B1: the shielded c, never a bare continue_
        finally:
            self._hold_deferred = False

    async def read_running(self, address: int, length: int) -> bytes:
        """``gdb_read_running``: ``m`` on the running app with no interrupt. A stop that answers instead is handled and raises
        ``Failed(catch_stopped)``. The caller has fenced the range."""
        return await self._m(address, length)

    @property
    def run_dir(self) -> Path | None:
        """The run folder the session writes under (None: no files)."""
        return self._run_dir

    async def mapping_end(self, sp: int) -> int | None:
        """The end of the mapping that holds ``sp`` (None when the stub gives no map)."""
        return await self._mapping_end(sp)

    def _still_our_interrupt(self) -> bool:
        """True while the session is alive, still running, and the last stop is the interrupt this read made (S5)."""
        return self.ended is None and self.state == "running" and self.kind == "interrupt"

    def _fence_stack(self, sp: int, address: int, length: int, mapping_end: int | None) -> None:
        if self.kind not in WIDENING_KINDS or (self.state != "stopped" and not self._interrupt_held):
            raise Refused(Reason.CATCH_FENCE, "stack reads are open only while the caught app is stopped on a fault, break or interrupt")
        end = address + length
        limit = min(sp + STACK_READ_MAX, mapping_end if mapping_end is not None else sp + STACK_READ_MAX)
        if length < 1 or address < sp or end > limit:
            raise Refused(Reason.CATCH_FENCE, f"{address:#x}+{length} is outside the 16 KiB above sp {sp:#x} and its mapping")

    async def read_stack(self, sp: int, address: int, length: int, mapping_end: int | None = None) -> bytes:
        """R2.2's stack read: from ``sp`` upward, at most 16 KiB, never past the mapping that holds ``sp``. With no known mapping end
        (the pinned Luma has no ``qXfer:memory-map``) a short reply is the end (S6)."""
        self._fence_stack(sp, address, length, mapping_end)
        return await self._m(address, length, short_ok=mapping_end is None)

    async def osdata(self, annex: str = "processes") -> str:
        """R1.4 (e): the console's osdata through the session. Stopped: as is. Running: interrupt, ask, continue (until HK1-1
        settles whether Luma answers while running). Bounded in chunks and bytes like ``RspStream.osdata``."""
        running = self.state == "running"
        if running:
            kind, _ = await self.interrupt_and_wait()
            running = kind == "interrupt"
        out = b""
        try:
            for _ in range(OSDATA_MAX_CHUNKS):
                reply = await self.request(f"qXfer:osdata:read:{annex}:{len(out):x},{OSDATA_CHUNK:x}", "xfer")
                if reply[:1] not in (b"m", b"l"):
                    raise RspError(f"osdata read failed: {reply[:40]!r}")
                out += unescape(reply[1:])
                if len(out) > OSDATA_MAX_BYTES:
                    raise RspError("osdata is too long")
                if reply[:1] == b"l":
                    return out.decode(errors="replace")
            raise RspError("osdata needs too many chunks")
        finally:
            if running:
                await self._resume_after_interrupt()

    # -- collect ----------------------------------------------------------------------------------------------------------
    async def _threads(self) -> list[str]:
        """Thread ids: ``qXfer:threads`` when the stub has it, else ``qfThreadInfo`` (the pinned Luma has only the latter)."""
        try:
            reply = await self.request("qXfer:threads:read::0,fff", "xfer")
            if reply[:1] in (b"m", b"l"):
                return [t.id for t in parse_threads_xml(unescape(reply[1:]).decode("ascii", "replace"))]
        except RspError:
            pass
        return await self._thread_info()

    async def _thread_info(self) -> list[str]:
        """Thread ids from ``qfThreadInfo`` / ``qsThreadInfo``. Luma starts a new list only after it answered ``l`` to the last one
        (gdb/thread.c GDB_SendThreadData): after a list that was left early its next ``qfThreadInfo`` gives the old rest, mostly nothing.
        So such a list is read to its end first; a list that was read whole costs no extra packet."""
        ids: list[str] = []
        async with self._group_lock:
            for _ in range(THREAD_LIST_MAX_PACKETS):
                if not self._list_unfinished:
                    break
                self._list_unfinished = (await self.request("qsThreadInfo", "any"))[:1] == b"m"
            packet = "qfThreadInfo"
            for _ in range(THREAD_LIST_MAX_PACKETS):  # N4: qsThreadInfo continues the list until the stub answers "l"
                self._list_unfinished = True  # before the send: a cancel or a stop can end the request with its packet out
                reply = (await self.request(packet, "any")).decode("ascii", "replace")
                self._list_unfinished = reply[:1] == "m"
                found = _THREAD_LIST.match(reply)
                if not found:
                    break
                ids += found.group(1).rstrip(",").split(",")
                packet = "qsThreadInfo"
                if len(ids) >= 64:
                    break
        return ids[:64]

    async def _mapping_end(self, sp: int) -> int | None:
        try:
            reply = await self.request("qXfer:memory-map:read::0,fff", "xfer")
            if reply[:1] in (b"m", b"l"):
                for region in parse_memory_map_xml(unescape(reply[1:]).decode("ascii", "replace")):
                    if region.start <= sp < region.start + region.length:
                        return region.start + region.length
        except RspError:
            pass
        found = await self.memory_regions()
        if found is not None:
            for region in found[0]:
                if region.start <= sp < region.start + region.length:
                    return region.start + region.length
        return None

    async def memory_regions(self) -> tuple[list[Any], bool] | None:
        """R2.5a: the mappings, from ``qXfer:memory-map`` when the stub has it, else Luma's ``getmemregions``; ``(regions, partial)``
        or None when the stub answers neither. Cached until the next stop, so a collect asks once."""
        if self._regions is not None and self._regions[0] == self._stop_serial:
            return self._regions[1], self._regions[2]
        found: tuple[list[Any], bool] | None = None
        try:
            reply = await self.request("qXfer:memory-map:read::0,fff", "xfer")
            if reply[:1] in (b"m", b"l"):
                found = (parse_memory_map_xml(unescape(reply[1:]).decode("ascii", "replace")), reply[:1] == b"m")
        except RspError:
            found = None
        if found is None:
            try:
                reply = await self.request(GETMEMREGIONS, "hex")
                if reply and reply[:1] != b"E":
                    found = parse_memregions(bytes.fromhex(reply.decode("ascii")).decode("ascii", "replace"))
            except (RspError, ValueError):
                found = None
        if found is not None:
            self._regions = (self._stop_serial, found[0], found[1])
        return found

    async def list_threads(self) -> list[str]:
        """The stub's thread ids (``p<pid>.<tid>``), the stopped thread alone when the stub lists none."""
        ids = [t for t in await self._threads() if _THREAD_ID.fullmatch(t)]
        if not ids and self.last_stop is not None and _THREAD_ID.fullmatch(self.last_stop.thread):
            ids = [self.last_stop.thread]
        return ids

    async def thread_registers(self, thread: str) -> dict[str, int]:
        """The 17 registers of ``thread`` (``Hg``, ``g``, then ``Hg`` back to the thread that stopped). The stopped thread's
        come from the stop reply with no packet."""
        stop = self.last_stop
        if stop is not None and thread == stop.thread and stop.registers:
            return dict(stop.registers)
        if not _THREAD_ID.fullmatch(thread):
            raise Refused(Reason.BAD_ARGUMENT, "that is not a thread id")
        async with self._group_lock:
            await self.request(f"Hg{thread}", "ok")
            try:
                return await self.g_registers()
            finally:
                if stop is not None and _THREAD_ID.fullmatch(stop.thread):
                    with contextlib.suppress(Unknown, Refused, RspError):
                        await self.request(f"Hg{stop.thread}", "ok")

    async def g_registers(self) -> dict[str, int]:
        """``g`` for the selected thread, decoded little-endian (the same rule as the stop reply's registers); never the stop-reply
        shortcut. The caller holds ``_group_lock`` since its ``Hg``. ``RspError`` when the reply is short or not hex."""
        text = (await self.request("g", "hex")).decode("ascii", "replace")
        try:
            words = [int.from_bytes(bytes.fromhex(text[i : i + 8]), "little") for i in range(0, min(len(text), G_HEX_CHARS), 8)]
        except ValueError as exc:
            raise RspError("the register reply is not hex") from exc
        if len(words) < 17:
            raise RspError("the register reply is short")
        return dict(zip([*(f"r{i}" for i in range(13)), "sp", "lr", "pc", "cpsr"], words, strict=False))

    # -- continue past the app's own svcBreak (C1-B, bug 4) ---------------------------------------------------------------
    async def step_past_svcbreak(self) -> int:
        """Move the pc of a thread stopped on a user ``svcBreak`` past the ``svc``; returns the new pc. Luma stops with the pc AT the
        ``svc`` (debug.c:575-579), so a bare ``c`` re-executes it. Gates, all before any write: r0 == 2 (a panic or assert stays
        stopped like a fault, REFUSED), the pc aligned for its state (REFUSED), the word at the pc a ``svc 0x3c`` (FAILED, since its
        ``m`` read went out: K6-H1). Then ``Hg<thread>``,
        ``Pf=<pc+4 or +2, little-endian>``, and a read-back (``Hg``, ``g``) that must show the new pc.
        ``P`` answered ``E..`` changed nothing: ``Failed(catch_stopped)``, still stopped, no latch. A read-back that differs leaves the
        pc unknown: latched (``catch_lost_stopped``). A transport break is the request's own loss."""
        stop = self.last_stop
        if self.state != "stopped" or self.kind != "svcbreak" or stop is None or "pc" not in stop.registers:
            raise Refused(Reason.CATCH_STOPPED, "the app is not stopped on a svcBreak")
        regs = stop.registers
        pc, thumb = regs["pc"], bool(regs.get("cpsr", 0) & 0x20)
        width = 2 if thumb else 4
        if regs.get("r0") != USER_BREAK:
            what = {0: "panic", 1: "assert"}.get(regs.get("r0", -1), "unknown")
            raise Refused(Reason.CATCH_STOPPED, f"a {what} break: the app asked to stop; it stays stopped")
        if pc % width != 0 or not _THREAD_ID.fullmatch(stop.thread):
            raise Refused(Reason.CATCH_STOPPED, "an unknown break (the pc is not aligned): the app stays stopped")
        try:
            code = int.from_bytes(await self._m(pc, width), "little")
        except RspError as exc:
            raise Failed(Reason.CATCH_STOPPED, f"an unknown break (the instruction could not be read: {exc}): the app stays stopped") from exc  # H1-4: the m went out
        if code != (SVC_THUMB if thumb else SVC_ARM):
            raise Failed(Reason.CATCH_STOPPED, "an unknown break (the instruction at the pc is not a svc 0x3c): the app stays stopped")  # H1-4: the m went out
        new_pc = pc + width
        async with self._group_lock:  # the write goes to the SELECTED thread: no other task's Hg may come between
            if await self.request(f"Hg{stop.thread}", "ok") != b"OK":
                raise Failed(Reason.CATCH_STOPPED, "the stub did not select the stopped thread; nothing was changed, the app stays stopped")
            self._pc_write = True
            try:
                written = await self.request(f"Pf={new_pc.to_bytes(4, 'little').hex()}", "ok")
            finally:
                self._pc_write = False
            if written != b"OK":
                raise Failed(Reason.CATCH_STOPPED, f"the stub refused the pc write ({written[:8]!r}); nothing was changed, the app stays stopped")
            await self.request(f"Hg{stop.thread}", "ok")
            try:
                seen = (await self.g_registers()).get("pc")
            except RspError as exc:
                seen, why = None, f"the read-back failed ({exc})"
            else:
                why = f"the read-back showed pc {seen:#x}, not {new_pc:#x}"
        if seen != new_pc:
            await self.lose(f"the pc write to step past a svcBreak is unconfirmed: {why}", force_latch=True)
            raise Unknown(Reason.CATCH_LOST_STOPPED, f"the pc of the stopped app is unknown ({why})")
        return new_pc

    async def continue_past_svcbreak(self) -> Restop | None:
        """``step_past_svcbreak``, then ``c``, then a watch of ``SVC_WATCH_S`` on the stop serial. None: no new stop (the app runs or
        ended). A ``Restop``: a new stop came (``same`` when it is a svcBreak at the pc we left)."""
        before = (self.last_stop.registers.get("pc") if self.last_stop is not None else None)
        await self.step_past_svcbreak()
        serial = self._stop_serial
        await self.continue_()
        with anyio.move_on_after(SVC_WATCH_S):
            while self._stop_serial == serial and self.ended is None:
                await anyio.sleep(0.02)
        if self._stop_serial == serial or self.ended is not None:
            return None
        stop = self.last_stop
        pc = stop.registers.get("pc") if stop is not None else None
        return Restop(self.kind or "other", pc, self.kind == "svcbreak" and pc == before)

    async def continue_and_wait(self) -> tuple[StopKind | None, bytes]:
        """``c`` and the reply within the halt budget (SO5). A stop reply is handled as that stop and ``(kind, reply)`` returned. Any
        other reply (``E01``, empty, ``OK``) is never fed to ``on_stop``: ``kind`` and ``last_stop`` stay, the state goes back to what
        it was (the app did not run) and ``(None, reply)`` comes back. No reply in time is the session's loss (UNKNOWN)."""
        self._mark_used()
        async with self._group_lock, self._send_lock:
            if self.ended is not None:
                raise Unknown(Reason.CATCH_LOST, f"the catch session ended: {self.ended.why}")
            previous = self.state
            waiter = self._waiter = _Waiter("stop")
            self._interrupt_sent = False
            self.state = "running"
            self._record("running")
            cancelled: BaseException | None = None
            try:
                await self._send("c")
                try:
                    with anyio.fail_after(self._halt_budget):
                        await waiter.event.wait()
                except anyio.get_cancelled_exc_class() as exc:  # S3: the c is out, so the app runs: stop it (\x03) and wait shielded for the stop
                    cancelled = exc
                    await self._stop_after_cancelled_continue(waiter)
            except TimeoutError:
                await self.lose("no stop reply to the continue")
                raise Unknown(Reason.CATCH_LOST, "the caught app did not stop where the step expected") from None
            except RspError as exc:
                await self.lose(f"transport: {exc}")
                raise Unknown(Reason.CATCH_LOST, str(exc)) from exc
            finally:
                self._waiter = None
            if cancelled is None and waiter.error is not None:
                raise waiter.error
        if cancelled is not None:
            with anyio.CancelScope(shield=True):
                if waiter.reply is not None and self.ended is None and is_stop_reply(waiter.reply):
                    kind = await self.on_stop(waiter.reply, from_reader=True)
                    if kind == "interrupt" and self.ended is None:  # our \x03 halted it: it stays halted, and says so, for the caller's cleanup
                        self.state = "stopped"
                        self._record("stopped")
            raise cancelled
        assert waiter.reply is not None  # noqa: S101
        if not is_stop_reply(waiter.reply):
            self.state = previous
            self._record(previous)
            return None, waiter.reply
        return await self.on_stop(waiter.reply), waiter.reply

    async def _stop_after_cancelled_continue(self, waiter: _Waiter) -> None:
        """S3: a cancel while the app runs after our ``c``. A stop that has not come is asked for with ``\\x03`` and waited for shielded
        (bounded by ``halt_budget``), as K3b does after an interrupt, so the caller's cleanup sends its ``z``/``Z`` to a halted app. A
        send that fails or a stop that never comes is the session's loss."""
        with anyio.CancelScope(shield=True):
            if not waiter.event.is_set():
                self._interrupt_sent = True
                try:
                    await self._send("\x03")
                except (RspError, OSError, anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
                    await self.lose(f"the interrupt after the cancelled continue was not sent ({type(exc).__name__})", force_latch=True)
                    return
            await self._wait_shielded(waiter)

    async def read_halted(self, address: int, length: int) -> bytes:
        """``m`` for a caller inside ``while_halted`` (the app is stopped); a short reply is what the mapping held."""
        return await self._m(address, length, short_ok=True)

    async def set_point(self, kind: int, address: int, size: int, label: str = "", original: bytes = b"") -> None:
        """``Z<kind>,<address>,<size>`` (K6; the break tools set ``allow_breaks`` first). The stub's reply must be ``OK``; an
        ``E`` reply raises ``RspError`` carrying it, which the tool maps. The record learns ``any_z`` before the packet goes."""
        self.any_z = True
        self._record(self.state)
        reply = await self._point_request(f"Z{kind},{address:x},{size:x}", "the points table and the stub may differ after the Z")
        if reply != b"OK":
            raise PointRefused(f"the stub refused Z{kind}: {reply[:8].decode('ascii', 'replace') or 'no support'}", reply.decode("ascii", "replace"))
        self.points[(kind, address, size)] = label
        if kind in (0, 1) and original:  # N3: a user breakpoint's address is remembered after a clear, so a stop on it is still ours
            self.break_history.add(address & ~1)
        if original:
            self.point_bytes[(kind, address, size)] = original

    async def _point_request(self, packet: str, what: str) -> bytes:
        """H1-6: a ``Z``/``z`` whose answer is a stop leaves the points table and the stub apart (the packet may or may not have acted),
        so the loss is latched UNKNOWN and never reconciled. A process exit (the catch already ended) stays the request's own FAILED."""
        try:
            return await self.request(packet, "ok")
        except Failed as exc:
            if self.ended is not None:
                raise
            await self.lose(f"a stop answered {packet_head(packet)!r}: {what}", force_latch=True)
            raise Unknown(Reason.CATCH_LOST, f"a stop answered the {packet_head(packet)} request; {what}: reboot the console") from exc

    async def clear_point(self, kind: int, address: int, size: int) -> None:
        """``z`` with the exact kind, address and size that were set (R3); a point never set is refused with nothing sent."""
        if (kind, address, size) not in self.points:
            raise Refused(Reason.BAD_ARGUMENT, "that break or watch is not set on this session")
        reply = await self._point_request(f"z{kind},{address:x},{size:x}", "the points table and the stub may differ after the z")
        if reply != b"OK":
            raise RspError(f"the stub refused z{kind}: {reply[:8].decode('ascii', 'replace') or 'no support'}")
        del self.points[(kind, address, size)]
        self.point_bytes.pop((kind, address, size), None)
        self.any_z = bool(self.points)
        self._record(self.state)

    async def collect(self, kind: str, stop: Stop, serial: int) -> None:
        """R2.2 after a fault, ``svcBreak`` or breakpoint: the registers, the thread list, each thread's stack, then the file
        ``<run>/catch/stop-<n>.json`` (raw bytes stay in that local file, R7) and a summary in the log. ``serial`` is the stop's
        ``stop_serial``: an app let go before the reads were done ends them, and the file then holds the threads read at THIS stop and
        says ``"partial"`` with the reason."""
        folder = self._run_dir / "catch" if self._run_dir is not None else None
        # before any await: after a continue the next stop's collect runs beside this one
        number = self._collect_number = catchfiles.next_number(folder, "stop", self._collect_number) if folder is not None else self._collect_number + 1
        threads, partial = await self._read_threads_of(stop, serial)
        frames = self.hook_frames(stop, threads, "symbolizing the stop failed") or []  # S4b: a raising hook must not cancel the server's task group
        if number > self._summary_number:  # the collect of an older stop can end after a newer one's
            self._summary_number = number
            self.last_summary = {"kind": kind, "signal": stop.signal, "thread": stop.thread, "pc": stop.registers.get("pc"), "frames": frames[:8]}
        if folder is not None:
            record = {"kind": kind, "signal": stop.signal, "registers": stop.registers, "threads": threads}
            if partial:
                record["partial"] = partial
            with contextlib.suppress(OSError):
                catchfiles.write_new(folder, "stop", number, json.dumps(record))
        self.stops_collected += 1
        self.log.add("stop", f"{kind} collected: {len(threads)} thread(s), pc {stop.registers.get('pc', 0):#x}" + (f"; partial: {partial}" if partial else ""))

    async def _read_threads_of(self, stop: Stop, serial: int) -> tuple[list[dict[str, Any]], str]:
        """``read_threads`` for the stop numbered ``serial``: the threads read while that stop still held the app, and why the rest is
        missing ("" when nothing is)."""
        threads: list[dict[str, Any]] = []
        try:
            await self.read_threads(stop, serial=serial, into=threads)
        except _StopOver as over:
            why = "the catch ended" if self.ended is not None else "the app was continued"
            return threads, f"{why} while the threads were read; {len(threads)} of {over.listed or 'an unknown number of'} thread(s) are here"
        return threads, ""

    def _still_stop(self, serial: int | None) -> bool:
        """The stop numbered ``serial`` still holds the app (None: the caller does not ask). Asked right after a reply, with no await
        between: a ``c`` marks the session running before it is sent, also one that Luma then refuses."""
        return serial is None or (self.state == "stopped" and self._stop_serial == serial)

    async def read_threads(
        self, stop: Stop, *, halt_on_stop: bool = False, serial: int | None = None, into: list[dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """The registers and the stack above sp of every thread (R2.2); the caller holds the app stopped. Each entry is
        ``{"id", "registers", "stack" (hex)}`` or carries ``"error"``. ``halt_on_stop``: a ``Failed(catch_stopped)`` (a fault came in while
        reading) ends the read and is raised, not recorded as one thread's error (N8). ``serial``: ``_StopOver`` once that stop no longer
        holds the app; the threads read whole by then are in ``into``, and no byte that came later."""
        threads: list[dict[str, Any]] = [] if into is None else into
        try:
            ids = await self._threads()
        except (Unknown, Refused, Failed) as exc:
            if halt_on_stop and isinstance(exc, (Refused, Failed)) and exc.reason is Reason.CATCH_STOPPED:
                raise  # N-a: a fault while the list was read is the news, not an empty list
            ids = []
        if not self._still_stop(serial):
            raise _StopOver(0)  # the list may be the next stop's, so its length says nothing about this one
        for tid in ids or [stop.thread]:
            entry: dict[str, Any] = {"id": tid}
            if not _THREAD_ID.fullmatch(tid):
                continue
            try:
                if tid != stop.thread:
                    async with self._group_lock:
                        await self.request(f"Hg{tid}", "ok")
                        regs_text = (await self.request("g", "hex")).decode("ascii", "replace")
                    if not self._still_stop(serial):
                        raise _StopOver(len(ids))
                    words = [int.from_bytes(bytes.fromhex(regs_text[i : i + 8]), "little") for i in range(0, min(len(regs_text), G_HEX_CHARS), 8)]
                    regs = dict(zip([*(f"r{i}" for i in range(13)), "sp", "lr", "pc", "cpsr"], words, strict=False))
                else:
                    regs = dict(stop.registers)
                entry["registers"] = regs
                sp = regs.get("sp", 0)
                end = await self._mapping_end(sp) if sp else None
                size = STACK_READ_MAX if end is None else min(STACK_READ_MAX, end - sp)
                entry["stack"] = (await self.read_stack(sp, sp, size, end)).hex() if size > 0 else ""
            except (Unknown, Refused, Failed, RspError, ValueError) as exc:
                if halt_on_stop and isinstance(exc, (Refused, Failed)) and exc.reason is Reason.CATCH_STOPPED:
                    raise
                entry["error"] = f"{type(exc).__name__}"
            if not self._still_stop(serial):
                raise _StopOver(len(ids))
            threads.append(entry)
        if len(ids) > 1 and _THREAD_ID.fullmatch(stop.thread):
            with contextlib.suppress(Unknown, Refused, RspError):
                async with self._group_lock:  # never between another task's Hg and its g or P
                    await self.request(f"Hg{stop.thread}", "ok")  # N4: the stub's current thread goes back to the one that stopped
        return threads

    # -- the profiler's sample (B3-S1a) -------------------------------------------------------------------------------------
    async def _sample_threads(self) -> list[str]:
        """Thread ids for a sample: ``qXfer:threads`` unless the stub already said it has none (remembered for the session), else
        ``qfThreadInfo`` / ``qsThreadInfo``."""
        if not self._no_xfer_threads:
            reply = await self.request("qXfer:threads:read::0,fff", "xfer")
            if reply[:1] in (b"m", b"l"):
                try:
                    found = [t.id for t in parse_threads_xml(unescape(reply[1:]).decode("ascii", "replace")) if _THREAD_ID.fullmatch(t.id)]
                except RspError:  # a malformed list: remembered, and the thread-info packets answer instead (the plan's fallback)
                    self._no_xfer_threads = True
                else:
                    return found[:64]
            else:
                self._no_xfer_threads = True
        return await self._thread_info()

    async def _sample_regions(self) -> list[Any] | None:
        """The mappings for a sample: ``qXfer:memory-map`` unless the stub already said it has none (remembered), else ``getmemregions``."""
        if not self._no_xfer_map:
            reply = await self.request("qXfer:memory-map:read::0,fff", "xfer")
            if reply[:1] in (b"m", b"l"):
                try:
                    return parse_memory_map_xml(unescape(reply[1:]).decode("ascii", "replace"))
                except RspError:  # a malformed map: remembered, and ``getmemregions`` answers instead
                    self._no_xfer_map = True
            else:
                self._no_xfer_map = True
        reply = await self.request(GETMEMREGIONS, "hex")
        if not reply or reply[:1] == b"E":
            return None
        try:
            return parse_memregions(bytes.fromhex(reply.decode("ascii")).decode("ascii", "replace"))[0]
        except (RspError, ValueError):
            return None

    async def sample_interrupted(
        self, threads: list[str] | None, stack_bytes: int, regions: list[Any] | tuple[Any, ...] | None, may_read: Callable[[], bool]
    ) -> SampleRead:
        """One profiler sample: halt the whole app with ``\\x03``, read, and let it go with ``c`` (shielded, in the ``finally``).

        ``threads`` None is running mode (the stop thread only, from the reply); a list is all mode: the list in use, ``[]`` to have it read
        (it is also re-read every ``SAMPLE_REFRESH_EVERY`` samples). ``stack_bytes`` (0 for none) is the window read at each sampled
        thread's sp, clamped to the mapping that holds it. ``regions`` is the map kept from the last sample (None: read it).
        ``may_read`` is asked before every request after the interrupt; a False cuts the rest of the reads (the ``c`` still goes). A read
        is never cancelled once sent. Nothing is sent when the session ended, is not running or has an F request waiting; a ``\\x03`` that
        finds the app halted on its own F request reads nothing and is ``skipped`` too, with no ``c`` (the F answer resumes the app)."""
        self._hold_deferred = True  # an F request that arrives during the halt is served after our c (Luma's HIO reply resumes the app)
        try:
            started = self._clock()
            try:
                got = await self._interrupt(require_live=True)
            except Failed as exc:
                if exc.reason is Reason.CATCH_STOPPED and self.ended is not None and self.ended.why == "exited":
                    return SampleRead("ended")
                raise
            if got is None:
                return SampleRead("skipped")
            kind, _reply = got
            if kind == "exit":
                return SampleRead("ended")
            if kind == "other":  # Luma's S02 with no current thread: halted on our own interrupt, never auto-resumed
                return SampleRead("no_thread")
            if kind != "interrupt":
                return SampleRead("raced", kind=kind)
            if self._halted_on_request:  # no stop thread and no registers came: as when the F request was seen before the \x03
                await self._resume_after_interrupt()
                return SampleRead("skipped")
            stop = self.last_stop
            self._interrupt_held = True
            read: SampleRead
            try:
                read = await self._read_sample(stop, threads, stack_bytes, regions, may_read)
            except (Failed, Unknown, Refused) as exc:
                if isinstance(exc, Unknown) and self.ended is not None and self.ended.why == "exited":
                    read = SampleRead("ended")
                elif isinstance(exc, (Failed, Refused)) and exc.reason is Reason.CATCH_STOPPED:
                    read = SampleRead("ended") if self.ended is not None and self.ended.why == "exited" else SampleRead("raced", kind=self.kind or "")
                else:
                    raise
            finally:
                self._interrupt_held = False
                halted = self._clock() - started
                await self._resume_after_interrupt()
            return dataclasses.replace(read, halted_s=halted)
        finally:
            self._hold_deferred = False

    async def _read_sample(
        self, stop: Stop | None, threads: list[str] | None, stack_bytes: int, regions: list[Any] | tuple[Any, ...] | None, may_read: Callable[[], bool]
    ) -> SampleRead:
        """The reads of one sample, with the app halted on our interrupt."""
        n, self._sample_n = self._sample_n, self._sample_n + 1
        periodic = n % SAMPLE_REFRESH_EVERY == 0
        stop_id = stop.thread if stop is not None else ""
        cut = refreshed = False
        ids: list[str] = list(threads or [])
        if threads is not None and (not ids or periodic):
            if not may_read():
                kept = ()  # the stop thread's registers came free in the stop reply: a cut loses the others, not this one
                if stop is not None and stop.registers:
                    kept = (ThreadSample(stop_id, _sample_registers(stop.registers), b"", ""),)
                return SampleRead("taken", kept, stop_thread=stop_id, cut=True, regions=None if regions is None else tuple(regions))
            ids = await self._sample_threads()
            periodic = True  # the map is refreshed with the thread list
        use: list[Any] | None = None if regions is None else list(regions)
        window = max(0, min(stack_bytes, MEM_READ_MAX, STACK_READ_MAX))
        if window and (use is None or periodic):
            if may_read():
                found = await self._sample_regions()
                use, refreshed = (found if found is not None else use), found is not None
            else:
                cut = True
        taken: list[tuple[str, dict[str, int], str]] = []  # (tid, registers, error)
        if stop is not None and stop.registers:
            taken.append((stop_id, dict(stop.registers), ""))
        else:
            taken.append((stop_id, {}, "no registers in the stop reply"))
        lost = 0
        refresh_threads = False
        if threads is not None and not cut:
            others = [t for t in ids if t != stop_id]
            if others:
                start = self._sample_cursor % len(others)
                chosen = (others[start:] + others[:start])[: SAMPLE_THREADS_MAX - 1]
            else:
                chosen = []
            read_count = 0  # the cursor moves past the threads read, not past the ones chosen: a cut sample picks up where it stopped
            switched = False
            for tid in chosen:
                if not may_read():
                    cut = True
                    break
                switched = True
                try:
                    async with self._group_lock:
                        if await self.request(f"Hg{tid}", "ok") != b"OK":
                            raise RspReplyError("the stub did not select the thread")
                        if not may_read():
                            cut = True
                            break
                        read_count += 1
                        reply = await self.request("g", "hex")
                    if reply[:1] == b"E":
                        refresh_threads = True
                        lost += 1
                        taken.append((tid, {}, "g answered an error"))
                        continue
                    taken.append((tid, self._decode_g(reply), ""))
                except (RspReplyError, ValueError) as exc:
                    taken.append((tid, {}, type(exc).__name__))
            self._sample_cursor += read_count
            if switched and not cut and _THREAD_ID.fullmatch(stop_id) and may_read():
                with contextlib.suppress(RspReplyError):
                    async with self._group_lock:
                        await self.request(f"Hg{stop_id}", "ok")
        out: list[ThreadSample] = []
        for tid, regs, error in taken:
            keep = _sample_registers(regs)
            data = b""
            sp = keep.get("sp", 0)
            if window and sp and not error and not cut:
                if not may_read():
                    cut = True
                else:
                    data, error, use, refreshed = await self._sample_stack(sp, window, use, refreshed, may_read)
            out.append(ThreadSample(tid, keep, data, error))
        return SampleRead(
            "taken", tuple(out), None if use is None else tuple(use), refreshed, tuple(ids), stop_id, 0.0, cut, refresh_threads, lost
        )

    @staticmethod
    def _decode_g(reply: bytes) -> dict[str, int]:
        text = reply.decode("ascii", "replace")
        words = [int.from_bytes(bytes.fromhex(text[i : i + 8]), "little") for i in range(0, min(len(text), G_HEX_CHARS), 8)]
        if len(words) < 17:
            raise RspReplyError("the register reply is short")
        return dict(zip([*(f"r{i}" for i in range(13)), "sp", "lr", "pc", "cpsr"], words, strict=False))

    async def _sample_stack(
        self, sp: int, window: int, regions: list[Any] | None, refreshed: bool, may_read: Callable[[], bool]
    ) -> tuple[bytes, str, list[Any] | None, bool]:
        """The stack window at ``sp``, clamped to the cached mapping that holds it (a local lookup; when no cached mapping holds ``sp`` the
        map is read again once). ``(bytes, error text, regions, refreshed)``."""
        end = _mapping_end_in(regions, sp)
        if end is None and regions is not None and not refreshed and may_read():
            found = await self._sample_regions()
            if found is not None:
                regions, refreshed = found, True
                end = _mapping_end_in(regions, sp)
        if end is None:
            return b"", "sp is in no mapping", regions, refreshed
        size = min(window, end - sp)
        if size < 1:
            return b"", "", regions, refreshed
        self._fence_stack(sp, sp, size, end)
        try:
            return await self._m(sp, size, short_ok=True), "", regions, refreshed
        except (RspReplyError, ValueError) as exc:
            return b"", type(exc).__name__, regions, refreshed

    # -- HIO (R2.3) -------------------------------------------------------------------------------------------------------
    async def _serve_deferred(self) -> None:
        while self._deferred and self.ended is None:
            await self._serve_hio(self._deferred.pop(0))

    async def _inline(self, packet: str) -> bytes:
        """A request made by the reader itself (it cannot wait on itself): send, then poll for the reply, logging any ``O``."""
        await self._send(packet)
        late = self._owed  # replies of ended requests that come before ours
        self._owed += 1  # ours, until it is here
        with anyio.fail_after(self._timeout):
            while True:
                reply = await self.stream.poll_packet(self._timeout)
                if reply is None:
                    continue
                if reply[:1] == b"O" and len(reply) % 2 == 1:
                    with contextlib.suppress(RspError):
                        self.log.add("debug", parse_output(reply))
                    continue
                if is_stop_reply(reply) or (reply[:1] == b"F" and _is_hio_request(reply)):
                    return reply  # no answer to any request: the caller cannot decode it
                self._owed -= 1
                if late:
                    late -= 1
                    self.log.add("note", f"late reply {reply[:24]!r} dropped: its request had ended")
                    continue
                return reply

    async def _serve_hio(self, packet: bytes) -> None:
        try:
            io: FileIo = parse_file_io(packet)
        except RspError:
            await self._send(HIO_EUNKNOWN)  # S1: never a bare F (Luma reads it as EILSEQ and keeps the HIO open): always F-1,<errno>
            return
        taken = None
        if io.func == "write" and len(io.args) == 3 and io.args[0] in ("1", "2"):
            address, count = int(io.args[1], 16), min(int(io.args[2], 16), HIO_WRITE_MAX)
            data = b""
            while len(data) < count:
                chunk = min(count - len(data), MEM_READ_MAX)
                data += decode_memory(await self._inline(f"m{address + len(data):x},{chunk:x}"), chunk)
            text = data.decode("utf-8", "replace")
            self.log.add("stdout" if io.args[0] == "1" else "stderr", text)
            taken = len(data)
        await self._send(f"F{taken:x}" if taken is not None else HIO_EUNKNOWN)

    # -- ending -----------------------------------------------------------------------------------------------------------
    def _record(self, state: str) -> None:
        with contextlib.suppress(catchrecord.CatchRecordError, ValueError):
            catchrecord.update(self.console_id, state=state, any_z=self.any_z, directory=self._record_dir)  # type: ignore[arg-type]

    async def _finish(self, ended: Ended, *, remove_record: bool) -> None:
        if self.ended is not None:
            return
        self.ended, self.state = ended, "ended"
        self.points.clear()
        self.point_bytes.clear()
        self.allow_breaks = False
        for remove in self._unhooks:
            with contextlib.suppress(Exception):
                remove()
        self._unhooks.clear()
        if remove_record:
            catchrecord.remove(self.console_id, self._record_dir)
        self.log.add("note", f"catch ended: {ended.why}")
        with anyio.CancelScope(shield=True):  # S12: the stream goes with the session (an exited end used to leak it)
            try:
                await self.stream.aclose()
            except Exception as exc:  # noqa: BLE001 - a failed close never turns an end into an error
                self.log.add("note", f"closing the stream failed: {type(exc).__name__}")
        if self._scope is not None:
            self._scope.cancel()

    def _unhook_all(self) -> None:
        for remove in self._unhooks:
            with contextlib.suppress(Exception):
                remove()
        self._unhooks.clear()

    async def lost(self, why: str, link_only: bool = False, *, force_latch: bool = False) -> None:
        """R1.4 (c), idempotent and in S3's order: (1) mark ended, (2) fail the waiting request, (3) under the client's lock latch
        or run the resume proof, (4) record the end and remove the record once the latch is written or the app proved moved. The
        DISARM is marked owed, never sent (N4)."""
        marked = self._mark_lost(why)
        if marked is not None:
            await self._lost_body(why, marked, link_only, force_latch)

    def _mark_lost(self, why: str) -> tuple[bool, str] | None:
        """Steps (1) and (2), synchronous: no await between the check and the mark, so two callers cannot both start a loss."""
        if self._lost_started or self.ended is not None:  # an end that finished cleanly is not a loss, whatever the reader sees after it
            return None
        self._lost_started = True
        was_stopped = self.state == "stopped" or self.any_z
        kind = self.kind or ""
        self.state = "ended"
        self.ended = Ended(f"lost: {why}", kind, False, "")  # (1): no new request is sent
        if self._waiter is not None:  # (2)
            self._waiter.error = Unknown(Reason.CATCH_LOST, why)
            self._waiter.event.set()
        self.disarm_owed = True
        if self._on_lost is not None:
            self._on_lost()
        return was_stopped, kind

    async def _lost_body(self, why: str, marked: tuple[bool, str], link_only: bool, force_latch: bool) -> None:
        was_stopped, kind = marked
        with anyio.CancelScope(shield=True):
            try:
                await self.stream.aclose()  # S7: the old socket goes first, so the proof's fresh connection does not compete with it
            except Exception as exc:  # noqa: BLE001 - S8: nothing from the close may escape into the server's task group
                self.log.add("note", f"closing the old stream failed: {type(exc).__name__}")
            async with self._lock:  # (3)
                moved = False
                if not was_stopped and not force_latch:
                    try:
                        moved = await self._proof() == ""  # "" is the proof's word for "the frame counter advanced"
                    except Exception as exc:  # noqa: BLE001 - a proof that cannot run proves nothing: latch
                        self.log.add("note", f"the resume proof failed: {type(exc).__name__}")
                if moved:
                    self.ended = Ended(f"lost: {why}", kind, False, "failed", Reason.CATCH_LOST)
                else:
                    reason = Reason.CATCH_LOST_STOPPED if was_stopped else Reason.CATCH_LOST
                    text = (
                        "the app was stopped under the debugger: if Luma's crash screen shows, press A; if the console is frozen, hold the power button to turn it off (not Rosalina's Reboot); then clear the latch" if was_stopped
                        else "the app may not be running; check it, then clear the latch"
                    )  # fmt: skip
                    if self.any_z:
                        text += "; breakpoints may still be in the app's code: reboot the console before trusting it"
                    if link_only:
                        text += "; the debugger connection may still be fine: check, then clear"
                    written = True
                    try:
                        await self._latch(reason, f"{why}: {text}")
                    except Exception as exc:  # noqa: BLE001 - S8: a failed latch write must not cancel the server; the record stays
                        written = False
                        self.log.add("note", f"the latch write failed: {type(exc).__name__}")
                    self.ended = Ended(f"lost: {why}", kind, written, "unknown", reason)
                    self.loss_reported = written  # B1: the written latch is the one UNKNOWN of this loss; a failed write is raised by the first tool
                    if not written:
                        self._unhook_all()
                        if self._scope is not None:
                            self._scope.cancel()
                        return
                catchrecord.remove(self.console_id, self._record_dir)  # (4): only now
        self._unhook_all()
        self.log.add("note", f"catch lost: {why}")
        if self._scope is not None:
            self._scope.cancel()

    async def end(
        self, *, kill_if_stopped: bool = False, why: str = "asked", kill: bool = False, close_app: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        """R1.4: a running session ends with ``D;pid`` (reply checked); a stopped one only with ``kill_if_stopped`` (``vKill``, the
        caller proves the process gone with ``osdata``). Returns "detached", "killed" or "exited" (the app ended by itself while a
        svcBreak was stepped past; no ``D`` went out). A session lost in that window raises ``Unknown``."""
        if self.ended is not None:
            raise Refused(Reason.CATCH_STOPPED if self.ended.why.startswith("lost") else Reason.BAD_ARGUMENT, f"the catch already ended: {self.ended.why}")
        if self.mode == NEXT_APP and kill and self.state == "running":
            await self._detach_checked(why)  # state table: ``D;pid`` -> ``OK`` + EOF, then APP_CLOSE
            await self._close_after_detach(close_app)
            return "killed"
        if kill and self.state == "running":
            try:
                await self.interrupt_and_wait()  # a running app is killed after a halt; vKill is a stopped-state command
            except (Refused, Failed):  # K6-G: an exit while the \x03 waited is Failed(catch_stopped); ``ended`` tells it from a real failure
                if self.ended is None:
                    raise
            if self.ended is not None:  # the app exited as the interrupt arrived: it is gone, nothing to kill
                return "killed"
            self.state = "stopped"
        if self.state == "stopped" and self.kind == "svcbreak" and not kill_if_stopped and not kill:
            again = await self.continue_past_svcbreak()  # the app's own break: step past it, run, then the running-app path below
            if again is not None:
                raise Failed(Reason.CATCH_STOPPED, f"{again.text()}; it stays stopped: {STOPPED_EXITS}")  # H1-3: the P and c went out
            if self.ended is not None:  # the session ended during the watch: no D went out, so it is never "detached" (C1-E 1)
                if self.ended.why == "exited":
                    return "exited"
                raise Unknown(self.ended.reason or Reason.CATCH_LOST, f"the catch ended while the app ran past its svcBreak, and no detach was sent: {self.ended.why}")
        if self.state == "stopped":
            if not kill_if_stopped and not kill:
                raise Refused(Reason.CATCH_STOPPED, f"the caught app is stopped ({self.kind or 'unknown'}): {STOPPED_EXITS}")
            if self.mode == NEXT_APP:
                await self.detach_stopped(why, close_app)  # LF-7 Q2: detach (non-fault stops), then the HOME route; never APP_CLOSE while attached
                await self._close_after_detach(close_app)
                return "killed"
            try:
                reply = await self.request(f"vKill;{self.pid:x}", "any")
            except (Refused, Failed):
                reply = b""
            if not (reply == b"OK" or reply[:1] in (b"W", b"X")) and self.ended is None:
                raise Unknown(Reason.CATCH_LOST, f"vKill answered {reply[:40]!r}")
            await self._finish(Ended(why, self.kind or "", False, "ok"), remove_record=True)
            return "killed"
        await self._detach_checked(why)
        return "detached"

    async def _detach_checked(self, why: str) -> None:
        """The checked ``D;pid`` of a running session (clears every Z first); finishes the session. On BASE+3 the ``OK`` is followed by EOF."""
        if self.state == "running":
            self._interrupt_sent = False
        for kind, address, size in list(self.points):  # R3: each Z is cleared with its own exact z before the detach (Luma's D leaves a second watchpoint armed)
            try:
                await self.clear_point(kind, address, size)
            except RspError as exc:
                await self.lose(f"clearing a break before the detach failed: {exc}", force_latch=True)
                raise Unknown(Reason.CATCH_LOST, "a break could not be cleared before the detach") from exc
        if self.mode == NEXT_APP:
            self._eof_expected = True
        self._hold_deferred = True  # the D releases the app from an F request too (Luma gdb.c GDB_DetachFromProcess); an m after it has no process
        try:
            reply = await self.request(f"D;{self.pid:x}", "any")
        except Failed as exc:  # H1-6: a stop answered the D: whether the stub detached is unknown
            if self.ended is not None:
                raise
            await self.lose("a stop answered the detach: whether the stub detached is unknown", force_latch=True)
            raise Unknown(Reason.CATCH_LOST, "a stop answered the detach; the app may or may not be detached") from exc
        finally:
            self._hold_deferred = False
        if self._deferred:
            self.log.add("note", f"the app's file request {self._deferred[0][:24]!r} got no answer: the detach ended it")
            self._deferred.clear()
        if reply != b"OK":
            await self.lose(f"detach not confirmed (answered {reply[:24]!r})", force_latch=True)
            raise Unknown(Reason.CATCH_LOST, "the detach was not confirmed")
        await self._finish(Ended(why, self.kind or "", False, "ok"), remove_record=True)

    async def detach_stopped(self, why: str, close_app: Callable[[], Awaitable[None]] | None = None) -> None:
        """The checked ``D;pid`` of a STOPPED next_app session, for a close that follows (LF-7 ruling Q2: the host detaches, then closes; APP_CLOSE is
        never sent while the debugger holds the app). Only a breakpoint, svcBreak or interrupt stop is detached: a fault (or any other stop) is
        REFUSED ``catch_stopped`` and stays stopped. Nothing is sent when there is no close to follow. Finishes the session; the caller closes."""
        if self.ended is not None or self.mode != NEXT_APP or self.state != "stopped":
            raise Refused(Reason.BAD_ARGUMENT, "only a stopped next-app session is detached for a close")
        if self.kind not in DETACHABLE_STOPS:
            raise Refused(Reason.CATCH_STOPPED, f"the caught app is stopped on a {self.kind or 'stop of unknown kind'} and is never detached: {STOPPED_EXITS}")
        if (close_app or self._close_app) is None:
            raise Refused(Reason.CATCH_STOPPED, f"the caught app is stopped and this run has no APP_CLOSE: {STOPPED_EXITS}")
        await self._detach_checked(why)

    async def _close_after_detach(self, close_app: Callable[[], Awaitable[None]] | None = None) -> None:
        """next_app, after the detach: the close ends the application (its gone-poll is the proof). ``close_app`` is the CALLING tool's own
        hook (LF-7c1 B2: its effect mark and HOME press land on the live session, so a deadline answers UNKNOWN); the launch-time one is the
        fallback. A failure propagates."""
        close = close_app or self._close_app
        if close is None:
            raise Refused(Reason.BAD_ARGUMENT, "this catch run has no APP_CLOSE (the link route is not wired); the app stays running")
        await close()

    async def idle_check(self, now: float, idle_s: float) -> bool:
        """R1.6: a RUNNING session idle for ``idle_s`` ends itself with a checked ``D``; a stopped one never does. True when it
        ended. The caller runs this under the gate's mutex, skipping the tick when a tool holds it."""
        if self.ended is not None or self.state != "running" or now - self.last_used < idle_s:
            return False
        try:
            await self.end(why="idle 30 min")
        except (Unknown, Refused, Failed):
            return self.ended is not None
        return True

    async def shutdown(self) -> None:
        """R1.10: stopped, latch ``catch_lost_stopped`` through the durable latch; running, a checked ``D`` (else latch)."""
        if self.ended is not None:
            return
        if self.state == "stopped" or self.any_z:
            await self._latch(Reason.CATCH_LOST_STOPPED, "the server shut down with the caught app stopped; the app was stopped under the debugger: if Luma's crash screen shows, press A; if the console is frozen, hold the power button to turn it off (not Rosalina's Reboot); then clear the latch")
            self._lost_started = True
            await self._finish(Ended("shutdown", self.kind or "", True, "unknown", Reason.CATCH_LOST_STOPPED), remove_record=True)
            return
        try:
            with anyio.CancelScope(shield=True):  # N2: the checked D finishes even when the server's group is being cancelled
                await self.end(why="shutdown")
        except (Unknown, Refused, Failed):
            if self.ended is None or not self.ended.latched:
                await self._latch(Reason.CATCH_LOST, "the server shut down and the detach was not confirmed")


def catch_guard(client: Any) -> Any:
    """R1.7: the two-line check of a tool a live catch makes unsafe. ``None`` when no session is live, else REFUSED ``catch_live``
    (or ``catch_stopped`` when the caught app is stopped on a fault). Use: ``if (held := catch_guard(client)) is not None: return held``."""
    from threeds_mcp.server.results import refused  # noqa: PLC0415

    session = getattr(client, "catch_session", None)
    if session is None or session.ended is not None:
        return None
    reason = Reason.CATCH_STOPPED if session.state == "stopped" else Reason.CATCH_LIVE
    return refused(reason, f"a catch run holds {session.name}: end it with n3ds_catch_end first")
