"""The fenced GDB client (PLAN 3.5): implements the facade's ``gdb`` protocol and the attach-time tools' logic.

Attaching halts a process on a real console, so every halting operation (read, kill, launch) follows ONE rule:

* "possibly halted" is true BEFORE the first byte of ``vAttach`` / ``vRun`` is sent, and clears only when a
  resume or detach is confirmed by its reply (``D`` answered ``OK``, or ``c`` acked);
* on EVERY exit path (error, ``OSError``, cancel, timeout, transport failure) a shielded, bounded cleanup runs:
  ``D`` with its reply checked. If that cannot be confirmed the socket is closed and the result is
  ``Unknown`` (the gate latches); a cancel cannot raise, so it sets ``unconfirmed_halt`` instead;
* a transport failure while possibly halted is ``Unknown``: no re-check is tried on a broken connection;
* only a MANIFEST process, never one on the denylist (``policy``), both refused before any packet; exactly one
  process may carry the name; reads only inside the manifest's declared regions;
* after attaching and before any read, the manifest's ``g_build_id`` is compared with the last block of
  ``boot.txt``; a mismatch detaches (reply checked) and is ``FAILED`` ``BUILD_MISMATCH``, never ``REFUSED``;
* ``(chunks + attach + build read + detach) x rtt_p99`` must fit in ``halt_budget_s`` (else REFUSED) and every
  packet of a halt runs under ``budget - elapsed``; on expiry the socket is CLOSED (Luma then detaches and
  resumes the process), reopened, and ``osdata`` is checked to see the process still runs;
* a crash while attached (a stop reply where a memory reply belongs) is saved to the run folder AFTER the
  socket is dropped, and raised as ``Unknown``. ``k`` is sent only by ``kill`` (needs ``gdb_attach`` and ``gdb_kill``).

One control connection, serialised by a lock. The vFile port belongs to lane F; nothing here touches it.
"""

from __future__ import annotations

import logging
import math
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import anyio
import anyio.abc
from anyio.abc import SocketAttribute

from threeds_mcp.config import state_dir
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.bootinfo import BootBlock, parse_last_block
from threeds_mcp.gdb.catch import CatchSession, set_keepalive
from threeds_mcp.gdb.hostfence import HostFence, is_host
from threeds_mcp.gdb.policy import is_denied, normalise
from threeds_mcp.gdb.rsp import (
    MEM_READ_MAX,
    RspError,
    RspReplyError,
    RspStream,
    RspTimeout,
    RspUnexpectedStop,
    decode_memory,
    is_stop_reply,
    parse_cfw_version,
    parse_processes,
    stop_pid,
    stop_signal,
)
from threeds_mcp.manifests.boot import boot_path, process_key
from threeds_mcp.server.facade import (
    CalibrationFacade,
    ClockFacade,
    FilesFacade,
    LumaCheck,
    LumaInfo,
    Manifest,
    ManifestsFacade,
    ProcessInfo,
    RunFacade,
)
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown
from threeds_mcp.testapp import TEST_APP_NAME, TEST_APP_TITLE_ID

GDB_PORT = 4000  # Rosalina's first debug port; extended mode attaches any process by pid
MAX_READ_BYTES = 4096
RECONNECT_PAUSE_S = 0.2  # Luma frees the port's context on its next poll; connect too soon and it is dropped
SIGTRAP = 5
SD_MEDIA = "1"  # vRun media type: SD card
DETACH_FLOOR_S = 0.5  # a detach is always allowed this long, even when the halt budget is spent
EDGE_PROBE_S = 0.005
STOP_DRAIN_S = 0.02
CLEANUP_BOUND_S = 1.0  # the shielded cleanup of a halted target (a checked ``D``) gets this long, then the socket is closed
LAUNCH_POLL_S = 0.25  # pause between osdata polls while waiting for a launched app to appear
LAUNCH_APPEAR_FACTOR = 1.5  # ... for at most this many rsp timeouts
NEXT_APP_PORT_OFFSET = 3  # Luma's debug-next application port is the GDB base port + 3 (include/gdb.h)
VRUN_FLAG = "gdb_launch_vrun"  # retired by LF-5, revived by LF-6a as the only door to the vRun route (no S-LF ledger will clear it again)
APPLICATION_HIGH = 0x00040000  # a title id with this high word is an SD application
LINK_LAUNCH_FLAG = "link_launch_app"  # in ``calibration.FLAG_NAMES``; set only from a passed S-LF ledger


@dataclass(frozen=True)
class AppStart:
    """What APP_LAUNCH answered OK (LF-4, from ``install/link_launch.py``): ``caught`` (the next-app context holds the process) and its pid."""

    caught: bool
    pid: int  # 0: unknown (a lost reply settled by OP_QUERY done-ok); the BASE+3 stop pid is then matched against osdata

T = TypeVar("T")


class GdbError(RuntimeError):
    """The console side failed in a way the caller should hear about (maps to ``FAILED``, with ``reason``)."""

    def __init__(self, text: str, reason: Reason = Reason.GDB_UNAVAILABLE) -> None:
        super().__init__(text)
        self.reason = reason


class HaltExpired(GdbError):
    """The halt budget ran out: the socket was closed (the process resumed) and ``osdata`` re-checked."""

    def __init__(self, halt_s: float, process_running: bool) -> None:
        super().__init__(f"halt budget exceeded after {halt_s:.2f} s; socket closed, process resumed", Reason.DEADLINE)
        self.halt_s = halt_s
        self.process_running = process_running


class BuildMismatch(GdbError):
    """The running process is not the build ``boot.txt`` describes. The target was halted and has been detached."""

    def __init__(self, text: str) -> None:
        super().__init__(text, Reason.BUILD_MISMATCH)


class _Expired(Exception):
    """Internal: the halt deadline passed while a process was halted."""


class _Crash(Exception):
    """Internal: a stop reply arrived where a memory reply belongs."""

    def __init__(self, reply: bytes) -> None:
        super().__init__(reply.decode(errors="replace"))
        self.reply = reply


@dataclass
class _Halt:
    """One halting operation: ``possibly`` is set before the first halting byte, cleared only by a confirmed resume."""

    started: float
    possibly: bool = False


@dataclass(frozen=True)
class Attached:
    """A process this connection left attached and continued (``gdb_read_running``)."""

    pid: int
    name: str


@dataclass(frozen=True)
class ReadStamp:
    """Host wall times around the memory read of the last ``read``, and how long the process was halted."""

    wall_before: float
    wall_after: float
    halted: bool
    halt_s: float


LOG = logging.getLogger(__name__)
Connector = Callable[[str, int], Awaitable[anyio.abc.ByteStream]]
EventHook = Callable[[str, str], None]  # (event, manifest name): "link_lost" / "process_changing" (wiring)
BootHook = Callable[[str, str], None]  # (manifest name, boot.txt text): the wiring refreshes the readable regions
ProcessesHook = Callable[[list[ProcessInfo]], object]  # every ``osdata`` process list the client reads (the wiring: hush entries)
HelloSeen = Callable[[Manifest, int], bool]  # (manifest, pid): a probe ``hello`` was answered in that pid (PLAN 3.8, m13(a))


def _detach_packet(conn: RspStream) -> str:
    """``D;pid``: qSupported always offers multiprocess+, so Luma refuses a bare ``D`` with E8a and detaches nothing (debug.c:155-171)."""
    return "D" if conn.attached_pid is None else f"D;{conn.attached_pid:x}"


def _in_probe_tree(path: str) -> bool:
    """Is ``path`` inside the probe tree, by the files policy's own test (canonical form, case-insensitive; RECHECK Rm5)? A path
    that does not canonicalize is not (the generic ``get`` then refuses it with its own reason)."""
    from threeds_mcp.files.paths import PathError, canonical  # noqa: PLC0415 - deferred: the files package imports the server package
    from threeds_mcp.files.policy import in_probe_tree  # noqa: PLC0415

    try:
        return in_probe_tree(canonical(path))
    except PathError:
        return False


async def _tcp_connect(host: str, port: int) -> anyio.abc.ByteStream:
    """Dial the console's GDB stub. ``TCP_NODELAY`` is set on purpose: asyncio already does it, but an RSP exchange is
    many small packets and the option is part of the contract, not an accident of the event loop. A failing
    ``setsockopt`` raises (the connection is not used)."""
    stream = await anyio.connect_tcp(host, port)
    raw = stream.extra(SocketAttribute.raw_socket, None)
    if raw is not None:
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return stream


SELECTED_TEXT = (
    "a process was selected in Rosalina's debugger (Process list \u2192 Debug); "
    "Luma released it when the server disconnected; call again"
)


@dataclass
class CatchDeps:
    """What the wiring gives the client for catch runs (``gdb/`` imports nothing from ``server/``'s gate): ``latch(console_id,
    reason, text)`` is ``Gate.latch_from_task``; ``touch`` is ``MachineLock.touch``; ``hooks(session)`` registers the
    ``LinkWatch`` and link STATUS hooks and returns their removers; ``run_dir`` is where ``<run>/catch/`` lives (None: no files)."""

    latch: Callable[[str, Reason, str], Awaitable[None]]
    console_id: str = "n1"
    touch: Callable[[], None] | None = None
    hooks: Callable[[CatchSession], list[Callable[[], None]]] | None = None
    run_dir: Callable[[], Path | None] | None = None
    record_dir: Path | None = None
    boot_count: Callable[[], int | None] | None = None
    armed_bits: Callable[[], int] | None = None
    mark_owed: Callable[[str], None] | None = None  # LaunchArming.mark_owed: a lost session marks its DISARM owed, never sends it
    symbolize: Callable[[str], Callable[[Any, list[dict[str, Any]]], list[str]] | None] | None = None  # process name -> the session's frame hook


class _UnlockedReader:
    """The resume proof's view of the client: ``lost()`` holds the client's ``_lock`` while it runs the proof, so its reads must not
    take it again (anyio's lock is not re-entrant)."""

    def __init__(self, client: GdbClient) -> None:
        self._client = client

    def resolve_target(self, target: str) -> Manifest:
        return self._client.resolve_target(target)

    async def read(self, target: str, symbol: str, count: int) -> bytes:
        return await self._client.read(target, symbol, count, _locked=False)


class GdbClient:
    """Implements ``GdbFacade`` (``processes``, ``read``, ``last_luma``, ``check``) plus ``kill`` / ``launch`` / ``clock_refresh`` helpers."""

    def __init__(
        self,
        *,
        host: str | Callable[[], str],
        calibration: CalibrationFacade,
        manifests: ManifestsFacade,
        files: FilesFacade,
        clock: ClockFacade,
        run: RunFacade,
        port: int = GDB_PORT,
        reconnect_pause_s: float = RECONNECT_PAUSE_S,
        connector: Connector | None = None,
        on_event: EventHook | None = None,
        on_boot: BootHook | None = None,
        hello_seen: HelloSeen | None = None,
        on_processes: ProcessesHook | None = None,
        boot_get: Callable[[str], Awaitable[bytes]] | None = None,
    ) -> None:
        self._host = host
        self._boot_get = boot_get  # reads an app's own boot file (the wiring passes the link read; None = the vFile ``files.get``)
        self._hello_seen = hello_seen  # wired by the main loop from appprobe (gdb/ imports nothing from appprobe/)
        self._on_processes = on_processes  # same: ``ProbeService.note_processes`` drops hush entries of pids that are gone
        self._on_event = on_event
        self._on_boot = on_boot
        self._port = port
        self._calibration = calibration
        self._manifests = manifests
        self._files = files
        self._clock = clock
        self._run = run
        self._pause = reconnect_pause_s
        self._connector = connector or _tcp_connect
        self._lock = anyio.Lock()
        self._conn: RspStream | None = None
        self._check: LumaCheck | None = None
        self._renew_due = False  # set by ``renew``: the kept connection is dropped before its next use
        self._luma: LumaInfo | None = None
        self._attached: Attached | None = None
        self._owned: set[str] = set()
        self._close_ordered: set[str] = set()  # normalised names of apps this server told the module to close (the order went out, or may have)
        self.host_fence = HostFence()  # K4b: inert until the wiring gives it the run id (every host door stays shut)
        self._catch: CatchSession | None = None  # the last (or live) catch session; ``_live_catch`` says whether it still holds the target
        self._spawn: Callable[..., object] | None = None  # late-bound: the task group does not exist when the wiring is built (N4)
        self._catch_deps: CatchDeps | None = None
        self.catch_note = ""  # why the last catch=true launch ran uncaught ("" when it was caught or not asked)
        self._closed_at: float | None = None
        self.connections = 0
        self.last_read: ReadStamp | None = None
        self.unconfirmed_halt: str | None = None  # set when a CANCEL left a halt that no reply confirmed as resumed (the gate must latch)
        self.unconfirmed_halts = 0  # how many times unconfirmed_halt was set: the gate latches when it grows during a call

    # ---- small helpers --------------------------------------------------------------------------
    @property
    def _rsp_timeout(self) -> float:
        return self._calibration.param("rsp_timeout_s")

    def _require_flag(self, flag: str) -> None:
        if not self._calibration.flag(flag):
            raise Refused(Reason.FLAG_OFF, f"flag {flag} is off")

    @staticmethod
    def _is_application(manifest: Manifest) -> bool:
        """True for an SD application (title high word 00040000): the only titles the link's APP_LAUNCH / APP_CLOSE route owns. vRun,
        ``k`` and ``vKill`` are never used on one: COMBO-1 measured vRun as broken (the app is created but frozen) and ``k`` as leaving
        the app listed (LF-6a, review lf-asbuilt findings 2 and 3)."""
        try:
            return int(manifest.title_id, 16) >> 32 == APPLICATION_HIGH
        except (TypeError, ValueError):
            return False

    def resolve_target(self, target: str) -> Manifest:
        """The manifest process ``target`` names (process name or manifest name); ``Refused`` for a denylisted or unknown one.

        Both names are denylist-checked before any packet is sent.
        """
        if is_denied(target):
            raise Refused(Reason.BAD_ARGUMENT, f"{target!r} is on the never-attach list")
        manifest = self._manifests.for_process(target) or self._manifests.get(target)
        if manifest is None:
            raise Refused(Reason.BAD_ARGUMENT, f"{target!r} is not a manifest process")
        if is_denied(manifest.process_name):
            raise Refused(Reason.BAD_ARGUMENT, f"{manifest.process_name!r} is on the never-attach list")
        return manifest

    @staticmethod
    def _unique(found: list[ProcessInfo], name: str) -> ProcessInfo | None:
        """The one process called ``name``, None when there is none; two or more are ``Refused`` (the name is the only identity)."""
        matches = [p for p in found if normalise(p.name) == normalise(name)]
        if len(matches) > 1:
            raise Refused(Reason.BAD_ARGUMENT, f"{len(matches)} processes are called {name}: the target is ambiguous, nothing was attached")
        return matches[0] if matches else None

    def _event(self, event: str, name: str = "") -> None:
        """Tell the wiring (``on_event``): ``link_lost`` when a live connection is found dead, ``process_changing``
        before a kill or launch (the old process's addresses must not stay readable)."""
        if self._on_event is not None:
            self._on_event(event, name)

    # ---- catch sessions (KIT-PLAN R1.4) ---------------------------------------------------------------
    def configure_catch(self, deps: CatchDeps) -> None:
        self._catch_deps = deps

    def set_spawn(self, spawn: Callable[..., object] | None) -> None:
        """``task_group.start_soon`` once the server's task group is open; None at shutdown. A catch asked before it is REFUSED."""
        self._spawn = spawn

    @property
    def catch_session(self) -> CatchSession | None:
        """The last catch session of this run (live or ended), or None."""
        return self._catch

    def _live_catch(self) -> CatchSession | None:
        session = self._catch
        return session if session is not None and session.ended is None else None

    def _conn_for(self, purpose: str) -> None:
        """R1.4 (e): called inside ``_drop``, ``_open`` and ``_ensure`` so a site added later cannot skip it. With no session it does
        nothing; with one live, a site that would drop, open or hand out a socket is REFUSED and the session's socket stays open."""
        session = self._live_catch()
        if session is None:
            return
        reason = Reason.CATCH_STOPPED if session.state == "stopped" else Reason.CATCH_LIVE
        raise Refused(reason, f"a catch run holds {session.name}: {purpose} would detach it")

    def _set_attached(self, attached: Attached | None) -> None:
        """The one place ``_attached`` is set (R1.4 (g)): never beside a live session."""
        assert attached is None or self._live_catch() is None  # noqa: S101
        self._attached = attached

    # ---- connection -------------------------------------------------------------------------------
    @property
    def _answer_owed(self) -> bool:
        """True when a request on the control connection never got its answer: a late one would be read as the next request's."""
        return self._conn is not None and self._conn.pending

    async def _drop(self) -> None:
        """Close the control connection (Luma detaches and resumes whatever it held) and forget its state."""
        self._conn_for("dropping the connection")
        conn, self._conn = self._conn, None
        self._check = None
        self._attached = None
        self._renew_due = False
        if conn is not None:
            await conn.aclose()
            self._closed_at = anyio.current_time()

    def renew(self) -> None:
        """The machine lock was away: the next use of the control connection drops it (and what was attached) and opens anew.
        It sends nothing and may be called without the client's lock."""
        self._renew_due = True

    async def _renew_if_due(self) -> None:
        """Called under ``_lock`` before anything looks at or uses the kept connection."""
        if self._renew_due:
            await self._drop()

    @staticmethod
    async def _status_ok(conn: RspStream, timeout: float) -> bool:
        """W0: the first packet of every connection is ``?``; only an exact ``W00`` (nothing attached) passes.
        Any other well-formed reply is "a process is selected". A timeout or transport error raises, and the
        handshake handler classifies it as it always did."""
        return await conn.transact("?", timeout) == b"W00"

    def _raw_conn(self, purpose: str) -> RspStream | None:
        """The control connection for a site that talks to it directly (R1.4 (e)): the guard first, so under a live catch session
        the site is REFUSED and never sees a socket the reader owns."""
        self._conn_for(purpose)
        return self._conn

    async def _open(self) -> LumaCheck:
        """Connect, negotiate, and read the Luma version: a NEW connection is a NEW Luma check."""
        self._conn_for("opening a new connection")
        await self._drop()
        if self._closed_at is not None:
            wait = self._pause - (anyio.current_time() - self._closed_at)
            if wait > 0:
                await anyio.sleep(wait)
        host = self._host() if callable(self._host) else self._host
        timeout = self._rsp_timeout
        try:
            with anyio.fail_after(timeout):
                raw = await self._connector(host, self._port)
        except (OSError, TimeoutError) as exc:
            if isinstance(exc, ConnectionRefusedError) or isinstance(exc.__cause__, ConnectionRefusedError):
                return LumaCheck(True, "", False)  # the console answered "nothing listens": the debugger is off
            return LumaCheck(False, error=f"cannot connect to the GDB port: {type(exc).__name__}")
        self.connections += 1
        conn = RspStream(raw)
        try:
            if not await self._status_ok(conn, timeout):
                await conn.aclose()  # W0: Luma detaches and resumes the process, the selection is cleared
                self._closed_at = anyio.current_time()
                return LumaCheck(False, error=SELECTED_TEXT)
            await conn.transact("qSupported:multiprocess+;swbreak+;vContSupported+", timeout)
            if await conn.transact("!", timeout) != b"OK":
                raise RspError("extended mode refused")
            annexes = re.findall(r'<column name="[Tt]ype">([^<]*)</column>', await conn.osdata("", timeout))
            names = [a for a in annexes if "cfw" in a.lower()]
            version = parse_cfw_version(await conn.osdata(names[0], timeout)) if names else ""
        except (RspError, OSError) as exc:
            await conn.aclose()
            return LumaCheck(False, error=f"GDB handshake failed: {exc}")
        except BaseException:
            await conn.aclose()  # a cancel mid-handshake must not leak the socket (a Luma port context)
            raise
        if not version:
            await conn.aclose()
            return LumaCheck(False, error="could not read the Luma version from osdata")
        self._conn = conn
        self._check = LumaCheck(True, version, True)
        self._luma = LumaInfo(version, True, self._clock.mono())
        return self._check

    def _require(self, check: LumaCheck) -> None:
        """Gate step 7's rules, applied again by every attach (a facade consumer may skip the gate's check)."""
        if not check.ok:
            raise Refused(Reason.GDB_UNAVAILABLE, check.error)
        if not check.debugger_on:
            raise Refused(Reason.DEBUGGER_OFF, "enable the debugger in Rosalina's menu")
        accepted = self._calibration.accepted_luma()
        if check.version not in accepted:
            raise Refused(Reason.LUMA_VERSION, f"Luma {check.version!r}; accepted: {', '.join(accepted)}")

    async def _ensure(self) -> RspStream:
        """The checked control connection; a new one (with a new Luma check) when there is none or it still owes an answer."""
        self._conn_for("handing out the control connection")
        await self._renew_if_due()
        usable = self._conn is not None and self._check is not None and not self._answer_owed
        check = self._check if usable else await self._open()
        self._require(check)
        assert self._conn is not None  # a passing check always has a connection  # noqa: S101
        return self._conn

    async def _list(self) -> tuple[RspStream, list[ProcessInfo]]:
        """``osdata`` processes; a reused connection that fails is replaced once (a reboot looks like this)."""
        for attempt in (1, 2):
            session = self._live_catch()
            if session is not None:  # R1.4 (e): the osdata goes through the session; a failure there is the session's loss
                found = [ProcessInfo(pid, name) for pid, name in parse_processes(await session.osdata())]
                self._note_processes(found)
                return session.stream, found
            await self._renew_if_due()  # before ``reused``: a renewed connection is no lost link
            reused = self._conn is not None and not self._answer_owed  # one that owes an answer is replaced, not found dead
            conn = await self._ensure()
            try:
                text = await conn.osdata("processes", self._rsp_timeout)
                found = [ProcessInfo(pid, name) for pid, name in parse_processes(text)]
                self._note_processes(found)
                return conn, found
            except (RspError, OSError) as exc:
                await self._drop()
                if reused and attempt == 1:
                    self._event("link_lost")  # a connection that worked before is dead (a reboot looks like this)
                if not (reused and attempt == 1):
                    raise GdbError(f"osdata failed: {exc}") from exc
        raise GdbError("osdata failed")  # pragma: no cover - the loop always returns or raises

    def _note_processes(self, found: list[ProcessInfo]) -> None:
        """Tell the wiring about a process list just read. A hook that fails must never fail the read (it only prunes records)."""
        if self._on_processes is None:
            return
        try:
            self._on_processes(found)
        except Exception:  # noqa: BLE001 - bookkeeping: logged, never raised into a tool
            LOG.exception("the process-list hook failed")

    # ---- facade: check, last_luma, processes ----------------------------------------------------------
    def last_luma(self) -> LumaInfo | None:
        """The cached Luma version of the last GDB connection, or None. Never connects."""
        return self._luma

    async def check(self) -> LumaCheck:
        """Luma version and debugger state, once per connection (gate step 7). Connects when needed."""
        async with self._lock:
            if self._live_catch() is not None and self._check is not None:
                return self._check  # the reader owns the socket: a session's check is its cached one (a loss is the session's)
            await self._renew_if_due()
            if self._conn is not None and self._check is not None:
                closed = await self._conn.peer_closed(EDGE_PROBE_S)
                if not closed and not self._answer_owed:
                    return self._check
                await self._drop()  # the console went away (a reboot), or an answer is owed: the next check is a new one
                if closed:
                    self._event("link_lost")
            return await self._open()

    async def processes(self) -> list[ProcessInfo]:
        """List processes (``osdata``); no attach."""
        async with self._lock:
            if self._attached is not None and self._live_catch() is None:
                await self._drop()
            _, found = await self._list()
            return found

    # ---- boot.txt, symbols ---------------------------------------------------------------------------
    async def _boot(self, manifest: Manifest, *, _locked: bool = True) -> BootBlock:
        return (await self._boot_text(manifest, _locked=_locked))[0]

    async def _boot_text(self, manifest: Manifest, *, _locked: bool = True) -> tuple[BootBlock, str]:
        """(the last boot block, the boot file text it came from): no shared attribute is read between awaits."""
        path = boot_path(manifest)
        if path is None:
            raise Refused(Reason.BAD_ARGUMENT, f"manifest {manifest.name} lists no boot.txt")
        in_probe = _in_probe_tree(path)
        if in_probe:  # path-based, whatever the flags (review M2): a boot file the app owns keeps Phase 1's rules
            await self._require_hello(manifest, _locked=_locked)
        from threeds_mcp.files.service import FilesFailed  # noqa: PLC0415 - files/ imports gdb/, so not at module level

        try:
            if in_probe:
                raw = await self._files.get_probe_answer(path, proc8=manifest.process_name[:8])  # type: ignore[attr-defined]
            else:
                raw = await (self._boot_get or self._files.get)(path)
            text = raw.decode(errors="replace")
        except FilesFailed as exc:  # a transport error: say what it was (it used to escape as "internal: FilesFailed")
            LOG.warning("reading %s failed: %s", path, exc.text)
            raise GdbError(f"cannot read {path}: {exc.text}", Reason.GDB_UNAVAILABLE) from exc
        except (OSError, KeyError, ValueError) as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"cannot read {path}: {type(exc).__name__}") from exc
        if "\n" not in text:
            raise GdbError(f"{path} has no complete (newline-terminated) line: the app may be mid-write, try again")
        if self._on_boot is not None:
            self._on_boot(manifest.name, text)  # the manifest registry re-resolves the regions from this boot.txt
        return parse_last_block(text), text

    async def _require_hello(self, manifest: Manifest, *, _locked: bool = True) -> None:
        """A boot file inside the probe tree (``sdmc:/3ds-mcp/probe/``: the probe's own append at ``mcpprobe_start``) is read
        only after a ``hello`` was answered in the running pid (that proves ``mcpprobe_start`` ran, i.e. the app closed its
        boot block; PLAN 3.8). The rule depends on the PATH, never on the flags: with the probe flags off no hello can have
        been answered, so such a read is REFUSED PROBE_ABSENT (fail closed). A boot file the app owns, outside the probe
        tree (the test app's ``sdmc:/3ds-mcp/testapp/boot.txt``), is read as in Phase 1."""
        found = await self.processes() if _locked else (await self._list())[1]  # unlocked: the caller (the resume proof) holds ``_lock``
        pids = [p.pid for p in found if process_key(p.name) == process_key(manifest.process_name)]
        if self._hello_seen is None or len(pids) != 1 or not self._hello_seen(manifest, pids[0]):
            raise Refused(Reason.PROBE_ABSENT, "no `hello` answered in this pid yet: the boot block may still be open")

    async def read_boot(self, target: str) -> tuple[BootBlock, str]:
        """(the last boot block, the boot file text) of manifest process ``target``: one read; appprobe and ``n3ds_peek``
        pass the block on, appprobe also reads the ``mcpprobe_*`` lines from the text."""
        return await self._boot_text(self.resolve_target(target))

    @staticmethod
    def _in_regions(manifest: Manifest, address: int, length: int) -> bool:
        """True when ``address .. address + length`` lies inside ONE region the manifest declares (no wrap-around)."""
        if address < 0 or length < 1 or address + length > 1 << 32:
            return False
        return any(start <= address and address + length <= start + size for start, size in manifest.regions)

    def _build_check(self, manifest: Manifest, boot: BootBlock) -> tuple[int, bytes] | None:
        """(address of the build-id symbol, expected id bytes) when the manifest declares one; ``Refused`` if it cannot be checked."""
        if not manifest.build_id_symbol:
            return None
        address = boot.addresses.get(manifest.build_id_symbol)
        if address is None or not boot.build_id:
            raise Refused(
                Reason.BAD_ARGUMENT,
                f"boot.txt (last block) has no build id or no {manifest.build_id_symbol}_addr: cannot confirm the build",
            )
        expected = boot.build_id.encode()
        if not self._in_regions(manifest, address, len(expected) + 1):
            raise Refused(Reason.BAD_ARGUMENT, f"the address of {manifest.build_id_symbol} in the boot file is outside the regions manifest {manifest.name} declares")
        return address, expected

    def _address(self, manifest: Manifest, boot: BootBlock | None, where: str | int, length: int, label: str | None = None) -> int:
        """The address to read. ``label`` names the symbol when ``where`` is a computed int, so a refusal names the symbol, not a value."""
        if not manifest.regions:
            raise Refused(Reason.BAD_ARGUMENT, f"manifest {manifest.name} declares no memory regions: reads are refused")
        if isinstance(where, int):
            address = where
        elif re.fullmatch(r"0[xX][0-9a-fA-F]+", where.strip()):
            address = int(where, 16)
        else:
            if boot is None or where not in boot.addresses:
                raise Refused(Reason.BAD_ARGUMENT, f"unknown symbol {where!r} (not in the last boot.txt block)")
            address = boot.addresses[where]
            label = where
        if not self._in_regions(manifest, address, length):
            if label is not None:
                raise Refused(Reason.BAD_ARGUMENT, f"the address of {label} in the boot file is outside the regions manifest {manifest.name} declares")
            raise Refused(Reason.BAD_ARGUMENT, f"{address:#x} + {length} is outside the regions manifest {manifest.name} declares")
        return address

    def _halt_budget(self, length: int, *, build_read: bool = True) -> float:
        """The halt budget, after checking every round trip of the halt fits in it (else REFUSED).

        A halt is vAttach + (build-id read) + ceil(length / 512) data reads + D, each one round trip at rtt_p99.
        """
        if not 1 <= length <= MAX_READ_BYTES:
            raise Refused(Reason.BAD_ARGUMENT, f"length must be 1..{MAX_READ_BYTES}")
        budget = self._calibration.param("halt_budget_s")
        trips = 2 + math.ceil(length / MEM_READ_MAX) + (1 if build_read else 0)  # vAttach, D, the data reads, the build-id read
        need = trips * self._calibration.param("rsp_rtt_p99_s")
        if need > budget:
            raise Refused(Reason.HALT_BUDGET, f"a {length}-byte read needs {trips} round trips = {need:.2f} s of halt; the budget is {budget:.2f} s")
        return budget

    # ---- read ---------------------------------------------------------------------------------------
    async def read(self, target: str, where: str | int, length: int, *, _locked: bool = True) -> bytes:
        """Read ``length`` bytes of manifest process ``target`` at a symbol (from ``boot.txt``) or an address.

        Raises ``Refused`` (nothing attached), ``Unknown`` (a crash, a vanished process or a detach that was not
        confirmed: the gate latches), ``HaltExpired`` (budget spent, socket closed, process resumed),
        ``BuildMismatch`` or ``GdbError``.
        """
        manifest = self.resolve_target(target)
        self._require_flag("gdb_attach")
        build_wanted = bool(manifest.build_id_symbol)
        budget = self._halt_budget(length, build_read=build_wanted)
        boot = await self._boot(manifest, _locked=_locked)
        manifest = self.resolve_target(target)  # again: reading boot.txt refreshed the readable regions (wiring)
        address = self._address(manifest, boot, where, length)
        return await self._read_checked(manifest, address, length, self._build_check(manifest, boot), budget, _locked=_locked)

    async def read_symbol_span(
        self, target: str, symbol: str, offset: int, length: int, *, boot: BootBlock | None = None
    ) -> bytes:
        """``length`` bytes at ``offset`` into manifest symbol ``symbol`` of ``target``, with every check ``read`` makes,
        per chunk of at most ``MAX_READ_BYTES`` (PLAN 3.5): the ``gdb_attach`` flag, the halt budget, the region and
        the build id. Adds no address of its own: base = the symbol's address in the boot block. ``Refused`` for a
        symbol the manifest does not declare with a size, a span past that size, or a span outside the regions."""
        manifest = self.resolve_target(target)
        self._require_flag("gdb_attach")
        declared = next((d for d in getattr(manifest, "symbols", ()) if d.name == symbol), None)
        if declared is None or not declared.size:
            raise Refused(Reason.BAD_ARGUMENT, f"{symbol!r} is not a manifest symbol with a declared size")
        if offset < 0 or length < 1 or offset + length > declared.size:
            raise Refused(Reason.BAD_ARGUMENT, f"{symbol} span {offset}+{length} lies outside its declared size {declared.size}")
        boot = boot or await self._boot(manifest)
        manifest = self.resolve_target(target)  # again: reading the boot file refreshed the readable regions (wiring)
        if symbol not in boot.addresses:
            raise Refused(Reason.BAD_ARGUMENT, f"unknown symbol {symbol!r} (not in the last boot block)")
        out = b""
        while len(out) < length:
            chunk = min(length - len(out), MAX_READ_BYTES)
            build = self._build_check(manifest, boot)
            budget = self._halt_budget(chunk, build_read=build is not None)
            address = self._address(manifest, boot, boot.addresses[symbol] + offset + len(out), chunk, label=symbol)
            out += await self._read_checked(manifest, address, chunk, build, budget)
        return out

    async def _read_checked(
        self, manifest: Manifest, address: int, length: int, build: tuple[int, bytes] | None, budget: float, *, _locked: bool = True
    ) -> bytes:
        if not _locked:  # the resume proof runs under the client lock already (a session's ``lost``)
            return await self._read_checked_body(manifest, address, length, build, budget)
        async with self._lock:
            return await self._read_checked_body(manifest, address, length, build, budget)

    async def _catch_read(self, session: CatchSession, manifest: Manifest, address: int, length: int, build: tuple[int, bytes] | None) -> bytes:
        """R1.4 (a): a read of the caught process goes through the session (interrupt, read, continue)."""
        if normalise(manifest.process_name) != normalise(session.name):
            raise Refused(Reason.CATCH_LIVE, f"a catch run holds {session.name}: {manifest.process_name} cannot be read until it ends")
        started = anyio.current_time()
        if build is not None:
            self._verify_build(await session.read(build[0], len(build[1]) + 1), build[1])
        before = self._clock.wall()
        data = await session.read(address, length)
        self.last_read = ReadStamp(before, self._clock.wall(), True, anyio.current_time() - started)
        return data

    async def _read_checked_body(
        self, manifest: Manifest, address: int, length: int, build: tuple[int, bytes] | None, budget: float
    ) -> bytes:
        session = self._live_catch()
        if session is not None:
            return await self._catch_read(session, manifest, address, length, build)
        running_mode = self._calibration.flag("gdb_read_running")
        name = manifest.process_name
        await self._renew_if_due()  # a continued process is read over the kept connection, past ``_ensure`` and ``_list``
        if self._attached is not None and (self._answer_owed or not (running_mode and normalise(self._attached.name) == normalise(name))):
            await self._drop()
        if self._attached is not None:
            return await self._read_running(name, address, length, build)
        _, found = await self._list()
        match = self._unique(found, name)
        if match is None:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} is not running")
        if is_denied(match.name):
            raise Refused(Reason.BAD_ARGUMENT, f"{match.name!r} is on the never-attach list")
        return await self._read_halted(match, address, length, build, budget, leave_running=running_mode)

    async def _timed(self, conn: RspStream, payload: str, halt: _Halt, budget: float, floor: float = 0.0) -> bytes:
        """One request under ``budget - elapsed`` (at least ``floor``); expiry is ``_Expired``, a stray stop reply ``_Crash``."""
        remaining = max(budget - (anyio.current_time() - halt.started), floor)
        if remaining <= 0:
            raise _Expired
        try:
            return await conn.transact(payload, remaining)
        except RspTimeout as exc:
            raise _Expired from exc
        except RspUnexpectedStop as stop:
            raise _Crash(stop.reply) from stop

    async def _mem(self, conn: RspStream, address: int, length: int, halt: _Halt, budget: float) -> bytes:
        out = b""
        while length > 0:
            count = min(length, MEM_READ_MAX)
            reply = await self._timed(conn, f"m{address:x},{count:x}", halt, budget)
            if is_stop_reply(reply):
                raise _Crash(reply)
            out += decode_memory(reply, count)
            address += count
            length -= count
        return out

    async def _detach(self, conn: RspStream, halt: _Halt, budget: float) -> None:
        """``D`` with its reply checked; only ``OK`` clears ``halt.possibly``. Anything else closes the socket and is ``Unknown``."""
        reply = await self._timed(conn, _detach_packet(conn), halt, budget, floor=DETACH_FLOOR_S)
        if is_stop_reply(reply):
            raise _Crash(reply)
        if reply != b"OK":
            await self._drop()  # closing the socket makes Luma resume; no reply confirmed it
            raise Unknown(Reason.INTERNAL, f"detach was not confirmed (answered {reply[:40]!r}); socket closed, the process may have been left halted")
        halt.possibly = False

    async def _release(self, halt: _Halt) -> bool:
        """Cleanup, called in a shielded scope: a checked ``D`` if the connection has no request in flight, else close the socket.

        True when a ``D`` reply confirmed the detach. Bounded by ``CLEANUP_BOUND_S``.
        """
        confirmed = False
        conn = self._raw_conn("cleaning up the control connection")
        if conn is not None and not conn.pending:
            with anyio.move_on_after(CLEANUP_BOUND_S):
                try:
                    confirmed = await conn.transact(_detach_packet(conn), CLEANUP_BOUND_S) == b"OK"
                except (RspError, OSError):
                    confirmed = False
        if confirmed:
            halt.possibly = False
        else:
            await self._drop()
        return confirmed

    async def _fail_halted(self, exc: BaseException, name: str, halt: _Halt) -> BaseException:
        """Bring a possibly halted target back and return what to raise (``exc`` itself when it stands). Runs shielded."""
        with anyio.CancelScope(shield=True):
            if isinstance(exc, _Expired):
                return await self._after_expiry(name, anyio.current_time() - halt.started)
            if isinstance(exc, _Crash):
                return await self._crashed(name, exc.reply)
            if isinstance(exc, (Unknown, Refused)) and not halt.possibly:
                return exc
            if isinstance(exc, Unknown):
                return exc  # it already dropped the socket
            if isinstance(exc, (RspError, OSError)):
                await self._drop()
                if halt.possibly:
                    return Unknown(Reason.INTERNAL, f"GDB transport failed while {name} may have been halted: {exc}; socket closed, no re-check on a broken connection")
                return GdbError(f"GDB transport failed during an operation on {name}: {exc}")
            if not halt.possibly or await self._release(halt):
                return exc
            note = f"{name} may have been left halted: the detach could not be confirmed (socket closed)"
            self.unconfirmed_halt = note
            self.unconfirmed_halts += 1
            return Unknown(Reason.INTERNAL, note) if isinstance(exc, Exception) else exc

    async def _halting(self, name: str, halt: _Halt, body: Callable[[], Awaitable[T]]) -> T:
        """Run ``body`` (which sets ``halt.possibly`` before its first halting byte) with the cleanup on every exit path."""
        self.unconfirmed_halt = None
        try:
            return await body()
        except BaseException as exc:
            failure = await self._fail_halted(exc, name, halt)
            if failure is exc:
                raise
            raise failure from exc

    async def _read_halted(
        self, proc: ProcessInfo, address: int, length: int, build: tuple[int, bytes] | None, budget: float, *, leave_running: bool
    ) -> bytes:
        conn = self._raw_conn("a halted read")
        assert conn is not None  # _list just ensured it  # noqa: S101
        halt = _Halt(anyio.current_time())
        stamps: dict[str, float] = {}

        async def body() -> bytes:
            halt.possibly = True  # BEFORE the first byte of vAttach: Luma halts the process before it replies
            conn.attached_pid = proc.pid
            reply = await self._timed(conn, f"vAttach;{proc.pid:x}", halt, budget)
            if reply[:1] == b"E":
                halt.possibly = False  # the stub said no: nothing was attached
            if not is_stop_reply(reply):
                raise GdbError(f"vAttach of {proc.name} refused: {reply[:40]!r}")
            self._owned.add(normalise(proc.name))
            if stop_signal(reply) != SIGTRAP:
                raise _Crash(reply)
            data = b""
            problem: GdbError | None = None
            try:
                if build is not None:
                    self._verify_build(await self._mem(conn, build[0], len(build[1]) + 1, halt, budget), build[1])
                stamps["before"] = self._clock.wall()
                data = await self._mem(conn, address, length, halt, budget)
                stamps["after"] = self._clock.wall()
            except RspReplyError as exc:
                problem = GdbError(f"memory read of {proc.name} failed: {exc}")
            except BuildMismatch as exc:
                problem = exc
            if problem is None and leave_running:
                await self._continue(conn, halt, budget)
                self._set_attached(Attached(proc.pid, proc.name))
            else:
                await self._detach(conn, halt, budget)  # a failed read detaches too: the process must not stay halted
            if problem is not None:
                raise problem
            return data

        data = await self._halting(proc.name, halt, body)
        self.last_read = ReadStamp(stamps["before"], stamps["after"], True, anyio.current_time() - halt.started)
        return data

    async def _continue(self, conn: RspStream, halt: _Halt, budget: float) -> None:
        """``c``: its ack confirms the resume (the stop reply, if any, comes much later)."""
        remaining = max(budget - (anyio.current_time() - halt.started), DETACH_FLOOR_S)
        try:
            await conn.send_only("c", remaining)
        except RspTimeout as exc:
            raise _Expired from exc
        except RspUnexpectedStop as stop:
            raise _Crash(stop.reply) from stop
        halt.possibly = False

    @staticmethod
    def _verify_build(raw: bytes, expected: bytes) -> None:
        got = raw.split(b"\0", 1)[0]
        if got != expected:
            raise BuildMismatch(
                f"build id mismatch: the running process has {got.decode(errors='replace')!r}, boot.txt says {expected.decode(errors='replace')!r}"
            )

    async def _read_running(self, name: str, address: int, length: int, build: tuple[int, bytes] | None) -> bytes:
        """A read of the process this connection left attached and continued; the build id is checked on every call."""
        conn = self._raw_conn("a running read")
        assert conn is not None  # noqa: S101
        halt = _Halt(anyio.current_time())
        chunks = math.ceil(length / MEM_READ_MAX) + (1 if build is not None else 0)
        try:
            early = await conn.poll_packet(STOP_DRAIN_S)
            if early is not None and is_stop_reply(early):
                raise _Crash(early)
            if build is not None:
                self._verify_build(await self._mem(conn, build[0], len(build[1]) + 1, halt, self._rsp_timeout * chunks), build[1])
            wall_before = self._clock.wall()
            data = await self._mem(conn, address, length, halt, self._rsp_timeout * chunks)
        except _Crash as crash:
            raise await self._crashed(name, crash.reply) from None
        except BuildMismatch:
            await self._drop()  # a mismatch never leaves a reusable attachment
            raise
        except (_Expired, RspError, OSError) as exc:
            await self._drop()
            raise GdbError(f"read of the continued process {name} failed: {exc}") from exc
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self._drop()  # a cancel mid-request leaves the connection out of step
            raise
        self.last_read = ReadStamp(wall_before, self._clock.wall(), False, 0.0)
        return data

    async def _after_expiry(self, name: str, halt_s: float) -> BaseException:
        """Close the socket (resumes the process), reconnect, and confirm via ``osdata`` that ``name`` still runs."""
        await self._drop()
        try:
            _, found = await self._list()
            present = self._unique(found, name) is not None
        except (Refused, GdbError) as exc:
            return Unknown(Reason.INTERNAL, f"halt budget exceeded after {halt_s:.2f} s; socket closed but the console could not be re-checked: {exc}")
        if not present:
            return Unknown(Reason.INTERNAL, f"{name} is gone after a halt of {halt_s:.2f} s")
        return HaltExpired(halt_s, True)

    async def _crashed(self, name: str, reply: bytes) -> BaseException:
        """Release the connection FIRST, then save the stop reply; hand back ``Unknown`` (the gate latches) whatever the save does."""
        await self._drop()
        sig = stop_signal(reply)
        try:
            path = self._save_stop_reply(name, reply)
            where = "in the run folder" if self._run.current() is not None else "in the state folder's gdb-stop-replies"
            saved = f"saved to {path.name} {where}"
        except OSError as exc:
            saved = f"could not be saved ({type(exc).__name__})"
        return Unknown(Reason.TARGET_CRASHED, f"{name} stopped (signal {sig}) while attached; stop reply {saved}")

    def _save_stop_reply(self, name: str, reply: bytes) -> Path:
        info = self._run.current()
        folder = Path(info.folder) if info is not None else state_dir() / "gdb-stop-replies"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"gdb-stop-reply-{normalise(name)}-{int(self._clock.wall())}.txt"
        path.write_text(f"process={name}\nreply={reply.decode(errors='replace')}\n", encoding="utf-8")
        return path

    # ---- kill, launch -----------------------------------------------------------------------------------
    async def _osdata_halted(self, conn: RspStream, halt: _Halt, budget: float) -> list[ProcessInfo]:
        """The process table read while attached, under the remaining halt budget."""
        remaining = budget - (anyio.current_time() - halt.started)
        if remaining <= 0:
            raise _Expired
        try:
            with anyio.fail_after(remaining):
                text = await conn.osdata("processes", min(self._rsp_timeout, remaining))
        except (TimeoutError, RspTimeout) as exc:
            raise _Expired from exc
        except RspUnexpectedStop as stop:
            raise _Crash(stop.reply) from stop
        return [ProcessInfo(pid, name) for pid, name in parse_processes(text)]

    async def kill(self, target: str) -> bool:
        """Terminate manifest process ``target`` (``k``); only one this server attached or launched. True when it is gone.

        Needs BOTH ``gdb_attach`` and ``gdb_kill`` (kill attaches). After ``vAttach`` the pid is re-checked in
        ``osdata`` (same name, still the only one, not denied) right before ``k``. An empty ``k`` reply is not
        success. False when the process is still listed after ``k`` (the client detached, reply checked).
        """
        manifest = self.resolve_target(target)
        if is_host(manifest):  # K4b: the homebrew host, killed in the run that started it and in no other
            key = normalise(manifest.process_name)
            if not self.host_fence.may_kill(key):
                raise Refused(Reason.BAD_ARGUMENT, f"{manifest.process_name} may be killed only in the run that started it")
            self._owned.add(key)  # for the inner kill only; the fence is what decided
            try:
                gone = await self._kill(manifest, host=True)
            finally:
                self._owned.discard(key)
            if gone:
                self.host_fence.release(key)
            return gone
        return await self._kill(manifest)

    def _host_may_kill(self, manifest: Manifest) -> bool:
        """True only for the homebrew host this run started (the fence's ``may_kill``); false for every other manifest."""
        return is_host(manifest) and self.host_fence.may_kill(normalise(manifest.process_name))

    async def _kill(self, manifest: Manifest, host: bool = False) -> bool:
        if self._is_application(manifest) and not host:
            raise Refused(Reason.FLAG_OFF, f"{manifest.process_name} is an application: closes are refused: close it from HOME (flag {LINK_LAUNCH_FLAG}); never k or vKill")
        self._require_flag("gdb_attach")
        self._require_flag("gdb_kill")
        name = manifest.process_name
        if normalise(name) not in self._owned:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} was not attached or launched by this server")
        session = self._live_catch()  # R1.4 (e): at method entry, before ``process_changing``, so a refused call has no side effect
        if session is not None:
            if normalise(session.name) != normalise(name):
                raise Refused(Reason.CATCH_LIVE, f"a catch run holds {session.name}: {name} cannot be attached to kill it until that ends")
            return await self._kill_caught(session, manifest)
        async with self._lock:
            self._event("process_changing", manifest.name)
            await self._drop()
            conn, found = await self._list()
            match = self._unique(found, name)
            if match is None:
                self._owned.discard(normalise(name))
                return True
            if is_denied(match.name):
                raise Refused(Reason.BAD_ARGUMENT, f"{match.name!r} is on the never-attach list")
            budget = self._calibration.param("halt_budget_s")
            halt = _Halt(anyio.current_time())

            async def body() -> None:
                halt.possibly = True  # BEFORE the first byte of vAttach
                conn.attached_pid = match.pid
                reply = await self._timed(conn, f"vAttach;{match.pid:x}", halt, budget)
                if reply[:1] == b"E":
                    halt.possibly = False
                if not is_stop_reply(reply):
                    raise GdbError(f"vAttach of {name} refused: {reply[:40]!r}")
                now = await self._osdata_halted(conn, halt, budget)
                named = [p for p in now if normalise(p.name) == normalise(name)]
                if len(named) != 1 or named[0].pid != match.pid or is_denied(named[0].name):
                    await self._detach(conn, halt, budget)
                    raise GdbError(f"pid {match.pid} is no longer {name} (pid reused); nothing was killed, target detached")
                answer = await self._timed(conn, f"vKill;{match.pid:x}", halt, budget)  # `k` gets no reply on Luma (debug.c:173-181)
                if answer == b"OK" or answer[:1] in (b"W", b"X"):
                    halt.possibly = False  # the process is terminated: there is nothing left to resume
                    return
                await self._detach(conn, halt, budget)
                raise GdbError(f"kill of {name}: vKill answered {answer[:40]!r} (not supported or refused); nothing was killed, target detached")

            await self._halting(name, halt, body)
            try:
                _, after = await self._list()
            except (GdbError, Refused) as exc:
                raise Unknown(Reason.INTERNAL, f"k of {name} was accepted but the process list could not be read: {exc}") from exc
            if self._unique(after, name) is None:
                self._owned.discard(normalise(name))
                return True
            if self._conn is conn:  # still the attached connection: release it, reply checked
                again = _Halt(anyio.current_time(), possibly=True)
                await self._halting(name, again, lambda: self._detach(conn, again, budget))
            return False

    async def _release_session(self, session: CatchSession) -> None:
        """Close the stream of an ended session (Luma frees its debug context) so the next ``_open`` starts clean."""
        with anyio.CancelScope(shield=True):
            await session.stream.aclose()
        self._conn, self._check = None, None
        self._closed_at = anyio.current_time()

    async def _kill_caught(self, session: CatchSession, manifest: Manifest, close_app: Callable[[], Awaitable[None]] | None = None) -> bool:
        """``kill`` of the caught process: through the session (``vKill`` on its own connection, never a second attach), then a
        fresh ``osdata`` read proves it gone. Stopped or running, an explicit kill is the caller's word (``kill=True``)."""
        name = manifest.process_name
        host_ok = self._host_may_kill(manifest)  # K4b: this run's own host is the one application a vKill may end
        if (self._is_application(manifest) and not host_ok and session.mode != "next_app") or (session.mode == "next_app" and close_app is not None):  # never vKill an application (LF-6a): detach, then APP_CLOSE
            if close_app is None:
                raise Refused(Reason.FLAG_OFF, f"{name} is an application: closes are refused: close it from HOME (flag {LINK_LAUNCH_FLAG}); never vKill")
            if session.state == "stopped" and session.mode != "next_app":
                raise Refused(Reason.CATCH_STOPPED, f"{name} is stopped under a vAttach session: vKill is never sent to an application; hold the power button")
            async with self._lock:
                self._event("process_changing", manifest.name)
                if session.state == "stopped":  # LF-7 ruling Q2: a stopped BASE+3 catch is detached first (never a fault), then closed (no APP_CLOSE while attached)
                    await session.detach_stopped("killed", close_app)
                else:
                    await session.end(why="killed")  # a running session: the checked D
                await self._release_session(session)
                await close_app()
                try:
                    _, after = await self._list()
                except (GdbError, Refused) as exc:
                    raise Unknown(Reason.INTERNAL, f"APP_CLOSE of {name} was accepted but the process list could not be read: {exc}") from exc
                if self._unique(after, name) is None:
                    self._owned.discard(normalise(name))
                    return True
                return False
        async with self._lock:
            self._event("process_changing", manifest.name)
            await session.end(kill_if_stopped=True, kill=True, why="killed")
            await self._release_session(session)
            try:
                _, after = await self._list()
            except (GdbError, Refused) as exc:
                raise Unknown(Reason.INTERNAL, f"vKill of {name} was accepted but the process list could not be read: {exc}") from exc
            if self._unique(after, name) is None:
                self._owned.discard(normalise(name))
                return True
            return False

    async def launch(self, app: str = TEST_APP_NAME, catch: bool = False) -> ProcessInfo:
        """Start manifest app ``app`` (``vRun`` of its title id from the SD card), let it run and wait until it is listed.

        The test app by default; any other app with an accepted manifest (request X7: a title the link installed; the caller
        proves that, ``gdb/`` does not know the link). The never-attach list is checked first, as for every target. Needs
        ``gdb_launch_vrun`` (a launch is not an attach, so not ``gdb_attach``) and a title that is not an application. OK only when the app appears within
        ``LAUNCH_APPEAR_FACTOR`` rsp timeouts; a ``vRun`` that succeeded but never listed the app is ``Unknown``.

        ``catch=True`` (KIT-PLAN 2.K1): the debugger stays attached and the app runs under a ``CatchSession``. A live session is
        checked at method entry, before ``process_changing`` (R1.4 (d), (b)): a stopped one REFUSES the launch, a running one
        is ended with a checked ``D`` first. A catch asked before the server's task group exists is REFUSED ``catch_unready``.
        """
        is_test = normalise(app) in (normalise(TEST_APP_NAME), "")
        manifest = self._manifests.for_process(TEST_APP_NAME) if is_test else self.resolve_target(app)
        host = manifest is not None and is_host(manifest)
        if not host:  # the host's door is the fence's permit, not the retired flag
            self._require_flag(VRUN_FLAG)  # the vRun route only behind its own retired flag: ``link_launch_app`` never opens it (LF-6a)
        if manifest is None or (is_test and manifest.title_id.upper() != TEST_APP_TITLE_ID):
            raise Refused(Reason.BAD_ARGUMENT, "the test app has no manifest with the expected title id")
        if is_denied(manifest.process_name):
            raise Refused(Reason.BAD_ARGUMENT, f"{manifest.process_name!r} is on the never-attach list")
        if host:
            self.host_fence.take_start(normalise(manifest.process_name))  # REFUSED without a target set in this run; spends the permit
        elif self._is_application(manifest):
            raise Refused(Reason.LINK_UNSUPPORTED, f"{manifest.process_name} is an application: vRun of one was measured broken (the app is created but frozen); launch it through the link (flag {LINK_LAUNCH_FLAG})")
        name, title_id = manifest.process_name, manifest.title_id.upper()
        if catch and (self._spawn is None or self._catch_deps is None):
            raise Refused(Reason.CATCH_UNREADY, "crash catch is not ready: the server is still starting or is shutting down")
        self.catch_note = ""
        held = self._live_catch()
        if held is not None and held.state == "stopped":
            raise Refused(Reason.CATCH_STOPPED, f"a catch run holds {held.name} stopped on a fault: collect it and end it (n3ds_catch_end) before a launch")
        async with self._lock:
            held = self._live_catch()
            if held is not None:  # running: end it cleanly first (R1.4 (d)); an unconfirmed D is UNKNOWN and latched by the session
                await held.end(why="another launch")
                await self._release_session(held)
            self._event("process_changing", manifest.name)
            if catch:
                await self._end_attached_checked()
            await self._drop()
            conn, found = await self._list()
            if self._unique(found, name) is not None:
                raise Refused(Reason.BAD_ARGUMENT, f"{name} is already running")
            timeout = self._rsp_timeout
            args = ";".join(a.encode().hex() for a in (title_id, SD_MEDIA))
            halt = _Halt(anyio.current_time())

            async def body() -> bytes:
                halt.possibly = True  # BEFORE the first byte of vRun: the new process starts halted at its entry
                reply = await self._timed(conn, f"vRun;{args}", halt, timeout)
                if reply[:1] == b"E":
                    halt.possibly = False
                if not is_stop_reply(reply):
                    raise GdbError(f"vRun refused: {reply[:40]!r}")
                conn.attached_pid = stop_pid(reply)
                if host:
                    self.host_fence.own(normalise(name))  # killable in this run only
                else:
                    self._owned.add(normalise(name))
                    self._close_ordered.discard(normalise(name))  # a new launch: an old close order says nothing about this process
                if not catch:
                    await self._detach(conn, halt, timeout)
                return reply  # a caught launch returns the open stream and the entry stop instead of detaching (S2)

            entry = await self._halting(name, halt, body)
            if catch:
                return await self._handover(conn, entry, name, frozenset(p.pid for p in found), timeout)
            return await self._await_listed(timeout, name)

    # ---- LF-4: the launch through the link (APP_LAUNCH / APP_CLOSE; Luma's next-application port BASE+3) ------------------
    @property
    def link_launch_enabled(self) -> bool:
        """The calibration flag ``link_launch_app`` is cleared on (off by default; set only from a passed R2-R5 ledger)."""
        try:
            return self._calibration.flag(LINK_LAUNCH_FLAG)
        except KeyError:
            return False

    def _require_link_launch(self) -> None:
        if not self.link_launch_enabled:
            raise Refused(Reason.FLAG_OFF, f"flag {LINK_LAUNCH_FLAG} is off")

    @property
    def next_app_port(self) -> int:
        """Luma's next-application port: the GDB base port + 3 (``gdb.h``)."""
        return self._port + NEXT_APP_PORT_OFFSET

    async def launch_app(
        self, app: str, *, catch: bool, frame: Callable[[], Awaitable[AppStart]], close_app: Callable[[], Awaitable[None]] | None = None,
    ) -> ProcessInfo:
        """Start manifest app ``app`` through the link's APP_LAUNCH (``frame``, supplied by ``gdb/arming.py``: ``gdb/`` stays link-free).

        The checks of ``launch`` run first (denylist, catch ready, a stopped catch refuses, a running one ends, the already-running osdata
        check). ``frame`` runs under the client lock. OK for a catch: connect to BASE+3 **only after** the frame answered OK with
        ``caught`` = 1 (never on "listed"), no ``!``, then ``?``: the stop pid must equal the module's pid, else the socket closes and the
        result is UNKNOWN. A FAILED frame with the app listed afterwards is UNKNOWN (m4). Needs ``link_launch_app``."""
        self._require_link_launch()
        is_test = normalise(app) in (normalise(TEST_APP_NAME), "")
        manifest = self._manifests.for_process(TEST_APP_NAME) if is_test else self.resolve_target(app)
        if manifest is None or (is_test and manifest.title_id.upper() != TEST_APP_TITLE_ID):
            raise Refused(Reason.BAD_ARGUMENT, "the test app has no manifest with the expected title id")
        if is_denied(manifest.process_name):
            raise Refused(Reason.BAD_ARGUMENT, f"{manifest.process_name!r} is on the never-attach list")
        name = manifest.process_name
        if catch and (self._spawn is None or self._catch_deps is None):
            raise Refused(Reason.CATCH_UNREADY, "crash catch is not ready: the server is still starting or is shutting down")
        self.catch_note = ""
        held = self._live_catch()
        if held is not None and held.state == "stopped":
            raise Refused(Reason.CATCH_STOPPED, f"a catch run holds {held.name} stopped on a fault: collect it and end it (n3ds_catch_end) before a launch")
        async with self._lock:
            held = self._live_catch()
            if held is not None:
                await held.end(why="another launch")
                await self._release_session(held)
            self._event("process_changing", manifest.name)
            if catch:
                await self._end_attached_checked()
            await self._drop()
            conn, found = await self._list()
            if self._unique(found, name) is not None:
                raise Refused(Reason.BAD_ARGUMENT, f"{name} is already running")
            before = frozenset(p.pid for p in found)
            timeout = self._rsp_timeout
            try:
                started = await frame()
            except Failed:
                await self._unknown_if_listed(name)  # m4: FAILED, but the app is on the list: the outcome is not known
                raise
            self._owned.add(normalise(name))
            self._close_ordered.discard(normalise(name))  # a new launch (not an attach): the old close order is over
            if catch and not started.caught:  # the link client turns a caught mismatch into UNKNOWN; never "running, catch off" (LF-6a)
                raise Unknown(Reason.INTERNAL, f"APP_LAUNCH asked for a catch and did not report {name} caught: the app may sit stopped at its entry")
            if not catch:
                return await self._await_listed(timeout, name)
            stream, entry = await self._connect_next_app(started.pid, timeout, name)
            return await self._handover(stream, entry, name, before, timeout, mode="next_app", close_app=close_app)

    async def launch_app_unwatched(
        self, app: str, *, title: int, frame: Callable[[], Awaitable[AppStart]], running: Callable[[], Awaitable[int | None]],
    ) -> int:
        """``launch_app`` without the debugger, for an uncaught open under full control: no process list and no packet to the
        GDB stub. ``running`` reads the running title over the link. The proof is the settled APP_LAUNCH reply, then a reading
        that names ``title``; without both the result is UNKNOWN. Returns the module's pid (0: unknown)."""
        self._require_link_launch()
        manifest = self.resolve_target(app)
        name = manifest.process_name
        async with self._lock:
            self._event("process_changing", manifest.name)
            await self._drop()
            if await running() == title:
                raise Refused(Reason.BAD_ARGUMENT, f"{name} is already running")
            try:
                started = await frame()
            except Failed:
                found = await running()
                if found in (title, None):  # an unread title proves nothing: the latch
                    saw = f"{name} is running" if found == title else "the running title could not be read"
                    raise Unknown(Reason.INTERNAL, f"APP_LAUNCH reported a failure and {saw}: the outcome is not known") from None
                raise
            self._owned.add(normalise(name))
            self._close_ordered.discard(normalise(name))
            deadline = anyio.current_time() + LAUNCH_APPEAR_FACTOR * self._rsp_timeout
            while await running() != title:
                if anyio.current_time() >= deadline:
                    raise Unknown(Reason.INTERNAL, f"APP_LAUNCH was answered OK and {name} was not read as the running title")
                await anyio.sleep(LAUNCH_POLL_S)
            return started.pid

    async def _unknown_if_listed(self, name: str) -> None:
        try:
            _, after = await self._list()
        except (GdbError, Refused):
            return  # the list cannot be read: the frame's own FAILED stands
        if self._unique(after, name) is not None:
            raise Unknown(Reason.INTERNAL, f"APP_LAUNCH reported a failure but {name} is listed as running: the outcome is not known")

    async def _connect_next_app(self, pid: int, timeout: float, name: str) -> tuple[RspStream, bytes]:
        """BASE+3: connect, ``qSupported`` (no ``!``: Luma answers it empty outside BASE..BASE+2), then ``?``. The stop's pid must be
        ``pid`` (the module's), else the socket is closed (Luma then lets the process run) and the result is UNKNOWN. ``pid`` 0 (unknown: a
        lost reply settled by OP_QUERY) is replaced by the stop's pid only when osdata lists ``name`` under that very pid (LF-6a)."""
        host = self._host() if callable(self._host) else self._host
        try:
            with anyio.fail_after(timeout):
                raw = await self._connector(host, self.next_app_port)
        except (OSError, TimeoutError) as exc:
            raise Unknown(Reason.INTERNAL, f"APP_LAUNCH caught the app but the next-app port did not accept a connection: {type(exc).__name__}") from exc
        self.connections += 1
        conn = RspStream(raw)
        try:
            await conn.transact("qSupported:multiprocess+;swbreak+;vContSupported+", timeout)
            entry = await conn.transact("?", timeout)
        except BaseException as exc:
            await conn.aclose()
            if isinstance(exc, RspError | OSError | TimeoutError):
                raise Unknown(Reason.INTERNAL, f"APP_LAUNCH caught the app but the next-app port gave no stop: {type(exc).__name__}") from exc
            raise
        if pid == 0 and is_stop_reply(entry) and stop_pid(entry) is not None:
            try:
                _, listed = await self._list()
            except (GdbError, Refused) as exc:
                await conn.aclose()
                raise Unknown(Reason.INTERNAL, f"APP_LAUNCH caught {name} with its pid unknown and osdata could not be read to match the stop pid: {exc}") from exc
            stopped = stop_pid(entry)
            if sum(1 for p in listed if normalise(p.name) == normalise(name) and p.pid == stopped) != 1:
                await conn.aclose()
                raise Unknown(Reason.INTERNAL, f"the next-app port stopped pid {stopped}, which osdata does not list as {name}: connection closed")
            pid = stopped
        if not is_stop_reply(entry) or stop_pid(entry) != pid:
            await conn.aclose()
            raise Unknown(Reason.INTERNAL, f"the next-app port stopped pid {stop_pid(entry) if is_stop_reply(entry) else '?'}, not the module's pid {pid}: connection closed")
        conn.attached_pid = pid
        return conn, entry

    async def kill_app(self, target: str, close_app: Callable[[], Awaitable[None]]) -> bool:
        """Close manifest process ``target`` through APP_CLOSE (``close_app``; never ``k``/``vKill`` of an application). A live catch of
        it ends through its session: detach, then APP_CLOSE (the checked ``D;pid``, stopped or running); then the process list
        proves it gone. True when gone; False when still listed. Needs ``link_launch_app``; only a process this server launched."""
        self._require_link_launch()
        manifest = self.resolve_target(target)
        name = manifest.process_name
        if normalise(name) not in self._owned:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} was not attached or launched by this server")
        session = self._live_catch()
        if session is not None:
            if normalise(session.name) != normalise(name):
                raise Refused(Reason.CATCH_LIVE, f"a catch run holds {session.name}: {name} cannot be closed until that ends")
            return await self._kill_caught(session, manifest, close_app)
        async with self._lock:
            self._event("process_changing", manifest.name)
            await self._drop()
            await close_app()
            try:
                _, after = await self._list()
            except (GdbError, Refused) as exc:
                raise Unknown(Reason.INTERNAL, f"APP_CLOSE of {name} was accepted but the process list could not be read: {exc}") from exc
            if self._unique(after, name) is None:
                self._owned.discard(normalise(name))
                return True
            return False

    def _confirm_checks(self, target: str, refusal: str) -> Manifest:
        """What ``confirm_closed`` and ``close_by_hand`` check before they look at the process list; returns the manifest. Sends nothing."""
        self._require_link_launch()
        manifest = self.resolve_target(target)
        name = manifest.process_name
        if normalise(name) not in self._owned:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} was not attached or launched by this server")
        session = self._live_catch()
        if session is not None:
            if normalise(session.name) != normalise(name):
                raise Refused(Reason.CATCH_LIVE, f"a catch run holds {session.name}: {name} cannot be closed until that ends")
            raise Refused(Reason.CLOSE_FROM_HOME, "end the catch (n3ds_catch_end), then " + refusal)
        return manifest

    async def close_by_hand(self, target: str, refusal: str, close: Callable[[], Awaitable[None]]) -> str:
        """CLOSE-SWITCH part B: a direct ``n3ds_kill`` with the close switched on. The same checks as ``confirm_closed``, then under one lock: one
        process list; ``target`` gone: ``"already"`` (nothing is sent), or ``"closed"`` when an earlier close order of ours for it is on record
        (``close_was_ordered``: it may have ended after that call gave up, and then HOME's card is stale). Listed: drop the debugger connection, ``close()`` (the order), list again:
        gone is ``"closed"``, still listed is ``"listed"``. The proof is that second list, never the module's answer. A first list that cannot
        be read propagates (nothing was sent); a second one that cannot be read is ``Unknown`` (the order was sent)."""
        manifest = self._confirm_checks(target, refusal)
        name = manifest.process_name
        async with self._lock:
            _, before = await self._list()
            if self._unique(before, name) is None:
                self._owned.discard(normalise(name))
                return "closed" if normalise(name) in self._close_ordered else "already"
            self._event("process_changing", manifest.name)
            await self._drop()
            try:
                await close()
            except Refused:
                raise  # the module refused: nothing was closed, so no order is on record
            except BaseException:  # Failed, Unknown, a cancel or a deadline: the order went out and its end is not known
                self._close_ordered.add(normalise(name))
                raise
            self._close_ordered.add(normalise(name))
            try:
                _, after = await self._list()
            except (GdbError, Refused) as exc:
                raise Unknown(Reason.INTERNAL, f"APP_CLOSE of {name} was accepted but the process list could not be read: {exc}") from exc
            if self._unique(after, name) is None:
                self._owned.discard(normalise(name))
                return "closed"
            return "listed"

    def close_was_ordered(self, target: str) -> bool:
        """True when this server sent (or may have sent) a close order for ``target`` since its last launch: if the app is gone now, it
        was not closed from HOME, and HOME's card is stale. Sends nothing."""
        return normalise(self.resolve_target(target).process_name) in self._close_ordered

    async def confirm_closed(self, target: str, refusal: str) -> bool:
        """LF-CLOSE (LAUNCH-FIX-PLAN 5): ``n3ds_kill`` of an application whose closes are refused. Sends nothing. True when one fresh
        process list no longer shows ``target`` (the human closed it from HOME: it leaves ``_owned``); else ``Refused(close_from_home)``
        with ``refusal``. A list that cannot be read propagates unchanged (nothing was sent, so nothing latches)."""
        manifest = self._confirm_checks(target, refusal)
        name = manifest.process_name
        async with self._lock:
            _, after = await self._list()
        if self._unique(after, name) is None:
            self._owned.discard(normalise(name))
            return True
        raise Refused(Reason.CLOSE_FROM_HOME, refusal)

    def attach_precheck(self, name: str) -> Manifest:
        """Everything about an attach decidable without a packet (``n3ds_catch_attach`` runs it before the start action): the flag,
        the manifest and the denylist, the server's task group, and a live catch. Returns the manifest."""
        self._require_flag("gdb_attach")
        manifest = self.resolve_target(name)
        if self._spawn is None or self._catch_deps is None:
            raise Refused(Reason.CATCH_UNREADY, "crash catch is not ready: the server is still starting or is shutting down")
        held = self._live_catch()
        if held is not None:
            reason = Reason.CATCH_STOPPED if held.state == "stopped" else Reason.CATCH_LIVE
            raise Refused(reason, f"a catch run holds {held.name}: end it before attaching another process")
        return manifest

    async def end_catch(self, *, kill: bool = False, close_app: Callable[[], Awaitable[None]] | None = None) -> str:
        """``n3ds_catch_end``: end the live session (a checked ``D``; ``kill`` is ``vKill`` of a stopped app) and close its stream.
        ``Refused(not_caught)`` with none live. Returns "detached", "killed", "exited" or "still listed" (``vKill`` answered but ``osdata``
        still lists the process)."""
        session = self._live_catch()
        if session is None:
            raise Refused(Reason.NOT_CAUGHT, "no catch run is live")
        host_ok = False
        if kill and session.host:  # K4b: the host is killed in the run that started it and in no other
            known = self._manifests.for_process(session.name)
            host_ok = known is not None and self._host_may_kill(known)
            if not host_ok:
                raise Refused(Reason.BAD_ARGUMENT, f"{session.name} may be killed only in the run that started it")
        if kill and session.application and not host_ok and session.mode != "next_app":
            raise Refused(Reason.FLAG_OFF, f"{session.name} is an application under a vAttach session: vKill is never sent to one; end the catch without kill_if_stopped, or hold power if it is stopped")
        name = session.name
        async with self._lock:
            if kill and session.state == "stopped":
                self._event("process_changing", name)
            how = await session.end(kill_if_stopped=kill, kill=False, why="asked", close_app=close_app)  # S1: a running app is detached, never killed here
            await self._release_session(session)
            if how not in ("killed", "unverified"):
                return how
            try:
                _, after = await self._list()
            except (GdbError, Refused) as exc:
                raise Unknown(Reason.INTERNAL, f"vKill of {name} was accepted but the process list could not be read: {exc}") from exc
            if self._unique(after, name) is None:
                self._owned.discard(normalise(name))
                return "killed"
            return "still listed"

    async def attach(self, name: str, before: frozenset[int] | None) -> ProcessInfo:
        """R1.9: catch a process that appeared after the AI's own start action. ``before`` is the pid set recorded before that
        action; a pid in it is REFUSED ``catch_attach_old``, and no ``before`` (no start action in this run) is too. ``vAttach``
        runs inside ``_halting`` and the same handover as a caught launch follows."""
        manifest = self.attach_precheck(name)
        pname = manifest.process_name
        if before is None:
            raise Refused(Reason.CATCH_ATTACH_OLD, "no start action was recorded in this run: only a process that appeared after it may be attached")
        self.catch_note = ""
        async with self._lock:
            await self._end_attached_checked()
            await self._drop()
            conn, found = await self._list()
            match = self._unique(found, pname)
            if match is None:
                raise Refused(Reason.BAD_ARGUMENT, f"{pname} is not running")
            if is_denied(match.name):
                raise Refused(Reason.BAD_ARGUMENT, f"{match.name!r} is on the never-attach list")
            if match.pid in before:
                raise Refused(Reason.CATCH_ATTACH_OLD, f"{pname} (pid {match.pid}) ran before the start action of this run: it is not attached")
            timeout = self._rsp_timeout
            halt = _Halt(anyio.current_time())

            async def body() -> bytes:
                halt.possibly = True  # BEFORE the first byte of vAttach: Luma halts the process before it replies
                conn.attached_pid = match.pid
                reply = await self._timed(conn, f"vAttach;{match.pid:x}", halt, timeout)
                if reply[:1] == b"E":
                    halt.possibly = False
                if not is_stop_reply(reply):
                    raise GdbError(f"vAttach of {pname} refused: {reply[:40]!r}")
                self._owned.add(normalise(pname))
                return reply

            entry = await self._halting(pname, halt, body)
            return await self._handover(conn, entry, pname, before, timeout)

    async def _end_attached_checked(self) -> None:
        """R1.4 (g): a session never starts beside ``_attached``; that attachment is ended with a checked ``D`` first (an
        unconfirmed one is UNKNOWN and no session starts)."""
        await self._renew_if_due()  # an attachment of before the lock was away gets no ``D``
        conn = self._raw_conn("ending the attachment")
        if self._attached is None or conn is None:
            return
        halt = _Halt(anyio.current_time(), possibly=True)
        await self._halting(self._attached.name, halt, lambda: self._detach(conn, halt, self._rsp_timeout))
        self._set_attached(None)

    async def _handover(
        self, conn: RspStream, entry: bytes, name: str, before: frozenset[int], timeout: float,
        *, mode: str = "vrun", close_app: Callable[[], Awaitable[None]] | None = None,
    ) -> ProcessInfo:
        """S2: one step after ``_halting`` returns. B1's record first (a failed write: a checked ``D`` and an uncaught launch), then
        the session takes the stream and the entry stop; while the app is still stopped at its entry it is confirmed listed (the
        session's stopped ``osdata``), its thread selected, and ``c`` sent through the session. A failure after the session exists
        is the session's own loss (R1.4 (c))."""
        deps = self._catch_deps
        assert deps is not None and self._spawn is not None  # noqa: S101 - launch checked both before any packet
        pid = conn.attached_pid or 0
        try:
            catchrecord.write(deps.console_id, pid, "stopped", directory=deps.record_dir, armed_bits=deps.armed_bits() if deps.armed_bits else 0)
        except catchrecord.CatchRecordError:
            halt = _Halt(anyio.current_time(), possibly=True)
            await self._halting(name, halt, lambda: self._detach(conn, halt, timeout))
            self.catch_note = "catch off: the catch record could not be written"
            return await self._await_listed(timeout, name)
        raw = conn.raw_socket()
        if raw is not None:
            set_keepalive(raw)
        latch, console_id = deps.latch, deps.console_id

        async def session_latch(reason: Reason, text: str) -> None:
            await latch(console_id, reason, text)

        async def proof() -> str:
            from threeds_mcp.gdb.proof import resume_proof  # noqa: PLC0415 - proof.py imports this module

            return await resume_proof(_UnlockedReader(self), name)

        session = CatchSession(
            conn, pid=pid, name=name, console_id=console_id, latch=session_latch, proof=proof, lock=self._lock,
            run_dir=deps.run_dir() if deps.run_dir else None, record_dir=deps.record_dir, timeout=timeout,
            halt_budget=self._calibration.param("halt_budget_s"), touch=deps.touch, before=before,
            boot_count=deps.boot_count() if deps.boot_count else None,
            symbolize=deps.symbolize(name) if deps.symbolize else None,
            on_lost=(lambda: deps.mark_owed(name)) if deps.mark_owed else None,
            mode=mode, close_app=close_app,
        )  # fmt: skip
        known = self._manifests.for_process(name)
        session.host = known is not None and is_host(known)  # K4b: ``kill_allowed`` lets a host session through; ``end_catch`` asks the fence
        session.application = known is not None and self._is_application(known)  # kill_allowed: a vAttach session of an application is never vKilled
        self._conn = None  # the session owns the stream; ``_check`` stays so ``check`` answers from it while the session lives
        self._catch = session
        session.bind_spawn(self._spawn)
        session.start(self._spawn)
        if deps.hooks is not None:
            for remove in deps.hooks(session):
                session.add_unhook(remove)
        try:
            await session.on_stop(entry, entry=True)
            if mode == "next_app":  # LF-4: the module proved the title and the pid (APP_LAUNCH caught = 1) and ``?`` named the same pid
                proc = ProcessInfo(pid, name)  # osdata on BASE+3 is not relied on (row R2 records whether Luma serves it there)
            else:
                found = [ProcessInfo(p, n) for p, n in parse_processes(await session.osdata())]
                self._note_processes(found)
                proc = self._unique(found, name)
            if proc is None or proc.pid != pid:
                if session.application and mode != "next_app":  # LF-6a, C1-E 6: never vKill an application; the handler below loses the session (UNKNOWN)
                    raise GdbError(f"{name} is not in the process list of its vRun session; an application is never vKilled, so the session is lost and the app may be stopped")
                await session.end(kill_if_stopped=True, why="not listed")
                await self._release_session(session)
                raise GdbError(f"vRun succeeded but {name} is not in the process list: the catch was ended")
            thread = session.last_stop.thread if session.last_stop else ""
            if re.fullmatch(r"p[0-9a-fA-F]+\.[0-9a-fA-F]+", thread):
                selected = await session.request(f"Hg{thread}", "ok")
                if selected != b"OK":
                    raise GdbError(f"the thread select was refused: {selected[:24]!r}")
            await session.continue_()
            return proc
        except BaseException as exc:  # S9: every exception once the session exists (a cancel too) is its loss: the app is stopped under it
            if session.ended is None:  # an ``end`` (not listed) or a loss the session already made is not made twice
                with anyio.CancelScope(shield=True):
                    await session.lose(f"launch handover error: {type(exc).__name__}")
            if isinstance(exc, GdbError | Refused | Failed):  # N-K1-2: the app is stopped under a lost session: UNKNOWN, never a plain error
                raise Unknown(Reason.CATCH_LOST_STOPPED, f"the catch handover failed ({type(exc).__name__}); the app may be stopped") from exc
            raise

    async def _await_listed(self, timeout: float, name: str = TEST_APP_NAME) -> ProcessInfo:
        """Poll ``osdata`` until the launched app is listed (exactly once), else ``Unknown`` + latch."""
        deadline = anyio.current_time() + LAUNCH_APPEAR_FACTOR * timeout
        while True:
            try:
                _, after = await self._list()
                proc = self._unique(after, name)
            except (GdbError, Refused) as exc:
                raise Unknown(Reason.INTERNAL, f"vRun succeeded but the process list could not be read: {exc}") from exc
            if proc is not None:
                return proc
            if anyio.current_time() >= deadline:
                raise Unknown(Reason.INTERNAL, f"vRun succeeded but {name} never appeared in the process list")
            await anyio.sleep(LAUNCH_POLL_S)

    # ---- clock refresh --------------------------------------------------------------------------------
    async def clock_refresh_values(self) -> tuple[int, int, ReadStamp]:
        """Read the test app's ``g_frame`` and ``g_ms`` (one 8-byte read when adjacent); returns (g_frame, g_ms, stamp)."""
        self._require_flag("gdb_attach")
        manifest = self.resolve_target(TEST_APP_NAME)
        boot = await self._boot(manifest)
        manifest = self.resolve_target(TEST_APP_NAME)  # again: reading boot.txt refreshed the readable regions (wiring)
        frame_symbol = manifest.frame_symbol or "g_frame"
        build = self._build_check(manifest, boot)
        budget = self._halt_budget(8, build_read=build is not None)
        frame_at = self._address(manifest, boot, frame_symbol, 4)
        ms_at = self._address(manifest, boot, "g_ms", 4)
        if ms_at == frame_at + 4:
            raw = await self._read_checked(manifest, frame_at, 8, build, budget)
            stamp = self._stamp()
            return int.from_bytes(raw[:4], "little"), int.from_bytes(raw[4:], "little"), stamp
        frame_raw = await self._read_checked(manifest, frame_at, 4, build, budget)
        ms_raw = await self._read_checked(manifest, ms_at, 4, build, budget)
        return int.from_bytes(frame_raw, "little"), int.from_bytes(ms_raw, "little"), self._stamp()

    def _stamp(self) -> ReadStamp:
        if self.last_read is None:
            raise GdbError("no read stamp")
        return self.last_read
