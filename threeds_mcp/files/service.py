"""``SdFiles``: the real ``files`` facade over the single vFile client (PLAN 3.6, rule 7).

Every method canonicalises the path, applies the policy, then runs ONE blocking transfer in a
worker thread under a lock (the gate's mutex already makes it the only console call). A transfer
is a critical section with no yield: it moves at most ``cap_bytes`` (30 s x calibrated throughput)
and must finish within 30 s. The cap is checked before the first byte and reported to the caller.

One meter per transfer (F13): a ``put`` is stat, back-up read, write, read-back and (on a mismatch) restore, and
all of it counts against ONE budget, 30 s and the byte cap. The bytes are reserved up front so that the restore
fits: ``back-up + 2 x new + 2 x old <= cap``. Time is counted on every request (stat, open, close stalls and the
reconnect pauses too). If a restore cannot finish inside the budget the outcome is Unknown (the gate latches).
Worst case past the 30 s: one close grace (1 s) + one reconnect pause (0.2 s) = 31.2 s, inside the 32 s lease.

Failure classes (the gate maps them): ``Refused`` = nothing was changed or sent for a reason of
policy; ``FilesFailed`` = a known state (nothing changed, or restored); ``Unknown`` = a write began
and its outcome is not known (the gate latches).
"""

from __future__ import annotations

import hashlib
import logging
import re
import socket
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import anyio.to_thread

from threeds_mcp.config import ConfigError, read_console_config
from threeds_mcp.files.asklog import AskEntry
from threeds_mcp.files.local import BULK_HINT
from threeds_mcp.files.meter import Meter, TimedOut, TooLarge
from threeds_mcp.files.paths import PathError, basename, canonical
from threeds_mcp.files.policy import LOG_REFUSAL, OSDATA_NAME_CHARS, PROBE_ROOT, ListSettings, Policy, in_probe_tree, shot_paths, valid_stem
from threeds_mcp.files.records import OwnRecords, RecordReader
from threeds_mcp.files.vfile import (
    ERRNO_ENOENT,
    O_CREAT,
    O_EXCL,
    O_RDONLY,
    O_WRONLY,
    READ_CHUNK,
    RECONNECT_PAUSE_S,
    SELECTED_TEXT,
    OpenRefused,
    RspError,
    StatResult,
    StatusNotClean,
    VFileClient,
    VFileError,
    readback_matches,
    tail_status,
)
from threeds_mcp.server.deadlines import TRANSFER_DEADLINE_S
from threeds_mcp.server.facade import (
    CalibrationFacade,
    FileInfo,
    GdbFacade,
    ManifestsFacade,
    ProcessInfo,
    RunFacade,
)
from threeds_mcp.server.results import Reason, Refused, Unknown

LOG = logging.getLogger(__name__)
T = TypeVar("T")

_TRANSPORT = (RspError, OSError)  # OSError includes TimeoutError and ConnectionError
MAX_STAT_BATCH = 16  # paths per pipelined exists_many (the macro uses 5)
_STOPPED = (TooLarge, TimedOut)


class FilesFailed(Exception):
    """A known-state failure: nothing changed, or the previous content was restored."""

    def __init__(self, text: str, reason: Reason = Reason.INTERNAL) -> None:
        super().__init__(text)
        self.text = text
        self.reason = reason


class ProbeNameTaken(Exception):
    """``put_new`` found its name already on the card (at the stat, before any packet that writes)."""


_HEX8 = "[0-9a-f]{8}"
_PROBE_NAMES = {
    "req": re.compile(rf"req-({_HEX8})-({_HEX8})\.bin"),
    "go": re.compile(rf"go-({_HEX8})-({_HEX8})-({_HEX8})-({_HEX8})"),
    "rsp": re.compile(rf"rsp-({_HEX8})-({_HEX8})\.bin"),
    "scr": re.compile(rf"scr-({_HEX8})-({_HEX8})\.bin"),  # ABI 1.2 (K9b): the input script a ``script`` request names
    "mic": re.compile(rf"mic-({_HEX8})-({_HEX8})\.bin"),  # ABI 1.6: the microphone's file a ``feed`` request names
    "cam": re.compile(rf"cam-({_HEX8})-({_HEX8})\.bin"),  # ABI 1.7: the camera's picture a ``feed`` request names
    "snd": re.compile(rf"snd-({_HEX8})-({_HEX8})-({_HEX8})\.bin"),  # ABI 1.4 (mcp-336): a sound chunk the app writes
    "rec": re.compile(rf"rec-({_HEX8})-({_HEX8})\.bin"),  # ABI 1.2 (K9b): the recording the app writes for a ``record`` request
}
_PROBE_PROC8 = re.compile(r"[0-9A-Za-z_-]{1,8}")
PROBE_BOOT_NAME = "boot.txt"
PUT_NEW_MAX_BYTES = 256  # a request is 64 bytes and a marker 4: anything bigger is a caller bug
PUT_NEW_SCRIPT_MAX_BYTES = 32 + 16 * 36000  # a ``scr-`` file: the 32-byte (v2) header and at most 36,000 frames of 16 bytes
PUT_NEW_MIC_MAX_BYTES = 32 + 2 * 4 * 16364  # a ``mic-`` file: the 32-byte header and at most 4 s of 16-bit samples
PUT_NEW_CAM_MAX_BYTES = 32 + 2 * 400 * 240  # a ``cam-`` file: the 32-byte header and one 400x240 RGB565 frame
PUT_NEW_LIMITS = {"scr": PUT_NEW_SCRIPT_MAX_BYTES, "mic": PUT_NEW_MIC_MAX_BYTES, "cam": PUT_NEW_CAM_MAX_BYTES}  # any other kind: PUT_NEW_MAX_BYTES
PROBE_DELETE_CAP_S = 5.0  # the most one tidy delete may take on either route (SDL-A2)


def probe_delete_cap(cap_s: float, vfile_timeout_s: float) -> float:
    """The hard time cap of ONE ``delete_probe_own`` on the stock road: the caller's ask, at most 5 s, at most
    ``2 x vfile_timeout_s + 0.5`` (the stat and the unlink packet each wait one timeout at the longest; the half second is
    the reconnect pause and its handshake). Zero or negative asks give 0: no time, no packet."""
    return max(0.0, min(cap_s, PROBE_DELETE_CAP_S, 2 * vfile_timeout_s + 0.5))


def probe_seq_of(canon: str) -> int | None:
    """The seq field of a ``scr-``, ``mic-``, ``cam-`` or ``rec-<session>-<seq>.bin`` name, else None."""
    name = canon.rpartition("/")[2]
    found = _PROBE_NAMES["scr"].fullmatch(name) or _PROBE_NAMES["mic"].fullmatch(name) or _PROBE_NAMES["cam"].fullmatch(name) or _PROBE_NAMES["rec"].fullmatch(name)
    return None if found is None else int(found.group(2), 16)


def probe_delete_kind(canon: str) -> str:
    """``scr``, ``mic``, ``cam`` or ``rec``: the kind of file ``delete_probe_own`` may remove, from the name; ``Refused`` for any other.

    A ``scr-``, ``mic-`` or ``cam-`` entry must carry the route of its put (``stock`` or ``link``), a ``rec-`` entry the route ``app`` (an ``asked`` line)."""
    name = canon.rpartition("/")[2]
    for kind in ("scr", "mic", "cam", "rec"):
        if _PROBE_NAMES[kind].fullmatch(name):
            return kind
    raise Refused(Reason.PATH_POLICY, f"{name!r} is not a probe file name this call may delete (scr, mic, cam, rec)")


def ask_proof_entry(
    records: Any, canon: str, kind: str, proc8: str, session: int, seq: int | None, ask: AskEntry | None
) -> dict[str, str] | None:  # fmt: skip
    """The fence entry an open ask-log ``rec-`` entry stands for (SDL-N9), or None. Only a ``rec-`` of exactly the entry's proc8,
    session and seq; the log is read again here, so a closed or damaged log gives None."""
    if ask is None or kind != "rec" or (ask.canon, ask.proc8, ask.session, ask.seq) != (canon, proc8, session, seq):
        return None
    still_open, _why = records.ask_open(canon)
    return None if still_open != ask else {"path": canon, "route": "app"}


def probe_delete_route_ok(kind: str, route: str) -> bool:
    """True when a fence entry's route belongs to the kind: ``scr`` and ``mic`` were put (``stock``/``link``), ``rec`` was asked for (``app``)."""
    return route == "app" if kind == "rec" else route in ("stock", "link")


def _tag(exc: BaseException, *, sent: bool, confirmed: bool) -> None:
    """Say on the exception how far the open got: ``open_sent`` (the packet went out), ``open_confirmed`` (a reply
    with a descriptor came back). The probe's verdict path reads them (PLAN 3.7)."""
    exc.open_sent = sent  # type: ignore[attr-defined]
    exc.open_confirmed = confirmed  # type: ignore[attr-defined]


def sha1(data: bytes) -> str:
    """SHA-1 hex digest: a checksum for read-back comparison, not a security boundary."""
    return hashlib.sha1(data).hexdigest()  # noqa: S324


@dataclass(frozen=True)
class PutDetail:
    """What the last ``put`` did beyond the facade's ``FileInfo``: for the tool's reply and the transcript."""

    created: bool
    backup: str = ""
    backup_sha1: str = ""
    moved_bytes: int = 0
    tail_unverified: bool = False  # the read-back matched except the last byte, which Luma cannot return (a final #, $, * or })
    backup_tail: str = ""  # tail_status() of the back-up read: "one_byte_missing" means the back-up is one byte short


@dataclass(frozen=True)
class PutNewResult:
    """What ``put_new`` wrote: the path, the size and the SHA-1 of the bytes read back."""

    path: str
    size: int
    sha1: str


@dataclass
class _PutState:
    """What one put has done so far; survives an exception so the transcript line and the Unknown text are complete."""

    created: bool = False
    backup: str = ""
    backup_sha1: str = ""
    moved: int = 0
    readback_sha1: str = ""
    outcome: str = ""
    tail_unverified: bool = False
    backup_tail: str = ""

    def recovery(self) -> str:
        """Where the old bytes are, for every Unknown/Failed text."""
        if self.backup:
            short = "; the back-up is one byte short (the file's last byte was #, $, * or } and cannot be read)" if self.backup_tail == "one_byte_missing" else ""
            return f"the previous content is saved in {self.backup} (SHA-1 {self.backup_sha1}){short}"
        return "there is no back-up: the file did not exist before this put" if self.created else "no back-up was taken"


def _default_read_paths() -> Sequence[str]:
    try:
        return read_console_config().read_paths
    except (ConfigError, OSError, UnicodeDecodeError):
        return ()


def _default_list_settings() -> ListSettings:
    try:
        config = read_console_config()
    except (ConfigError, OSError, UnicodeDecodeError):
        return ListSettings("read", ())
    return ListSettings(config.list_scope, config.list_roots, config.list_note)


class SdFiles:
    """The ``files`` facade for a real console at ``host``."""

    def __init__(
        self,
        host: str,
        *,
        manifests: ManifestsFacade,
        run: RunFacade,
        gdb: GdbFacade,
        calibration: CalibrationFacade,
        record_reader: RecordReader,
        connect: Callable[[str, int, float], socket.socket] | None = None,
        read_paths: Callable[[], Sequence[str]] = _default_read_paths,
        list_settings: Callable[[], ListSettings] = _default_list_settings,
        mono: Callable[[], float] = time.monotonic,
        pause_s: float = RECONNECT_PAUSE_S,
    ) -> None:
        self._host, self._run, self._gdb, self._cal = host, run, gdb, calibration
        self._connect, self._mono, self._pause_s = connect, mono, pause_s
        self.records = OwnRecords(run, record_reader)
        self.policy = Policy(
            lambda: self._manifests(manifests), read_paths, self.records.stems, lambda canon: self.records.spelling(canon) is not None,
            list_settings=list_settings,
        )
        self._lock = anyio.Lock()
        self._started: dict[str, set[ProcessInfo]] = {}  # manifest name -> the processes of a ``.3dsx`` this server started
        self._client_cache: VFileClient | None = None
        self.last_put = PutDetail(created=False)
        self.last_size_tail_unverified = True

    # ---- helpers -------------------------------------------------------------------------
    @staticmethod
    def _manifests(manifests: ManifestsFacade) -> list[Any]:
        return [m for m in (manifests.get(name) for name in manifests.names()) if m is not None]

    @property
    def cap_bytes(self) -> int:
        """Bytes one transfer may move: 30 s x the calibrated throughput."""
        return int(TRANSFER_DEADLINE_S * self._cal.param("vfile_throughput_bps"))

    @property
    def transcript_skipped(self) -> int:
        """Transcript lines the reader could not use in the current run (for ``n3ds_status``)."""
        return self.records.skipped + self.records.rejected

    def open_error_count(self) -> int:
        """Server-side ``vFile:open`` failures so far in this process (an ``F-1`` reply, or a create sent with no reply). A
        stat of a missing name is not one (the stat packet is not an open). The Phase 3 sitting script stops on the first."""
        return 0 if self._client_cache is None else self._client_cache.open_errors

    def _client(self) -> VFileClient:
        if self._client_cache is None:
            # The flag shapes only the default connector. A connector passed in (the loopback test hook) is built by
            # `wiring._port_connector`, which gets the flag there; `VFileClient` refuses both together.
            self._client_cache = VFileClient(
                self._host,
                timeout=self._cal.param("vfile_timeout_s"),
                max_opens=int(self._cal.param("vfile_opens")),
                connect=self._connect,
                nodelay=self._connect is None and self._cal.flag("vfile_nodelay"),
                pause_s=self._pause_s,
                on_bug=self._bug,
                open_guard=self._open_guard,
            )
        return self._client_cache

    def _open_guard(self, canon: str, create: bool) -> str | None:
        """The client's last check before an open packet: the probe tree only takes the exact probe names (their folders are
        never opened), everything else must not look like a folder (:meth:`Policy.open_refusal`)."""
        if in_probe_tree(canon):
            head, _, name = canon.rpartition("/")
            exact = name == PROBE_BOOT_NAME or any(pattern.fullmatch(name) for pattern in _PROBE_NAMES.values())
            return None if head.rpartition("/")[0] == PROBE_ROOT and exact else f"{canon} is not an exact probe file name"
        return self.policy.open_refusal(canon)

    def _shape(self, canon: str, what: str) -> None:
        """Refuse before any thread or packet when the path may be a folder or has no file extension."""
        why = self._open_guard(canon, False)
        if why:
            raise Refused(Reason.PATH_POLICY, f"{what} of {canon} refused: {why}")

    def close(self) -> None:
        """Drop the vFile connection (the next call reconnects)."""
        if self._client_cache is not None:
            self._client_cache.close()

    def _bug(self, text: str) -> None:
        """A 'cannot happen' event: one transcript line and one line in the run folder's bugs.txt."""
        LOG.error("vFile bug: %s", text)
        self._run.record({"event": "bug", "area": "files", "text": text})
        info = self._run.current()
        if info and Path(info.folder).is_dir():
            with (Path(info.folder) / "bugs.txt").open("a", encoding="utf-8") as handle:
                handle.write(f"files: {text}\n")

    def _meter(self) -> Meter:
        return Meter(self.cap_bytes, TRANSFER_DEADLINE_S, self._mono)

    @contextmanager
    def _metered(self, meter: Meter) -> Iterator[VFileClient]:
        """The client with ``meter`` as its time budget for the length of one transfer."""
        client = self._client()
        client.budget = meter
        try:
            yield client
        finally:
            client.budget = None

    @staticmethod
    def _canon(path: str, *, directory: bool = False) -> str:
        try:
            return canonical(path, allow_trailing_slash=directory)
        except PathError as exc:
            raise Refused(Reason.PATH_POLICY, f"path refused: {exc}") from exc

    def _deny(self, canon: str, what: str) -> Refused:
        return Refused(Reason.PATH_POLICY, f"{what} of {canon} refused; {self.policy.allowed_text()}")

    async def _thread(self, fn: Callable[..., T], *args: Any) -> T:
        """Run blocking ``fn`` under the lock in a worker thread; cancellation waits for the socket timeout."""
        async with self._lock:
            return await anyio.to_thread.run_sync(fn, *args)

    def _transport_failed(self, what: str, exc: Exception) -> FilesFailed | Refused:
        """A transport error as a FAILED, for calls that do not change the console (post-write catchers of a put make an Unknown
        instead; the one tidy delete uses :meth:`_delete_may_have_landed`). A ``?`` that was answered with something other than
        ``W00`` is a REFUSED (W0): nothing but ``?`` was sent."""
        self.close()
        if isinstance(exc, StatusNotClean):
            return Refused(Reason.GDB_UNAVAILABLE, SELECTED_TEXT)
        return FilesFailed(f"{what}: {type(exc).__name__}: {exc}")

    def _delete_may_have_landed(self, exc: Exception) -> FilesFailed:
        """A transport or protocol error after the unlink packet may have gone out: FAILED, never UNKNOWN (a tidy, plan section 1),
        and the record stays. The text says the delete may have landed."""
        self.close()
        return FilesFailed(f"delete_probe_own: {type(exc).__name__}: {exc}; the unlink may have been sent, so the delete may have landed (the record stays)",
                           Reason.DEADLINE if isinstance(exc, TimeoutError) else Reason.INTERNAL)

    async def _running(self, what: str) -> list[ProcessInfo]:
        """The console's running processes; a process list that cannot be read is a REFUSED."""
        try:
            return list(await self._gdb.processes())
        except (OSError, RuntimeError, NotImplementedError, TimeoutError) as exc:
            LOG.warning("%s: process list unavailable: %s", what, exc)
            raise Refused(Reason.BAD_ARGUMENT, f"{what} refused: cannot tell what is running (the console's process list cannot be read)") from exc

    # ---- exists --------------------------------------------------------------------------
    async def exists(self, path: str, *, time_cap_s: float | None = None) -> bool:
        """Stat ``path`` (never a failed open). Allowed on readable paths and any screenshot-directory name.

        ``time_cap_s`` bounds the whole call (the probe's poll and final stat use ``probe_put_s``, the ``F`` of the deadline
        formula, review m3): past it the connection is dropped and the result is ``FilesFailed`` (``DEADLINE``)."""
        canon = self._canon(path)
        await self.records.refresh()
        if not self.policy.can_stat(canon):
            raise self._deny(canon, "exists")
        return await self._thread(self._exists_sync, canon, time_cap_s)

    def _exists_sync(self, canon: str, time_cap_s: float | None = None) -> bool:
        if time_cap_s is None:
            try:
                return self._client().stat(canon).exists
            except (*_TRANSPORT, VFileError) as exc:
                raise self._transport_failed("exists", exc) from exc
        meter = Meter(self.cap_bytes, min(max(time_cap_s, 0.1), TRANSFER_DEADLINE_S), self._mono)
        try:
            with self._metered(meter) as client:
                return client.stat(canon).exists
        except TimedOut:
            self.close()
            raise FilesFailed(f"exists passed its {time_cap_s:g} s time cap", Reason.DEADLINE) from None
        except (*_TRANSPORT, VFileError) as exc:
            raise self._transport_failed("exists", exc) from exc

    async def exists_many(self, paths: Sequence[str]) -> list[bool]:
        """Stat up to ``MAX_STAT_BATCH`` paths in one pipelined batch; the answers are in the order of ``paths``.

        Every path passes the same checks as ``exists`` BEFORE anything is sent (one refusal refuses the batch).
        A transport or protocol error anywhere in the batch fails the whole batch: no guessed ``False``.
        """
        if len(paths) > MAX_STAT_BATCH:
            raise Refused(Reason.BAD_ARGUMENT, f"exists_many takes at most {MAX_STAT_BATCH} paths, got {len(paths)}")
        canons = [self._canon(path) for path in paths]
        await self.records.refresh()
        for canon in canons:
            if not self.policy.can_stat(canon):
                raise self._deny(canon, "exists")
        if not canons:
            return []
        return await self._thread(self._exists_many_sync, canons)

    def _exists_many_sync(self, canons: list[str]) -> list[bool]:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                found = client.stat_many(canons)
        except TimedOut:
            self.close()
            raise FilesFailed("exists_many passed the 30 s transfer limit", Reason.DEADLINE) from None
        except (*_TRANSPORT, VFileError) as exc:
            raise self._transport_failed("exists_many", exc) from exc
        if len(found) != len(canons):
            self.close()
            raise FilesFailed("exists_many: the console answered a different number of stats than were asked")
        return [item.exists for item in found]

    # ---- get -----------------------------------------------------------------------------
    async def get(self, path: str) -> bytes:
        """Read a whole file (at most ``cap_bytes``, within 30 s)."""
        canon = self._canon(path)
        await self.records.refresh()
        if not self.policy.can_read(canon):
            raise self._deny(canon, "get")
        self._shape(canon, "get")
        return await self._thread(self._get_sync, canon)

    def _too_large(self, canon: str, meter: Meter) -> Refused:
        return Refused(
            Reason.BAD_ARGUMENT,
            f"{canon} is larger than the transfer cap of {meter.cap} bytes "
            f"(30 s x {self._cal.param('vfile_throughput_bps'):g} B/s){BULK_HINT}",
        )

    def _get_sync(self, canon: str) -> bytes:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                return client.read_file(canon, meter)  # the cap is enforced by the meter while reading: stat has no size
        except TooLarge:
            self.close()
            raise self._too_large(canon, meter) from None
        except TimedOut:
            self.close()
            raise FilesFailed(f"get of {canon} passed the 30 s transfer limit", Reason.DEADLINE) from None
        except VFileError as exc:
            if exc.op == "open" and exc.errno == ERRNO_ENOENT:
                raise FileNotFoundError(canon) from None
            raise self._transport_failed("get", exc) from exc
        except _TRANSPORT as exc:
            raise self._transport_failed("get", exc) from exc

    # ---- ranged read and file size (the save copy, PLAN 5.6) ----------------------------------
    async def file_size(self, path: str) -> int | None:
        """The size of ``path``, learned by a bounded 1-byte read probe (Luma's stat has none); None when it does not exist."""
        canon = self._canon(path)
        await self.records.refresh()
        if not self.policy.can_size(canon):
            raise self._deny(canon, "size")
        self._shape(canon, "size")
        return await self._thread(self._file_size_sync, canon)

    def _file_size_sync(self, canon: str) -> int | None:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                if not client.stat(canon).exists:
                    return None
                size = client.file_size(canon, meter, limit=meter.cap)
                self.last_size_tail_unverified = client.size_tail_unverified  # False: the size is exact (see VFileClient.file_size)
                return size
        except TooLarge:
            self.close()
            raise self._too_large(canon, meter) from None
        except TimedOut:
            self.close()
            raise FilesFailed("size probe passed the 30 s transfer limit", Reason.DEADLINE) from None
        except VFileError as exc:
            raise self._transport_failed("size", exc) from exc
        except _TRANSPORT as exc:
            raise self._transport_failed("size", exc) from exc

    async def stat_info(self, path: str) -> StatResult:
        """The vFile ``stat`` of ``path``: existence only. Allowed wherever ``exists`` is, the probe tree included (a stat
        reveals no byte)."""
        canon = self._canon(path)
        await self.records.refresh()
        if not self.policy.can_stat(canon):
            raise self._deny(canon, "stat")
        return await self._thread(self._stat_info_sync, canon)

    def _stat_info_sync(self, canon: str) -> StatResult:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                return client.stat(canon)
        except TimedOut:
            self.close()
            raise FilesFailed("stat passed the 30 s transfer limit", Reason.DEADLINE) from None
        except (*_TRANSPORT, VFileError) as exc:
            raise self._transport_failed("stat", exc) from exc

    async def read_chunk(self, path: str, offset: int, count: int) -> bytes:
        """Read up to ``count`` bytes of ``path`` from ``offset`` in ONE transfer (its own meter: cap and 30 s).

        ``count`` must not exceed the transfer cap. A result shorter than ``count`` means the end of the file.
        """
        canon = self._canon(path)
        if offset < 0 or count < 0:
            raise Refused(Reason.BAD_ARGUMENT, "read_chunk needs a non-negative offset and count")
        if count > self.cap_bytes:
            raise Refused(Reason.BAD_ARGUMENT, f"read_chunk of {count} bytes is over the transfer cap of {self.cap_bytes} bytes")
        await self.records.refresh()
        if not self.policy.can_read(canon):
            raise self._deny(canon, "read_chunk")
        self._shape(canon, "read_chunk")
        return await self._thread(self._read_chunk_sync, canon, offset, count)

    def _read_chunk_sync(self, canon: str, offset: int, count: int) -> bytes:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                fd = client.open(canon, O_RDONLY)
                try:
                    out = bytearray()
                    while len(out) < count:
                        piece = client.pread_piece(fd, min(READ_CHUNK, count - len(out)), offset + len(out))
                        if not piece:
                            break
                        meter(len(piece))
                        out += piece
                    return bytes(out)
                finally:
                    client._close_quietly(fd)  # noqa: SLF001 - the client's own close-and-drop rule
        except TooLarge:
            self.close()
            raise FilesFailed("read_chunk moved more than the transfer cap") from None
        except TimedOut:
            self.close()
            raise FilesFailed(f"read_chunk of {canon} passed the 30 s transfer limit", Reason.DEADLINE) from None
        except VFileError as exc:
            if exc.op == "open" and exc.errno == ERRNO_ENOENT:
                raise FileNotFoundError(canon) from None
            raise self._transport_failed("read_chunk", exc) from exc
        except _TRANSPORT as exc:
            raise self._transport_failed("read_chunk", exc) from exc

    # ---- put -----------------------------------------------------------------------------
    async def put(self, path: str, data: bytes) -> FileInfo:
        """Write ``data`` with back-up, read-back and restore. ``last_put`` carries the details.

        Every call, whatever its outcome, leaves one ``put`` line in the transcript (outcome, SHA-1s, back-up path).
        """
        state, canon = _PutState(), path
        try:
            canon = self._canon(path)
            await self.records.refresh()
            if self.policy.is_protected_log(canon):
                raise Refused(Reason.BAD_ARGUMENT, f"put of {canon} {LOG_REFUSAL}")
            if not self.policy.can_write(canon):
                raise self._deny(canon, "put")
            self._shape(canon, "put")
            await self.check_saves(canon)
            cap = self.cap_bytes
            if 2 * len(data) > cap:
                raise Refused(
                    Reason.BAD_ARGUMENT,
                    f"{len(data)} bytes is too big for one transfer: a put moves its bytes twice (write and read-back) "
                    f"and the cap is {cap} bytes (30 s x {self._cal.param('vfile_throughput_bps'):g} B/s), "
                    f"so the largest put is {cap // 2} bytes{BULK_HINT}",
                )
            info = self._run.current()
            folder = info.folder if info else None
            result = await self._thread(self._put_sync, canon, data, folder, state)
            state.outcome = "ok"
            return result
        except Refused:
            state.outcome = state.outcome or "refused"
            raise
        except FilesFailed:
            state.outcome = state.outcome or "failed"
            raise
        except Unknown:
            state.outcome = state.outcome or "unknown"
            raise
        except BaseException:
            state.outcome = state.outcome or "interrupted"
            raise
        finally:
            self.last_put = PutDetail(state.created, state.backup, state.backup_sha1, state.moved, state.tail_unverified, state.backup_tail)
            self._run.record({
                "event": "put", "path": canon, "outcome": state.outcome, "size": len(data), "sha1": sha1(data),
                "readback_sha1": state.readback_sha1, "backup": state.backup, "backup_sha1": state.backup_sha1,
                "created": state.created, "tail_unverified": state.tail_unverified, "backup_tail": state.backup_tail,
            })  # fmt: skip

    async def processes_or_none(self) -> frozenset[ProcessInfo] | None:
        """The running processes, or None when the list cannot be read. Nothing is switched on for it."""
        try:
            return frozenset(await self._gdb.processes())
        except (OSError, RuntimeError, NotImplementedError, TimeoutError, Refused) as exc:
            LOG.warning("process list unavailable: %s", exc)
            return None

    def note_started(self, apps: Sequence[str], processes: Iterable[ProcessInfo]) -> None:
        """A ``.3dsx`` of the manifests ``apps`` was started by this server and runs in ``processes``: each app counts as running
        while one of them is listed (``check_saves``). Kept in memory only: a restarted server has forgotten it."""
        seen = set(processes)
        for app in apps if seen else ():
            self._started.setdefault(app, set()).update(seen)

    async def check_saves(self, canons: str | Sequence[str], what: str = "save-file put", session: Any = None, *,
                          off_fix: str = "switch the debugger on") -> bool:
        """Refuse ``what`` while an app that owns one of ``canons`` (``sdmc:`` paths, see ``Policy.change_owners``) runs;
        an app whose state we cannot read counts as running. No owner: returns False at once, nothing
        is asked or sent. True: the running apps were read.

        With a ``session`` (the link road, which does not ask for the debugger itself) ``require_gdb`` comes first, since
        the process list needs it; its ``Refused`` gets ``off_fix`` added, and a ``Failed`` or ``Unknown`` of an ARM
        passes unchanged. The check looks once, before the change: an app that starts in that moment is not seen.

        A listed ``hbldr_host`` title refuses every change that has an owner, and so does a ``.3dsx`` this server started
        (``note_started``). NOT seen: a ``.3dsx`` started by hand, or by another server, with no ``hbldr_host`` manifest accepted.

        Process names are at most 8 characters, so the manifest name is cut to 8 and compared (case-folded) with each
        running name cut the same way.
        """
        paths = [canons] if isinstance(canons, str) else canons
        owners = {m.name: m for canon in paths for m in self.policy.change_owners(canon)}
        if not owners:
            return False
        if session is not None:
            try:
                await session.require_gdb()
            except Refused as exc:
                raise Refused(exc.reason, f"{exc.text}; the running apps cannot be listed, so a save is not touched; {off_fix}") from exc
        listed = await self._running(what)
        # a started ``.3dsx`` is over once its process is gone or its pid is listed under another name; only a list that was read says so
        self._started = {app: still for app, seen in self._started.items() if (still := seen.intersection(listed))}
        running = {p.name.casefold()[:OSDATA_NAME_CHARS] for p in listed}
        way_out = "close the app, then do this again"
        for host in self.policy.host_manifests():
            if host.process_name.casefold()[:OSDATA_NAME_CHARS] in running:
                raise Refused(Reason.BAD_ARGUMENT, f"{what} refused: a .3dsx may be running in {host.name} ({host.process_name}); "
                                                   "its app cannot be told apart; close it, then do this again")
        for manifest in owners.values():
            if manifest.process_name.casefold()[:OSDATA_NAME_CHARS] in running:
                raise Refused(Reason.BAD_ARGUMENT, f"{what} refused: {manifest.name} ({manifest.process_name}) is running; {way_out}")
            if manifest.name in self._started:
                pids = ", ".join(str(p.pid) for p in sorted(self._started[manifest.name], key=lambda p: p.pid))
                raise Refused(Reason.BAD_ARGUMENT, f"{what} refused: {manifest.name} was started as a .3dsx by this server and its "
                                                   f"process (pid {pids}) still runs; {way_out}")
        return True

    @staticmethod
    def _backup_dir(folder: str | None) -> Path:
        if folder is None or not Path(folder).is_dir():
            raise Refused(
                Reason.BAD_ARGUMENT,
                "put over an existing file needs an open run folder to back the old file up into; start a run first",
            )
        target = Path(folder) / "backups"
        target.mkdir(exist_ok=True)
        return target

    def _put_sync(self, canon: str, data: bytes, folder: str | None, state: _PutState) -> FileInfo:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                return self._put_steps(client, canon, data, folder, meter, state)
        finally:
            state.moved = meter.moved

    def _put_steps(
        self, client: VFileClient, canon: str, data: bytes, folder: str | None, meter: Meter, state: _PutState
    ) -> FileInfo:
        try:
            before = client.stat(canon)
        except TimedOut:
            self.close()
            raise FilesFailed("put passed the 30 s transfer limit at the first stat; nothing was written", Reason.DEADLINE) from None
        except (*_TRANSPORT, VFileError) as exc:
            raise self._transport_failed("put (stat)", exc) from exc
        old: bytes | None = None
        if before.exists:  # a too big old file stops inside the back-up read (the meter), never from a size
            old = self._backup(client, canon, folder, meter, state)
            # back-up read (counted) + write + read-back + a possible restore (write + read-back of the old bytes)
            if meter.moved + 2 * len(data) + 2 * len(old) > meter.cap:
                raise Refused(
                    Reason.BAD_ARGUMENT,
                    f"with the {len(old)}-byte back-up read, the put (and a possible restore of the old file) no longer fits "
                    f"the {meter.cap}-byte transfer cap (back-up + 2 x new + 2 x old)",
                )
        else:
            state.created = True
            self.records.file_created(canon)  # BEFORE the first write: a partial new file stays removable with rm
        self._write_checked(client, canon, data, meter, state, "write")
        got = self._read_back(client, canon, data, meter, state)
        got_sha = sha1(got)
        state.readback_sha1 = got_sha
        matches, state.tail_unverified = readback_matches(data, got)  # a final #, $, * or } is never returned by Luma (net.c:64)
        if not matches:
            self._undo(client, canon, old, meter, state, got_sha)  # raises Unknown when it had to restore
            state.outcome = "mismatch_removed"
            raise FilesFailed(f"read-back of {canon} did not match (SHA-1 {got_sha} != {sha1(data)}); the new file was removed")
        return FileInfo(canon, len(data), sha1(data))

    def _backup(self, client: VFileClient, canon: str, folder: str | None, meter: Meter, state: _PutState) -> bytes:
        target = self._backup_dir(folder)
        try:
            old = client.read_file(canon, meter)
        except TooLarge:
            self.close()
            raise Refused(Reason.BAD_ARGUMENT, f"{canon} is too big to back up within the {meter.cap}-byte transfer cap") from None
        except TimedOut:
            self.close()
            raise FilesFailed("the back-up read passed the 30 s transfer limit; nothing was written", Reason.DEADLINE) from None
        except (*_TRANSPORT, VFileError) as exc:
            raise self._transport_failed("put (back-up read)", exc) from exc
        digest = sha1(old)
        saved = target / f"{digest[:12]}-{basename(canon)}"
        try:
            saved.write_bytes(old)
        except OSError as exc:
            raise FilesFailed(f"cannot save the back-up into the run folder ({exc}); nothing was written") from exc
        state.backup, state.backup_sha1, state.backup_tail = str(saved), digest, tail_status(old)
        return old

    def _write_checked(
        self, client: VFileClient, canon: str, data: bytes, meter: Meter, state: _PutState, what: str
    ) -> None:
        opened, sent = [], []
        try:
            client.write_file(canon, data, meter, lambda: opened.append(True), on_sent=lambda: sent.append(True))
        except (*_STOPPED, *_TRANSPORT, VFileError) as exc:
            self.close()
            if not opened and sent and not (isinstance(exc, VFileError) and exc.op == "open"):
                # Review 2 M6: the open packet went out and no reply with a descriptor came back. Luma creates and
                # truncates BEFORE it replies (tio.c 271-283), so the file may be new or empty: the state is unknown.
                raise Unknown(
                    Reason.INTERNAL,
                    f"{what} of {canon}: the open was sent but not confirmed ({type(exc).__name__}: {exc}); "
                    f"Luma may have created or truncated the file; {state.recovery()}",
                ) from exc
            if not opened:
                if state.created and what == "write":
                    self.records.file_removed(canon)  # the open failed: no file was made
                if isinstance(exc, VFileError) and exc.op == "open" and exc.errno == ERRNO_ENOENT:
                    raise FilesFailed(f"the directory of {canon} does not exist (vFile cannot make one)") from exc
                reason = Reason.DEADLINE if isinstance(exc, TimedOut) else Reason.INTERNAL
                raise FilesFailed(f"put could not open {canon}: {type(exc).__name__}: {exc}", reason) from exc
            raise Unknown(
                Reason.INTERNAL,
                f"{what} of {canon} was interrupted ({type(exc).__name__}: {exc}); its content is unknown; "
                f"{state.recovery()}",
            ) from exc

    def _read_back(self, client: VFileClient, canon: str, data: bytes, meter: Meter, state: _PutState) -> bytes:
        try:
            return client.read_file(canon, meter, limit=len(data) + 1)
        except (*_STOPPED, *_TRANSPORT, VFileError) as exc:
            self.close()
            raise Unknown(
                Reason.INTERNAL,
                f"{canon} was written but the read-back failed ({type(exc).__name__}: {exc}); {state.recovery()}",
            ) from exc

    def _undo(
        self, client: VFileClient, canon: str, old: bytes | None, meter: Meter, state: _PutState, bad_sha: str
    ) -> None:
        """Mismatch: put the old bytes back (and check) or remove the file we just created.

        The restore counts against the same meter as the put; when it cannot finish in the budget it is Unknown.
        """
        try:
            meter.check()
            if old is None:
                client.unlink(canon)
                self.records.file_removed(canon)
                return
            self._write_checked(client, canon, old, meter, state, "restore")
            if not readback_matches(old, client.read_file(canon, meter, limit=len(old) + 1))[0]:
                raise Unknown(Reason.INTERNAL, f"restoring {canon} did not verify; {state.recovery()}")
            # A restore can never be proven whole: the back-up was read through Luma's pread, which loses a final #, $, * or },
            # so the file may now be one byte short. The put is UNKNOWN (and latches) even when the read-back agrees.
            state.outcome = "mismatch_restored"
            raise Unknown(
                Reason.INTERNAL,
                f"read-back of {canon} did not match (SHA-1 {bad_sha}); the previous content was written back, but a restore "
                f"cannot be proven whole (a final #, $, * or }} byte cannot be read); {state.recovery()}",
            )
        except Unknown:
            raise
        except (*_STOPPED, FilesFailed, *_TRANSPORT, VFileError) as exc:
            self.close()
            raise Unknown(
                Reason.INTERNAL,
                f"{canon} mismatched on read-back (got SHA-1 {bad_sha}) and the clean-up failed "
                f"({type(exc).__name__}: {exc}); {state.recovery()}",
            ) from exc

    # ---- the probe folder (PLAN 3.7): put_new, get_probe_answer, probe_size -------------------------
    def _probe_name(
        self, canon: str, kinds: Sequence[str], *, proc8: str, session: int | None, seq: int | None
    ) -> tuple[str, str, tuple[int, ...]]:  # fmt: skip
        """(folder, kind, hex fields) of a probe name, or ``Refused``. Only the exact names of PLAN 3.2/3.3 pass:
        ``req-<s>-<q>.bin``, ``go-<s>-<q>-<exp>-<crc>``, ``rsp-<s>-<q>.bin`` and (``boot``) ``boot.txt``, directly in
        ``sdmc:/3ds-mcp/probe/<proc8>/`` for the caller's OWN ``proc8`` (the folder of a manifest with ``probe``), and for
        the caller's own session and seq: a request, marker or answer carries them, the boot file carries neither
        (review m9)."""
        head, _, name = canon.rpartition("/")
        root, _, folder = head.rpartition("/")
        if root != PROBE_ROOT or not _PROBE_PROC8.fullmatch(folder):
            raise Refused(Reason.PATH_POLICY, f"{canon} is not a file directly in {PROBE_ROOT}/<process>/")
        if not _PROBE_PROC8.fullmatch(proc8) or folder != proc8:
            raise Refused(Reason.PATH_POLICY, f"{canon} is not in the caller's own probe folder {PROBE_ROOT}/{proc8}/")
        if "boot" in kinds and name == PROBE_BOOT_NAME:
            if session is not None or seq is not None:
                raise Refused(Reason.PATH_POLICY, "the boot file belongs to no session or seq")
            return head, "boot", ()
        for kind in kinds:
            match = _PROBE_NAMES.get(kind)
            if match is not None and (found := match.fullmatch(name)):
                fields = tuple(int(group, 16) for group in found.groups())
                if session is None or seq is None or fields[0] != session or fields[1] != seq:
                    raise Refused(Reason.PATH_POLICY, f"{canon} is not the caller's own session and seq")
                return head, kind, fields
        raise Refused(Reason.PATH_POLICY, f"{name!r} is not a probe file name this call may use ({', '.join(kinds)})")

    async def put_new_room(self, kind: str) -> int:
        """The most one ``put_new`` of a ``kind`` file may hold on this route: the kind's limit, and half the transfer cap."""
        return min(PUT_NEW_LIMITS.get(kind, PUT_NEW_MAX_BYTES), self.cap_bytes // 2)

    async def put_new(
        self, path: str, data: bytes, *, time_cap_s: float, session: int, seq: int, proc8: str,
        on_sent: Callable[[], None] | None = None,
    ) -> PutNewResult:  # fmt: skip
        """Create a probe request (``req-``) or marker (``go-``) file that does not exist yet (PLAN 3.7).

        Rule 7's fence stays (stat, write, read-back, SHA-1 compare, the transcript line, the open count), but there is
        no back-up, no restore and no unlink: the name is stat'ed first (``ProbeNameTaken`` before any packet that
        writes), then created with ``O_CREAT | O_EXCL``. ``on_sent`` runs immediately before the open packet goes out
        (from a worker thread; it must only set a flag). Every exception raised after that carries ``open_sent`` and
        ``open_confirmed`` (see :func:`_tag`): not confirmed means the file may exist anyway. The whole call is capped
        at ``time_cap_s`` seconds. ``session``, ``seq`` and ``proc8`` are required and must match the name and its folder."""
        canon = self._canon(path)
        _, kind, _fields = self._probe_name(canon, ("req", "go", "scr", "mic", "cam"), proc8=proc8, session=session, seq=seq)
        biggest = PUT_NEW_LIMITS.get(kind, PUT_NEW_MAX_BYTES)
        if not data or len(data) > biggest or 2 * len(data) > self.cap_bytes:
            raise Refused(Reason.BAD_ARGUMENT, f"put_new of a {kind} file takes 1 to {biggest} bytes (and at most half the transfer cap), got {len(data)}")
        state = _PutState(created=True)
        try:
            result = await self._thread(self._put_new_sync, canon, data, time_cap_s, on_sent, state)
            state.outcome = "ok"
            return result
        except ProbeNameTaken:
            state.outcome = "name_taken"
            raise
        except Refused:
            state.outcome = state.outcome or "refused"
            raise
        except FilesFailed:
            state.outcome = state.outcome or "failed"
            raise
        except Unknown:
            state.outcome = state.outcome or "unknown"
            raise
        except BaseException:
            state.outcome = state.outcome or "interrupted"
            raise
        finally:
            self._run.record({
                "event": "put_new", "path": canon, "kind": kind, "outcome": state.outcome, "size": len(data),
                "sha1": sha1(data), "readback_sha1": state.readback_sha1,
            })  # fmt: skip

    def _put_new_sync(
        self, canon: str, data: bytes, time_cap_s: float, on_sent: Callable[[], None] | None, state: _PutState
    ) -> PutNewResult:  # fmt: skip
        meter = Meter(self.cap_bytes, min(max(time_cap_s, 0.1), TRANSFER_DEADLINE_S), self._mono)
        sent: list[bool] = []
        confirmed: list[bool] = []

        def mark_sent() -> None:
            sent.append(True)
            if on_sent is not None:
                on_sent()

        try:
            with self._metered(meter) as client:
                try:
                    before = client.stat(canon)
                except TimedOut:
                    self.close()
                    raise FilesFailed("put_new passed its time cap at the first stat; nothing was written", Reason.DEADLINE) from None
                except (*_TRANSPORT, VFileError) as exc:
                    raise self._transport_failed("put_new (stat)", exc) from exc
                if before.exists:
                    raise ProbeNameTaken(canon)
                self._probe_fence(canon, "put")  # only now the stat has shown the name absent, and before the open packet
                try:
                    client.write_file(
                        canon, data, meter, lambda: confirmed.append(True),
                        flags=O_WRONLY | O_CREAT | O_EXCL, on_sent=mark_sent,
                    )  # fmt: skip
                except (*_STOPPED, *_TRANSPORT, VFileError) as exc:
                    self.close()
                    _tag(exc, sent=bool(sent), confirmed=bool(confirmed))
                    raise self._put_new_failure(canon, exc, bool(sent), bool(confirmed)) from exc
                got_bytes = self._put_new_read_back(client, canon, data, meter, sent=True)
                got = sha1(got_bytes)
                state.readback_sha1 = got
                matches, state.tail_unverified = readback_matches(data, got_bytes)
                if not matches:
                    failure = FilesFailed(
                        f"read-back of {canon} did not match (SHA-1 {got} != {sha1(data)}); the name is never reused"
                    )
                    _tag(failure, sent=True, confirmed=True)
                    raise failure
                return PutNewResult(canon, len(data), sha1(data))
        finally:
            state.moved = meter.moved

    def _probe_fence(self, canon: str, action: str) -> None:
        """Write the ``own_probe`` line ``put`` (stock route) or ``removed``. A line that cannot be written is logged: the name then
        has no fence entry and is never deleted (safe), and the put itself goes on."""
        try:
            if action == "put":
                self.records.probe_put(canon, "stock")
            else:
                self.records.probe_removed(canon)
        except Exception:  # noqa: BLE001 - the fence is best effort; a missing line only means "never deleted"
            LOG.warning("own_probe %s line for %s could not be written", action, canon, exc_info=True)

    def _put_new_failure(self, canon: str, exc: Exception, sent: bool, confirmed: bool) -> FilesFailed | Unknown:
        """Class a failure of the create-and-write: before the packet or an ``F-1`` reply the state is known (nothing,
        or an inert file); an unconfirmed open or an interrupted write is unknown (Luma creates before it replies)."""
        reason = Reason.DEADLINE if isinstance(exc, TimedOut) else Reason.INTERNAL
        if not sent:
            failure = FilesFailed(f"put_new could not open {canon}: {type(exc).__name__}: {exc}; nothing was written", reason)
        elif isinstance(exc, VFileError) and exc.op == "open":
            self._probe_fence(canon, "removed")  # a confirmed refusal: the name is not ours (O_EXCL lost to another writer)
            failure = FilesFailed(f"the exclusive create of {canon} failed (errno {exc.errno})", reason)
        elif not confirmed:
            failure = Unknown(
                Reason.INTERNAL,
                f"the exclusive create of {canon} was sent but not confirmed ({type(exc).__name__}: {exc}); it may exist",
            )  # fmt: skip
        else:
            failure = Unknown(
                Reason.INTERNAL, f"writing {canon} was interrupted ({type(exc).__name__}: {exc}); its content is unknown"
            )  # fmt: skip
        _tag(failure, sent=sent, confirmed=confirmed)
        return failure

    def _put_new_read_back(self, client: VFileClient, canon: str, data: bytes, meter: Meter, *, sent: bool) -> bytes:
        try:
            return client.read_file(canon, meter, limit=len(data) + 1)
        except (*_STOPPED, *_TRANSPORT, VFileError) as exc:
            self.close()
            failure = Unknown(Reason.INTERNAL, f"{canon} was written but the read-back failed ({type(exc).__name__}: {exc})")
            _tag(failure, sent=sent, confirmed=True)
            raise failure from exc

    async def get_probe_answer(
        self, path: str, *, proc8: str, session: int | None = None, seq: int | None = None, offset: int = 0, count: int | None = None
    ) -> bytes:  # fmt: skip
        """Read an answer (``rsp-<s>-<q>.bin``) or the probe's ``boot.txt`` of a probe folder (PLAN 3.7), whole
        (``count`` None: at most the transfer cap, within 30 s) or ``count`` bytes from ``offset`` in one transfer.
        ``FileNotFoundError`` when the file is not there. The generic ``get`` is closed to this tree."""
        canon = self._canon(path)
        self._probe_name(canon, ("rsp", "rec", "boot"), proc8=proc8, session=session, seq=seq)
        if offset < 0 or (count is not None and (count < 0 or count > self.cap_bytes)):
            raise Refused(Reason.BAD_ARGUMENT, "get_probe_answer needs a non-negative offset and a count within the transfer cap")
        if count is None:
            return await self._thread(self._get_sync, canon)
        return await self._thread(self._read_chunk_sync, canon, offset, count)

    async def probe_size(self, path: str, *, proc8: str, session: int | None = None, seq: int | None = None) -> int | None:
        """The size (read probe) of a probe answer or boot file (None when absent)."""
        canon = self._canon(path)
        self._probe_name(canon, ("rsp", "rec", "boot"), proc8=proc8, session=session, seq=seq)
        return await self._thread(self._file_size_sync, canon)

    async def delete_probe_own(self, path: str, *, proc8: str, session: int, cap_s: float, ask: AskEntry | None = None) -> bool:
        """Delete a ``scr-`` file this run put into its own probe folder, or a ``rec-`` file it asked the app to write (SDL-A2, SDL-A5).

        The fence: the exact ``scr-<session>-<seq>.bin`` or ``rec-<session>-<seq>.bin`` name of the caller's own ``proc8`` and CURRENT
        ``session``, and an ``own_probe put`` line (``scr``) or ``asked`` line (``rec``) with no ``removed`` after it; or, for a
        ``rec-`` only (any session), an open ask-log entry passed as ``ask`` and read again here (SDL-N9). A ``rec-`` is
        deleted only by ``ProbeService.record_get``, after it saved a checked copy. Anything else is REFUSED before a packet. One transcript line
        (``probe_tidy``, ``deleting``) goes out before the packet; when it cannot be written nothing is sent
        (``FilesFailed``). The whole call is hard-capped by :func:`probe_delete_cap` (no time left: ``FilesFailed``, nothing
        sent). Returns True when the name is gone. The ``removed`` line follows only when the entry's route is ``stock``: a
        ``link`` entry may have a ``.tmp`` this road cannot reach, so its record stays. A failed ``removed`` line is logged."""
        started = self._mono()
        canon = self._canon(path)
        seq = probe_seq_of(canon)
        kind = probe_delete_kind(canon)
        self._probe_name(canon, (kind,), proc8=proc8, session=session, seq=seq)
        await self.records.refresh()
        entry = self.records.probe_entry(canon) or ask_proof_entry(self.records, canon, kind, proc8, session, seq, ask)
        if entry is None or not probe_delete_route_ok(kind, entry["route"]):
            raise Refused(Reason.PATH_POLICY, f"{canon} has no own_probe put or asked line in this run (or its transcript cannot be trusted)")
        cap = probe_delete_cap(cap_s, float(self._cal.param("vfile_timeout_s"))) - (self._mono() - started)  # the refresh is part of the cap (A4-2)
        if cap <= 0:
            raise FilesFailed("delete_probe_own was not sent: no time is left for it", Reason.DEADLINE)
        return await self._thread(self._delete_probe_sync, canon, cap, entry["route"])

    def _delete_probe_sync(self, canon: str, cap_s: float, route: str) -> bool:
        try:
            self._run.record({"event": "probe_tidy", "path": canon, "phase": "deleting", "route": "stock"})
        except Exception as exc:  # noqa: BLE001 - no line, no packet (SDL-A2 S7)
            raise FilesFailed(f"delete_probe_own of {canon}: the transcript line could not be written ({type(exc).__name__}); nothing was sent") from exc
        meter = Meter(0, cap_s, self._mono)
        unlink_started = False
        try:
            with self._metered(meter) as client:
                try:
                    unlink_started = True  # from here the packet may be out
                    client.unlink(canon)
                except VFileError as exc:
                    if exc.errno != ERRNO_ENOENT:
                        raise self._delete_may_have_landed(exc) from exc
        except TimedOut:
            self.close()
            raise FilesFailed(f"delete_probe_own of {canon} passed its {cap_s:g} s cap", Reason.DEADLINE) from None
        except _TRANSPORT as exc:
            if unlink_started:
                raise self._delete_may_have_landed(exc) from exc
            raise self._transport_failed("delete_probe_own", exc) from exc  # the connect failed: nothing but ``?`` was sent
        if route in ("stock", "app"):  # an ``app`` entry (a ``rec-``) is written in place: no ``.tmp`` this road cannot reach
            self._probe_fence(canon, "removed")
        return True

    # ---- rm and the macro's delete ---------------------------------------------------------
    async def rm(self, path: str) -> bool:
        """Delete a file this server created in this run; False when it was already gone.

        The recorded path must be valid canonical and the file must be writable under the CURRENT policy; the
        caller's own canonical spelling is what gets unlinked.
        """
        canon = self._canon(path)
        await self.records.refresh()
        if self.policy.is_protected_log(canon):
            raise Refused(Reason.BAD_ARGUMENT, f"rm of {canon} {LOG_REFUSAL}")
        if self.records.spelling(canon) is None:
            why = f"; {self.records.problem}" if self.records.problem else ""
            raise Refused(Reason.BAD_ARGUMENT, f"rm refused: {canon} was not created by this server in this run{why}")
        if not self.policy.can_write(canon):
            raise Refused(Reason.PATH_POLICY, f"rm refused: {canon} is not a path this server may write")
        await self.check_saves(canon, "save-file rm")
        gone = await self._thread(self._unlink_sync, canon)
        self.records.file_removed(canon)
        return gone

    def _unlink_sync(self, canon: str) -> bool:
        try:
            self._client().unlink(canon)
        except VFileError as exc:
            if exc.errno == ERRNO_ENOENT:
                return False
            raise self._transport_failed("rm", exc) from exc
        except _TRANSPORT as exc:
            raise self._transport_failed("rm", exc) from exc
        return True

    def note_own_shot(self, stem: str) -> None:
        """Lane V calls this when the macro learns the stem of a screenshot it made."""
        if not valid_stem(stem):
            raise Refused(Reason.BAD_ARGUMENT, f"not a screenshot stem: {stem!r}")
        self.records.shot_created(stem)

    async def delete_own_shot(self, stem: str) -> bool:
        """The macro's only delete: the files of a stem this run created under ``sdmc:/luma/screenshots/``."""
        await self.records.refresh()
        if not valid_stem(stem) or stem not in self.records.stems():
            return False
        await self._thread(self._delete_shot_sync, shot_paths(stem))
        self.records.shot_deleted(stem)
        return True

    def _delete_shot_sync(self, paths: list[str]) -> None:
        for canon in paths:
            self._unlink_sync(canon)
