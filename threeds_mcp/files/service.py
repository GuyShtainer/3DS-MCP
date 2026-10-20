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
import socket
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import anyio.to_thread

from threeds_mcp.config import ConfigError, read_console_config
from threeds_mcp.files.ftpls import FTP_ERRORS, FTPD_PROCESS, FtpLister, FtplibLister, Listing, clean_names
from threeds_mcp.files.meter import Meter, TimedOut, TooLarge
from threeds_mcp.files.paths import PathError, basename, canonical
from threeds_mcp.files.policy import LOG_REFUSAL, OSDATA_NAME_CHARS, Policy, shot_paths, valid_stem
from threeds_mcp.files.records import OwnRecords, RecordReader
from threeds_mcp.files.vfile import (
    ERRNO_EISDIR,
    ERRNO_ENOENT,
    O_RDONLY,
    READ_CHUNK,
    RECONNECT_PAUSE_S,
    SELECTED_TEXT,
    RspError,
    StatusNotClean,
    VFileClient,
    VFileError,
)
from threeds_mcp.server.deadlines import TRANSFER_DEADLINE_S
from threeds_mcp.server.facade import (
    CalibrationFacade,
    FileInfo,
    GdbFacade,
    ManifestsFacade,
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


@dataclass
class _PutState:
    """What one put has done so far; survives an exception so the transcript line and the Unknown text are complete."""

    created: bool = False
    backup: str = ""
    backup_sha1: str = ""
    moved: int = 0
    readback_sha1: str = ""
    outcome: str = ""

    def recovery(self) -> str:
        """Where the old bytes are, for every Unknown/Failed text."""
        if self.backup:
            return f"the previous content is saved in {self.backup} (SHA-1 {self.backup_sha1})"
        return "there is no back-up: the file did not exist before this put" if self.created else "no back-up was taken"


def _default_read_paths() -> Sequence[str]:
    try:
        return read_console_config().read_paths
    except ConfigError:
        return ()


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
        lister: FtpLister | None = None,
        mono: Callable[[], float] = time.monotonic,
        pause_s: float = RECONNECT_PAUSE_S,
    ) -> None:
        self._host, self._run, self._gdb, self._cal = host, run, gdb, calibration
        self._connect, self._mono, self._pause_s = connect, mono, pause_s
        self._lister = lister or FtplibLister(host)
        self.records = OwnRecords(run, record_reader)
        self.policy = Policy(lambda: self._manifests(manifests), read_paths, self.records.stems)
        self._lock = anyio.Lock()
        self._client_cache: VFileClient | None = None
        self.last_put = PutDetail(created=False)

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

    def _client(self) -> VFileClient:
        if self._client_cache is None:
            self._client_cache = VFileClient(
                self._host,
                timeout=self._cal.param("vfile_timeout_s"),
                max_opens=int(self._cal.param("vfile_opens")),
                connect=self._connect,
                pause_s=self._pause_s,
                on_bug=self._bug,
            )
        return self._client_cache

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
        """Only called where nothing was changed (post-write catchers make an Unknown instead). A ``?`` that was
        answered with something other than ``W00`` is a REFUSED (W0): nothing but ``?`` was sent."""
        self.close()
        if isinstance(exc, StatusNotClean):
            return Refused(Reason.GDB_UNAVAILABLE, SELECTED_TEXT)
        return FilesFailed(f"{what}: {type(exc).__name__}: {exc}")

    async def _running_names(self, what: str) -> list[str]:
        """The names of the console's running processes; a process list that cannot be read is a REFUSED."""
        try:
            return [p.name for p in await self._gdb.processes()]
        except (OSError, RuntimeError, NotImplementedError, TimeoutError) as exc:
            LOG.warning("%s: process list unavailable: %s", what, exc)
            raise Refused(Reason.BAD_ARGUMENT, f"{what} refused: cannot tell what is running (the console's process list cannot be read)") from exc

    # ---- exists --------------------------------------------------------------------------
    async def exists(self, path: str) -> bool:
        """Stat ``path`` (never a failed open). Allowed on readable paths and any screenshot-directory name."""
        canon = self._canon(path)
        await self.records.refresh()
        if not self.policy.can_stat(canon):
            raise self._deny(canon, "exists")
        return await self._thread(self._exists_sync, canon)

    def _exists_sync(self, canon: str) -> bool:
        try:
            return self._client().stat(canon).exists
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
        return await self._thread(self._get_sync, canon)

    def _too_large(self, canon: str, meter: Meter) -> Refused:
        return Refused(
            Reason.BAD_ARGUMENT,
            f"{canon} is larger than the transfer cap of {meter.cap} bytes "
            f"(30 s x {self._cal.param('vfile_throughput_bps'):g} B/s); bulk files go over ftpd",
        )

    def _get_sync(self, canon: str) -> bytes:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                # The stat size may refuse early, never allow: the cap is still enforced while reading.
                found = client.stat(canon)
                if found.exists and found.size > meter.cap:
                    raise self._too_large(canon, meter)
                return client.read_file(canon, meter)
        except TooLarge:
            self.close()
            raise self._too_large(canon, meter) from None
        except TimedOut:
            self.close()
            raise FilesFailed(f"get of {canon} passed the 30 s transfer limit", Reason.DEADLINE) from None
        except VFileError as exc:
            if exc.op == "open" and exc.errno == ERRNO_ENOENT:
                raise FileNotFoundError(canon) from None
            if exc.op == "open" and exc.errno == ERRNO_EISDIR:
                raise FilesFailed(f"{canon} is a directory") from None
            raise self._transport_failed("get", exc) from exc
        except _TRANSPORT as exc:
            raise self._transport_failed("get", exc) from exc

    # ---- ranged read and stat size (the save copy, PLAN 5.6) ----------------------------------
    async def stat_size(self, path: str) -> int | None:
        """The vFile ``stat`` size of ``path`` (advisory, never an allowance); None when it does not exist."""
        canon = self._canon(path)
        await self.records.refresh()
        if not self.policy.can_stat_size(canon):
            raise self._deny(canon, "stat")
        return await self._thread(self._stat_size_sync, canon)

    def _stat_size_sync(self, canon: str) -> int | None:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                found = client.stat(canon)
        except TimedOut:
            self.close()
            raise FilesFailed("stat passed the 30 s transfer limit", Reason.DEADLINE) from None
        except (*_TRANSPORT, VFileError) as exc:
            raise self._transport_failed("stat", exc) from exc
        if not found.exists:
            return None
        if found.is_dir:
            raise FilesFailed(f"{canon} is a directory")
        return found.size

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
        return await self._thread(self._read_chunk_sync, canon, offset, count)

    def _read_chunk_sync(self, canon: str, offset: int, count: int) -> bytes:
        meter = self._meter()
        try:
            with self._metered(meter) as client:
                fd = client.open(canon, O_RDONLY)
                try:
                    out = bytearray()
                    while len(out) < count:
                        piece = client.pread(fd, min(READ_CHUNK, count - len(out)), offset + len(out))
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
            await self._check_saves(canon)
            cap = self.cap_bytes
            if 2 * len(data) > cap:
                raise Refused(
                    Reason.BAD_ARGUMENT,
                    f"{len(data)} bytes is too big for one transfer: a put moves its bytes twice (write and read-back) "
                    f"and the cap is {cap} bytes (30 s x {self._cal.param('vfile_throughput_bps'):g} B/s), "
                    f"so the largest put is {cap // 2} bytes; bulk files go over ftpd",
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
            self.last_put = PutDetail(state.created, state.backup, state.backup_sha1, state.moved)
            self._run.record({
                "event": "put", "path": canon, "outcome": state.outcome, "size": len(data), "sha1": sha1(data),
                "readback_sha1": state.readback_sha1, "backup": state.backup, "backup_sha1": state.backup_sha1,
                "created": state.created,
            })  # fmt: skip

    async def _check_saves(self, canon: str) -> None:
        """A save file is never written while its app runs; an app whose state we cannot read counts as running.

        A save file is a ``.sav`` or anything under a manifest's ``saves`` path. Process names are at most 8
        characters, so the manifest name is cut to 8 and compared (case-folded) with each running name cut the same way.
        """
        owners = self.policy.save_owners(canon)
        if not owners:
            return
        running = {name.casefold()[:OSDATA_NAME_CHARS] for name in await self._running_names("save-file put")}
        for manifest in owners:
            if manifest.process_name.casefold()[:OSDATA_NAME_CHARS] in running:
                raise Refused(
                    Reason.BAD_ARGUMENT, f"save-file put refused: {manifest.name} ({manifest.process_name}) is running"
                )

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
        if before.is_dir:
            raise FilesFailed(f"{canon} is a directory")
        old: bytes | None = None
        if before.exists:
            if before.size > meter.cap:  # the stat size may refuse early, never allow
                raise Refused(Reason.BAD_ARGUMENT, f"{canon} is too big to back up within the {meter.cap}-byte transfer cap")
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
        got_sha = self._read_back(client, canon, data, meter, state)
        state.readback_sha1 = got_sha
        if got_sha != sha1(data):
            self._undo(client, canon, old, meter, state, got_sha)
            state.outcome = "mismatch_restored" if old is not None else "mismatch_removed"
            raise FilesFailed(
                f"read-back of {canon} did not match (SHA-1 {got_sha} != {sha1(data)}); "
                + ("the previous content was restored" if old is not None else "the new file was removed")
            )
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
        state.backup, state.backup_sha1 = str(saved), digest
        return old

    def _write_checked(
        self, client: VFileClient, canon: str, data: bytes, meter: Meter, state: _PutState, what: str
    ) -> None:
        opened = []
        try:
            client.write_file(canon, data, meter, lambda: opened.append(True))
        except (*_STOPPED, *_TRANSPORT, VFileError) as exc:
            self.close()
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

    def _read_back(self, client: VFileClient, canon: str, data: bytes, meter: Meter, state: _PutState) -> str:
        try:
            return sha1(client.read_file(canon, meter, limit=len(data) + 1))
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
            if sha1(client.read_file(canon, meter, limit=len(old) + 1)) != sha1(old):
                raise Unknown(Reason.INTERNAL, f"restoring {canon} did not verify; {state.recovery()}")
        except Unknown:
            raise
        except (*_STOPPED, FilesFailed, *_TRANSPORT, VFileError) as exc:
            self.close()
            raise Unknown(
                Reason.INTERNAL,
                f"{canon} mismatched on read-back (got SHA-1 {bad_sha}) and the clean-up failed "
                f"({type(exc).__name__}: {exc}); {state.recovery()}",
            ) from exc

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

    # ---- ls ----------------------------------------------------------------------------------
    async def ls(self, path: str) -> Listing:
        """List a directory over ftpd; refused unless ftpd is the running app.

        Names are cleaned; ``.truncated`` and ``.seen`` on the result say whether the entry cap cut the listing.
        """
        canon = self._canon(path, directory=True)
        if not self.policy.can_list(canon):
            raise self._deny(canon, "ls")
        running = {name.casefold() for name in await self._running_names("ls")}
        if FTPD_PROCESS not in running:
            raise Refused(Reason.BAD_ARGUMENT, "ls needs ftpd to be the running app (vFile has no listing); start ftpd")
        remote = "/" + canon[len("sdmc:/"):]
        try:
            raw = await anyio.to_thread.run_sync(self._lister.list_dir, remote)
        except (OSError, *FTP_ERRORS) as exc:
            raise FilesFailed(f"ftpd listing failed: {type(exc).__name__}: {exc}") from exc
        return clean_names(raw, truncated=getattr(raw, "truncated", False), seen=getattr(raw, "seen", None))
