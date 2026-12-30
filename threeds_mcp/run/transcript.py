"""The run folder and its transcript (PLAN 3.9, docs/phase1/TRANSCRIPT.md).

``RunStore`` implements ``RunFacade`` plus ``records()``. The transcript is the evidence of what the server did to
the console, so a line is never lost silently and never forged into a right:

* every line is flushed and ``os.fsync``-ed before ``record()`` returns; a failed write raises ``RecordError`` and
  BREAKS the store (the partial line is cut off again, every later ``record()`` raises until a new run);
* every line carries ``_seq``, ``_prev`` (the previous line's MAC) and ``_hmac`` (HMAC-SHA256 under a per-run key
  held in memory only), so a deleted, reordered, edited or cut-off line shows in ``integrity()`` and ``records()``
  refuses to answer from a broken transcript (``TranscriptBroken``);
* a run is owned by a kernel ``flock`` on ``runs/.open.json`` held while the run is open: no pid reuse, no stale
  state, and a second store (another process, or this one) is refused;
* an UNKNOWN call is counted in a persisted ledger (``unknowns.py``) so it cannot be laundered by ending the run.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp import __version__
from threeds_mcp.config import state_dir as default_state_dir
from threeds_mcp.run import redact
from threeds_mcp.run.redact import MAX_LINE_BYTES, RESERVED, canonical  # noqa: F401 - MAX_LINE_BYTES is re-exported
from threeds_mcp.run.unknowns import LedgerError, UnknownLedger
from threeds_mcp.server.facade import ClockFacade, RunInfo, Verdict
from threeds_mcp.server.latchfiles import LAST_LATCH_FILE, new_serial, read_last_latch, write_last_latch
from threeds_mcp.server.latchlog import HistoryUnreadable, read_history

SCHEMA = "v1"
LABEL_MAX = 40
NORUN_FILE = "_norun.jsonl"
NORUN_MAX_BYTES = 1024 * 1024  # over it the newest half is kept
OPEN_MARKER = ".open.json"
TRANSCRIPT = "transcript.jsonl"
VERDICTS = ("PASS", "FAIL", "UNPROVEN")
JOB_END_EVENT = "job_end"  # the line a background job writes at its end; a FAILED one refuses PASS
FOLDER_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9][a-z0-9-]*")
RUN_TOOLS = frozenset({"n3ds_run_start", "n3ds_run_end"})  # these never count as a console call
MAX_PID = 2**31 - 1


class RunError(Exception):
    """Base of the run folder's errors."""


class RunRefused(RunError):
    """A run operation was refused (nothing changed): bad label, a run already open, PASS not allowed.

    ``code`` is a short fixed word the tools map to a reason.
    """

    def __init__(self, code: str, text: str) -> None:
        super().__init__(f"{code}: {text}")
        self.code = code
        self.text = text


class RecordError(RunError):
    """A transcript line could not be written and made durable (disk full, I/O error, no folder, file replaced).

    ``RunStore.record`` raises it instead of dropping the line quietly; the caller (the gate's wiring)
    must treat it as a latch reason, because the evidence of a console call is now missing.
    """


class TranscriptBroken(RunError):
    """The open run's transcript has a missing, reordered or cut-off line (or was replaced).

    ``RunStore.records`` raises it so a reader (lane F) treats NOTHING as its own on a transcript it cannot trust.
    """


def sanitise_label(label: str) -> str:
    """Return ``label`` reduced to ``[a-z0-9-]``, at most ``LABEL_MAX`` characters.

    Raises ``RunRefused('bad_label')`` when nothing is left (so ``"../.."`` and ``""`` are refused).
    """
    text = re.sub(r"[^a-z0-9-]+", "-", str(label).lower()).strip("-")[:LABEL_MAX].strip("-")
    if not text:
        raise RunRefused("bad_label", "the label has no letters, digits or '-' left after cleaning")
    return text


def _utc(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fsync_dir(path: Path | str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_pid(value: object) -> int | None:
    """A pid from untrusted marker text, or None (bools, huge, negative, non-numbers are all None)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_PID:
        return None
    return value


class _Sink:
    """One append-only JSONL file with its own sequence counter, signing key and chain head."""

    def __init__(self, path: Path, cap_bytes: int | None = None) -> None:
        self.path = path
        self.key = secrets.token_bytes(32)
        self.seq = 0
        self.head_mac = ""
        self.fd: int | None = None
        self.broken = ""  # why this sink refuses every write, else ""
        self._cap = cap_bytes

    def open(self) -> None:
        self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.fchmod(self.fd, 0o600)

    def close(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = None

    def sign(self, body: dict[str, Any]) -> tuple[str, str]:
        """Return ``(line, mac)``: ``body`` plus ``_hmac`` over its canonical form (no newline)."""
        mac = hmac.new(self.key, canonical(body).encode("ascii"), hashlib.sha256).hexdigest()
        return canonical({**body, "_hmac": mac}), mac

    def check_identity(self) -> None:
        """Raise ``RecordError`` unless the open fd is still the file at ``path`` (not deleted, replaced or relinked)."""
        if self.fd is None:
            return  # nothing opened, nothing to compare (a reader that never wrote)
        try:
            held = os.fstat(self.fd)
            named = os.lstat(self.path)
        except OSError as exc:
            raise RecordError(f"{self.path.name} is gone or unreadable: {exc}") from exc
        if held.st_nlink <= 0 or stat.S_ISLNK(named.st_mode) or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
            raise RecordError(f"{self.path.name} was deleted or replaced while the run was open")

    def write(self, line: str) -> None:
        """Write one line and make it durable. Raises ``RecordError``; on a failed write the sink is broken."""
        if self.broken:
            raise RecordError(self.broken)
        if self.fd is None:
            try:
                self.open()
            except OSError as exc:
                raise RecordError(f"cannot open {self.path.name}: {exc}") from exc
        self.check_identity()
        data = (line + "\n").encode("ascii")
        if self._cap is not None:
            self._trim(len(data))
        assert self.fd is not None  # noqa: S101 - opened above
        try:
            before = os.fstat(self.fd).st_size
            view = memoryview(data)
            while view:
                view = view[os.write(self.fd, view) :]
            os.fsync(self.fd)
        except OSError as exc:
            self.broken = f"cannot write {self.path.name}: {exc}; the transcript is closed until a new run"
            with contextlib.suppress(OSError):
                os.ftruncate(self.fd, before)  # take the half-written line out again
            raise RecordError(self.broken) from exc

    def _trim(self, incoming: int) -> None:
        """For the capped ``_norun`` log: when it would pass the cap keep the newest half of the lines."""
        assert self.fd is not None  # noqa: S101
        try:
            size = os.fstat(self.fd).st_size
            if size + incoming <= (self._cap or 0):
                return
            with open(self.path, "rb") as handle:
                raw = handle.read()
            tail = raw[len(raw) // 2 :]
            tail = tail[tail.find(b"\n") + 1 :]
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, tail)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
            self.close()
            self.open()
        except OSError as exc:
            raise RecordError(f"cannot trim {self.path.name}: {exc}") from exc


@dataclass
class _Scan:
    """What a read of the transcript file found."""

    good: list[dict[str, Any]] = field(default_factory=list)
    rejected: int = 0
    gaps: list[int] = field(default_factory=list)
    chain_ok: bool = True
    truncated: bool = False
    problem: str = ""

    @property
    def broken(self) -> bool:
        return bool(self.problem or self.gaps or not self.chain_ok or self.truncated)


class RunStore:
    """The real ``RunFacade``: run folders, the transcript, ``records()``.

    ``state_dir`` is where ``runs/`` and ``unknown-pending.json`` live; ``clock`` supplies wall time. ``inflight`` is
    REQUIRED: it returns how many console calls are running now (the gate's count); PASS is refused while it is above
    zero or fails. ``calibration_digest`` and ``luma_version`` are called when a run starts (header) and per line.
    ``pid`` is written into the marker for information only (ownership is the lock, not the pid).
    """

    def __init__(
        self,
        state_dir: Path | None,
        clock: ClockFacade,
        *,
        inflight: Callable[[], int],
        calibration_digest: Callable[[], str] = lambda: "",
        luma_version: Callable[[], str] = lambda: "",
        server_version: str = __version__,
        pid: int | None = None,
    ) -> None:
        if not callable(inflight):
            raise ValueError("inflight must be a callable returning the number of console calls in flight")
        if pid is not None and _safe_pid(pid) is None:
            raise ValueError(f"pid {pid!r} must be a positive integer")
        base = Path(state_dir) if state_dir is not None else default_state_dir()
        self._root = base / "runs"
        self._base = base  # the console's state folder: its latch history lives here
        self._history_at_start: int | None = None  # its lines when the run started; None: unreadable then
        self._last_latch_at_start: str | None = None  # the serial in last-latch.json then; None: unreadable then
        self._clock = clock
        self._inflight = inflight
        self._digest = calibration_digest
        self._luma = luma_version
        self._server_version = server_version
        self._pid = os.getpid() if pid is None else pid
        self._ledger = UnknownLedger(base)
        self._scrubber = redact.Scrubber()
        self._lock = threading.RLock()
        self._info: RunInfo | None = None
        self._sink: _Sink | None = None
        self._norun: _Sink | None = None
        self._owner_fd: int | None = None  # the flock on the marker, held while a run is open
        self._calls = 0
        self._console_calls = 0
        self._classes: dict[str, int] = {}
        self._failed_jobs = 0
        self._unknown = 0
        self._latch_history: list[dict[str, Any]] = []
        self._last_latch = ""
        self._first_latch = ""
        self.write_failures = 0

    # ---- facade ---------------------------------------------------------------------------
    @property
    def runs_root(self) -> Path:
        """The folder holding the run folders (``<state dir>/runs``)."""
        return self._root

    def current(self) -> RunInfo | None:
        """The open run, or None."""
        with self._lock:
            return self._info

    def unknown_pending(self) -> str:
        """Empty when no unresolved UNKNOWN is on record, else the sentence PASS is refused with."""
        pending = self._ledger.state()
        return pending.describe() if pending.blocks else ""

    def note_latch(self, reason: str) -> None:
        """Tell the open run that a latch was set (the gate calls this from its latch path); PASS is then refused.

        With no run open there is nothing to mark: a later run starts clean, and a latch still set blocks PASS live.
        """
        with self._lock:
            if self._info is not None and not self._first_latch:
                self._first_latch = str(reason)[:200] or "latch"

    def start(self, label: str, *, owner: str = "", gid: str | None = None) -> RunInfo:
        """Open ``runs/<UTC stamp>-<label>/`` and write the header line.

        ``owner`` tags the run (PLAN phase 4 5.8): ``""`` is a plain run (``n3ds_run_start``), ``"recipe"`` a recipe's
        run. Only an ``end`` with the same owner may close it. The tag lives in memory with the open run and is
        reported by ``current().owner``; it is not written into the (signed) transcript. ``gid`` is a group run's id (MULTI-CONSOLE 3.1):
        the header line carries it, so every member's transcript says which group it belongs to.

        Refused (``RunRefused``) when a run is open in this store (no implicit end), when another live store
        (another process, or another store in this one) owns an open run, or when the label is empty after cleaning.
        A run left open by a dead owner is first ended UNPROVEN (see ``_recover``).
        """
        with self._lock:
            clean = sanitise_label(label)
            if self._info is not None:
                raise RunRefused("run_open", f"run {self._info.label} is already open; end it first")
            if self._norun is not None and self._norun.broken:
                self._norun.close()
                self._norun = None  # a new run starts with a fresh side log
            folder: Path | None = None
            try:
                self._make_root()
                self._acquire()
                self._recover()
                now = self._clock.wall()
                folder = self._make_folder(now, clean)
                sink = _Sink(folder / TRANSCRIPT)
                self._sink = sink
                sink.open()
                _fsync_dir(folder)
                self._write_marker(folder, now)
                self._info = RunInfo(str(folder), clean, _utc(now), owner=str(owner))
                self._calls, self._console_calls, self._classes, self._unknown = 0, 0, {}, 0
                self._failed_jobs = 0
                self._latch_history, self._last_latch, self._first_latch = [], "", ""
                self._history_at_start = self._history_lines()
                self._last_latch_at_start = self._open_last_latch()
                self._emit(sink, {
                    "event": "header", "schema": SCHEMA, "server_version": self._server_version,
                    "started_utc": self._info.started_utc, "label": clean, "pid": self._pid,
                    "calibration_digest": self._digest(), "luma_version": self._luma(),
                    **({"gid": gid} if gid else {}),
                })  # fmt: skip
            except OSError as exc:
                self._abandon()
                raise RecordError(f"cannot start the run folder: {exc}") from exc
            except RunError:
                self._abandon()
                raise
            return self._info

    def end(self, verdict: Verdict, note: str = "", *, latched: str | None = None, owner: str = "") -> RunInfo:
        """Write the end line (with its summary) and close the run. The summary's ``latch_events`` is the number of lines the
        console's latch history grew by during the run, -1 when that is not known.

        ``owner`` must equal the open run's owner tag (``""`` for a plain run); otherwise ``RunRefused("recipe_owned")``
        and nothing changes (a plain caller cannot close a recipe's run, and a recipe cannot close a plain one).

        PASS is refused when ``latched`` is a reason (the caller passes the live latch), when any latch was seen
        during the run (``note_latch`` or a recorded ``latch``), when the console's latch history grew or cannot be read (a latch
        or a clear by anyone, also one already cleared again), when a call in this run or any earlier one is an
        unresolved UNKNOWN, while the in-flight provider says a call is running (or fails), when the run made no
        console call, and when the transcript is broken. FAIL and UNPROVEN are always allowed.
        """
        with self._lock:
            if verdict not in VERDICTS:
                raise RunRefused("bad_verdict", f"verdict must be one of {', '.join(VERDICTS)}")
            if self._info is None or self._sink is None:
                raise RunRefused("no_run", "no run is open")
            if owner != self._info.owner:
                raise RunRefused("recipe_owned", self._owner_text(owner))
            if verdict == "PASS":
                self._check_pass(latched)
            try:
                running = self._inflight()
                running = -1 if isinstance(running, bool) or not isinstance(running, int) else running
            except Exception:  # noqa: BLE001 - an unreadable count is written as -1: report mode reads it as a latch
                running = -1
            summary = {
                "calls": self._calls, "console_calls": self._console_calls, "classes": dict(self._classes),
                "unknown": self._unknown, "latch_history": list(self._latch_history), "lines": self._sink.seq,
                "first_latch": self._first_latch, "in_flight_at_end": running, "latch_at_end": str(latched or "")[:200],
                "latch_events": self._latch_events(),
            }  # fmt: skip
            try:
                self._emit(self._sink, {"event": "end", "verdict": verdict, "note": str(note), "summary": summary})
            except RecordError:
                self._release(keep_marker=True)  # the next start closes this run (UNPROVEN) once the disk works
                raise
            finished = RunInfo(self._info.folder, self._info.label, self._info.started_utc, verdict, self._info.owner)
            self._abandon()
            return finished

    def record(self, entry: Mapping[str, Any]) -> None:
        """Append one transcript line, flushed and fsynced, then return.

        The caller's keys stay at the top level unchanged; this module adds ``_v``, ``_t``, ``_seq``, ``_prev``,
        ``_hmac`` (and ``_luma`` / ``_truncated`` when needed). A caller entry that carries one of those keys at the
        top level is refused with ``RecordError``. ``args`` / ``params`` are redacted first. With no run open the line
        goes to ``runs/_norun.jsonl`` (a capped log, not evidence).

        An UNKNOWN entry is added to the persisted pending count first, in a run or not.

        Raises ``RecordError`` when the line cannot be made durable. The gate's wiring must latch on it:
        a console call without its line is unrecorded evidence.
        """
        with self._lock:
            reserved = [key for key in RESERVED if key in entry]
            if reserved:
                raise RecordError(f"a transcript entry may not carry the reserved key {reserved[0]}")
            if entry.get("class") == "UNKNOWN":
                self._count_unknown(entry)
            sink = self._sink if self._info is not None and self._sink is not None else self._norun_sink()
            try:
                self._emit(sink, entry, counted=sink is self._sink)
            except RecordError:
                self.write_failures += 1
                raise

    def records(self, event: str) -> list[dict[str, Any]]:
        """Return this run's lines whose ``event`` equals ``event`` and whose HMAC verifies.

        Fails closed: if the file has a gap, a chain break, a cut-off tail, or is no longer the file this store
        opened, ``TranscriptBroken`` is raised and the caller must treat nothing as its own. Extra lines nobody
        signed (appended by another process) are ignored: they grant nothing. Each returned dict has ``_seq`` and no
        ``_hmac``. With no run open the answer is ``[]``; a server restart loses the key, so the old run is closed
        UNPROVEN on the next ``start`` and its lines are not reachable here.
        """
        with self._lock:
            if self._info is None or self._sink is None:
                return []
            scan = self._scan(self._sink)
        if scan.broken:
            raise TranscriptBroken(self._why(scan))
        return [dict(line) for line in scan.good if line.get("event") == event]

    def integrity(self) -> dict[str, Any]:
        """Return ``{"ok", "verified", "rejected", "gaps", "chain_ok", "truncated", "problem"}`` for the open run.

        ``gaps`` lists missing ``_seq`` values up to the last line this store wrote; ``truncated`` is true when the
        file's last valid line is not the one this store wrote last; ``problem`` is set when the file was replaced.
        """
        with self._lock:
            if self._sink is None:
                return {"ok": True, "verified": 0, "rejected": 0, "gaps": [], "chain_ok": True, "truncated": False, "problem": ""}
            scan = self._scan(self._sink)
        return {
            "ok": not scan.rejected and not scan.broken, "verified": len(scan.good), "rejected": scan.rejected,
            "gaps": scan.gaps, "chain_ok": scan.chain_ok, "truncated": scan.truncated, "problem": scan.problem,
        }  # fmt: skip

    # ---- PASS rules -----------------------------------------------------------------------
    @staticmethod
    def _owner_text(owner: str) -> str:
        if owner:
            return "this run is not a recipe's run (it has another owner); end it with n3ds_run_end"
        return "this run belongs to a recipe; use n3ds_recipe_end"

    def pass_refusal(self, latched: str | None) -> str | None:
        """Why ``end("PASS", latched=latched)`` would be refused right now, or None (PLAN 5.9 point 3d, review 2 M5).

        The same rules as ``end``'s, in the same order, under the same lock, with no side effect: nothing is written,
        counted or closed. The text equals the ``RunRefused`` text ``end`` would raise. The owner is not judged (the
        caller is the run's owner). With no run open it says so."""
        refusal = self.pass_refusal_error(latched)
        return refusal.text if refusal is not None else None

    def pass_refusal_error(self, latched: str | None) -> RunRefused | None:
        """Like ``pass_refusal`` but returns the ``RunRefused`` (its ``code`` and ``text``), or None."""
        with self._lock:
            if self._info is None or self._sink is None:
                return RunRefused("no_run", "no run is open")
            try:
                self._check_pass(latched)
            except RunRefused as exc:
                return exc
            return None

    def _check_pass(self, latched: str | None) -> None:
        if latched:
            raise RunRefused("latched", f"PASS refused while the latch is set ({latched})")
        if self._unknown:
            raise RunRefused("unknown_calls", f"PASS refused: {self._unknown} call(s) in this run were UNKNOWN")
        if self._failed_jobs:
            raise RunRefused("job_failed", f"PASS refused: {self._failed_jobs} title install job(s) of this run ended FAILED")
        if self._first_latch:
            raise RunRefused("latched_earlier", f"PASS refused: a latch was set during this run ({self._first_latch})")
        if (events := self._latch_events()) != 0:
            seen = "cannot be read" if events < 0 else f"grew by {events} line(s)"
            raise RunRefused("latched_earlier", f"PASS refused: the console's latch history {seen} during this run")
        if self._last_latch_at_start is None or read_last_latch(self._base) != self._last_latch_at_start:
            raise RunRefused("latched_earlier", "PASS refused: the console's last-latch record changed, or cannot be read, "
                                                "during this run")
        pending = self._ledger.state()
        if pending.blocks:
            raise RunRefused("unknown_pending", pending.describe())
        try:
            running = self._inflight()
            busy = isinstance(running, bool) or not isinstance(running, int) or running > 0
        except Exception:  # noqa: BLE001 - an unreadable in-flight count must refuse PASS, whatever it raised
            busy = True
        if busy:
            raise RunRefused("in_flight", "PASS refused: a console call is still running (or its count is unreadable)")
        if self._console_calls == 0:
            raise RunRefused("no_calls", "PASS refused: no console call in this run")
        if self._sink is not None and self._sink.broken:
            raise RunRefused("broken", "PASS refused: the transcript could not be written")
        scan = self._scan(self._sink) if self._sink is not None else None
        if scan is not None and scan.broken:
            raise RunRefused("broken", f"PASS refused: {self._why(scan)}")

    def _history_lines(self) -> int | None:
        """The number of lines of the console's latch history, None when it cannot be read."""
        try:
            return len(read_history(self._base))
        except HistoryUnreadable:
            return None

    def _open_last_latch(self) -> str | None:
        """The serial of the console's last latch as the run starts. No file yet: one is made with a random serial, so that
        "no file" at the end can only mean a latch whose serial could not be written. A file that cannot be read, or a dead
        link, is replaced the same way. None when it cannot be written."""
        there = os.path.lexists(self._base / LAST_LATCH_FILE)  # before the read: a file that lands after it is a latch's
        seen = read_last_latch(self._base)
        if seen is None:
            try:
                write_last_latch(self._base, new_serial(), only_if_absent=not there)
            except OSError:
                return None
            seen = read_last_latch(self._base)
        return seen

    def _latch_events(self) -> int:
        """Lines added to the latch history since the run started; -1 when not known (unreadable at either end, or shorter).
        Lines are counted and no time is compared: a clock step must not hide one."""
        now = self._history_lines()
        if now is None or self._history_at_start is None or now < self._history_at_start:
            return -1
        return now - self._history_at_start

    # ---- the run folder, the lock, recovery ------------------------------------------------
    def _make_root(self) -> None:
        try:
            self._root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._root.is_symlink():
                raise RecordError(f"{self._root} is a symlink; refusing to follow it")
            try:
                os.mkdir(self._root, 0o700)
            except FileExistsError:
                pass
            fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fchmod(fd, 0o700)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise RecordError(f"cannot create {self._root}: {exc}") from exc

    def _marker_text(self, fd: int) -> dict[str, Any]:
        """The marker's content, parsed defensively (anything wrong gives ``{}``)."""
        try:
            raw = os.pread(fd, 8192, 0).decode("utf-8", "replace")
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _acquire(self) -> None:
        """Take the kernel lock that says "this store owns the open run"; refuse when someone else holds it."""
        marker = self._root / OPEN_MARKER
        for _attempt in range(5):
            fd = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                owner = _safe_pid(self._marker_text(fd).get("pid"))
                os.close(fd)
                who = f"pid {owner}" if owner else "an unknown process"
                raise RunRefused(
                    "run_owned",
                    f"a run is open in another server ({who}); its marker is {marker} and it holds the lock. "
                    "End that server (the lock is released when it exits) and try again.",
                ) from None
            except OSError:
                os.close(fd)
                raise
            try:
                same = os.fstat(fd).st_ino == os.lstat(marker).st_ino
            except OSError:
                same = False
            if same:
                self._owner_fd = fd
                return
            os.close(fd)  # the marker was replaced between open and lock: take the new one
        raise RecordError(f"cannot take the lock on {marker}")

    def _recover(self) -> None:
        """Crash recovery. A leftover marker whose lock we could take means its owner died.

        DECISION: the run it names is ended UNPROVEN with a reason line. Why not refuse: a crash would then block
        every later run until a human edited the state dir, and the crashed run cannot be PASS anyway.
        """
        assert self._owner_fd is not None  # noqa: S101 - _acquire ran
        data = self._marker_text(self._owner_fd)
        name = data.get("folder")
        if isinstance(name, str) and FOLDER_RE.fullmatch(name):
            self._end_stale(name, _safe_pid(data.get("pid")))

    def _end_stale(self, name: str, owner: int | None) -> None:
        try:
            dir_fd = os.open(self._root / name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return  # missing, not a directory, or a symlink: nothing to end
        try:
            try:
                fd = os.open(TRANSCRIPT, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW, dir_fd=dir_fd)
            except OSError:
                return
            try:
                try:  # B5: the fixture's marker is still there, so it ran in the server that died
                    os.stat("net/netfix.json", dir_fd=dir_fd, follow_symlinks=False)
                    fixture = True
                except OSError:
                    fixture = False
                self._end_stale_file(fd, owner, fixture)
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)

    def _end_stale_file(self, fd: int, owner: int | None, fixture: bool = False) -> None:
        raw = b""
        while chunk := os.pread(fd, 1 << 20, len(raw)):
            raw += chunk
        rows = raw.decode("utf-8", "replace").split("\n")
        parsed = []
        for row in rows:
            with contextlib.suppress(ValueError):
                obj = json.loads(row)
                if isinstance(obj, dict):
                    parsed.append(obj)
        if parsed and parsed[-1].get("event") == "end":
            return  # the last valid line is a real end event: already closed
        seq = (parsed[-1]["_seq"] + 1) if parsed and isinstance(parsed[-1].get("_seq"), int) else max(len([r for r in rows if r]), 1)
        who = f"pid {owner}" if owner else "an unknown process"
        end = {
            "event": "end", "verdict": "UNPROVEN", "recovered": True, "note": "", "_v": 1,
            "_t": _utc(self._clock.wall()), "_seq": seq,
            "reason": f"the server ({who}) stopped without ending this run; closed UNPROVEN on the next start",
        }  # fmt: skip
        if fixture:
            end["reason"] += "; network fixture ended with the server"
        if raw and not raw.endswith(b"\n"):
            torn = True  # the owner died mid-line: start on a fresh row, say so
            end["torn_tail"] = True
        else:
            torn = False
        data = (("\n" if torn else "") + canonical(end) + "\n").encode("ascii")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)

    def _make_folder(self, now: float, label: str) -> Path:
        stamp = dt.datetime.fromtimestamp(now, dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        for attempt in range(1, 1000):
            name = f"{stamp}-{label}" if attempt == 1 else f"{stamp}-{label}-{attempt}"
            folder = self._root / name
            try:
                os.mkdir(folder, 0o700)
            except FileExistsError:
                continue
            except OSError as exc:
                raise RecordError(f"cannot create {folder}: {exc}") from exc
            os.chmod(folder, 0o700)
            _fsync_dir(self._root)
            return folder
        raise RecordError("no free run folder name")

    def _write_marker(self, folder: Path, now: float) -> None:
        """Write the owner information into the locked marker (information only; the lock is the ownership)."""
        assert self._owner_fd is not None  # noqa: S101
        text = json.dumps({
            "folder": folder.name, "pid": self._pid, "started_epoch": now, "token": secrets.token_hex(8),
        }).encode("ascii")  # fmt: skip
        os.ftruncate(self._owner_fd, 0)
        os.pwrite(self._owner_fd, text, 0)
        os.fsync(self._owner_fd)
        _fsync_dir(self._root)

    def _release(self, *, keep_marker: bool) -> None:
        if self._sink is not None:
            self._sink.close()
        self._sink, self._info = None, None
        if self._owner_fd is not None:
            if not keep_marker:
                with contextlib.suppress(OSError):
                    os.unlink(self._root / OPEN_MARKER)  # unlinked while locked: a waiter sees the inode change
                    _fsync_dir(self._root)
            with contextlib.suppress(OSError):
                os.close(self._owner_fd)  # closing drops the flock
            self._owner_fd = None

    def _abandon(self) -> None:
        self._release(keep_marker=False)

    # ---- writing --------------------------------------------------------------------------
    def _norun_sink(self) -> _Sink:
        if self._norun is None:
            self._make_root()
            self._norun = _Sink(self._root / NORUN_FILE, cap_bytes=NORUN_MAX_BYTES)
        return self._norun

    def _count_unknown(self, entry: Mapping[str, Any]) -> None:
        run = self._info.label if self._info is not None else ""
        try:
            self._ledger.add(str(entry.get("tool", "")), run, self._clock.wall())
        except LedgerError as exc:
            self.write_failures += 1
            raise RecordError(f"cannot record the UNKNOWN call in the pending list: {exc}") from exc

    def _emit(self, sink: _Sink, entry: Mapping[str, Any], *, counted: bool = True) -> None:
        body = redact.clean(dict(entry), self._scrubber.text)
        for key in redact.REDACTED_TOP_KEYS:
            if key in body:
                body[key] = redact.redact(body[key])
        if "luma" not in body:
            body["_luma"] = self._luma()
        body.update({"_v": 1, "_t": _utc(self._clock.wall()), "_seq": sink.seq, "_prev": sink.head_mac})
        macs: list[str] = []

        def render(candidate: dict[str, Any]) -> str:
            line, mac = sink.sign(candidate)
            macs[:] = [mac]  # fit_line returns the result of its last render call, so this is the returned line's MAC
            return line

        line = redact.fit_line(body, render)
        sink.write(line)  # a failure here raises before seq / head move: no _seq is ever reused
        sink.head_mac = macs[0]
        sink.seq += 1
        if counted:
            self._count(body)

    def _count(self, body: Mapping[str, Any]) -> None:
        cls = body.get("class")
        if isinstance(cls, str):
            self._calls += 1
            self._classes[cls] = self._classes.get(cls, 0) + 1
            if body.get("tool") not in RUN_TOOLS and body.get("console") is not False:
                self._console_calls += 1
            if cls == "UNKNOWN":
                self._unknown += 1
            if cls == "FAILED" and body.get("event") == JOB_END_EVENT:
                self._failed_jobs += 1
        latch = body.get("latch")
        if isinstance(latch, str) and latch:
            if not self._first_latch:
                self._first_latch = latch[:200]
            if latch != self._last_latch:
                self._latch_history.append({"seq": body["_seq"], "latch": latch})
                self._last_latch = latch

    # ---- reading --------------------------------------------------------------------------
    def _scan(self, sink: _Sink) -> _Scan:
        """Read the file and check it against what this store wrote."""
        scan = _Scan()
        try:
            sink.check_identity()
        except RecordError as exc:
            scan.problem = str(exc)
            return scan
        try:
            with open(sink.path, "rb") as handle:
                raw = handle.read()
        except OSError as exc:
            scan.problem = f"{sink.path.name} unreadable: {exc}"
            return scan
        seen: dict[int, str] = {}
        for row in raw.decode("ascii", "replace").split("\n"):
            if not row.strip():
                continue
            checked = self._check_row(sink, row)
            if checked is None or checked[0]["_seq"] in seen:
                scan.rejected += 1
                continue
            obj, mac = checked
            seen[obj["_seq"]] = mac
            scan.good.append(obj)
        scan.gaps = [seq for seq in range(sink.seq) if seq not in seen]
        by_seq = {obj["_seq"]: obj for obj in scan.good}
        for seq, obj in by_seq.items():
            expected = "" if seq == 0 else seen.get(seq - 1)
            if expected is not None and obj.get("_prev") != expected:
                scan.chain_ok = False
        order = [obj["_seq"] for obj in scan.good]
        if order != sorted(order):
            scan.chain_ok = False  # signed lines are all there, but not in the order they were written
        scan.truncated = bool(sink.seq) and (sink.seq - 1 not in seen or seen.get(sink.seq - 1) != sink.head_mac)
        return scan

    @staticmethod
    def _why(scan: _Scan) -> str:
        if scan.problem:
            return scan.problem
        parts = []
        if scan.gaps:
            parts.append(f"missing line(s) {scan.gaps[:8]}")
        if not scan.chain_ok:
            parts.append("a line does not follow the one before it")
        if scan.truncated:
            parts.append("the file ends before the last line this server wrote")
        return "the transcript cannot be trusted: " + "; ".join(parts)

    @staticmethod
    def _check_row(sink: _Sink, row: str) -> tuple[dict[str, Any], str] | None:
        try:
            obj = json.loads(row)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        mac = obj.pop("_hmac", None)
        seq = obj.get("_seq")
        if not isinstance(mac, str) or not isinstance(seq, int) or isinstance(seq, bool):
            return None
        try:
            expected = hmac.new(sink.key, canonical(obj).encode("ascii"), hashlib.sha256).hexdigest()
        except (ValueError, UnicodeEncodeError):
            return None
        return (obj, mac) if hmac.compare_digest(mac, expected) else None
