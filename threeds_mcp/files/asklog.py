"""The ask log (SDL-N9): which ``rec-`` recordings this server asked an app to write, across server sessions.

One append-only JSONL file, ``probe-asks.jsonl``, beside the run folders (in the runs root). Two kinds of line:

* ``{"event": "asked", "proc8", "session", "seq", "canon", "run", "time"}`` before a ``record`` request goes out;
* ``{"event": "removed", ...}`` (same fields) after the recording was deleted from the card.

An entry is OPEN when its last line is ``asked``. Only an open entry lets ``n3ds_probe_record_get`` fetch (and then delete) a
recording of an older server session; the transcript fence of the current run stays the only proof for every other kind.

Fail closed: a missing file means nothing is open; a file that cannot be read, or has a torn or unparsable line, means
:meth:`AskLog.find_open` returns no entry and says why (never an open answer from a damaged log). A damaged log is never
repaired or rewritten: the read that finds it moves it aside (``probe-asks.jsonl.bad-<utc>``, same folder, mode 0600) and the
next write starts a fresh log, so the feature recovers; the entries lost that way only ever cause a refusal.

Past ``MAX_BYTES`` an append first rewrites the log (atomic replace) without its closed entries and without open entries older
than ``MAX_OPEN_DAYS`` or beyond the newest ``MAX_OPEN`` (dropping an open entry only makes a later fetch refuse). Every read,
append and rewrite holds an ``flock`` on ``probe-asks.lock`` beside the log, so two server processes never interleave; the
rewrite goes through a uniquely named temp file, fsynced, then renamed, then the folder is fsynced.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ASK_LOG = "probe-asks.jsonl"
LOCK_NAME = "probe-asks.lock"
MAX_OPEN = 2000  # a rewrite keeps at most this many open entries (the newest)
MAX_OPEN_DAYS = 30  # and drops open entries asked longer ago than this
MAX_BYTES = 1 << 20  # past this, a write first drops the closed entries
MAX_READ_BYTES = 8 << 20  # a log this big is not read at all (fails closed)
_REC = re.compile(r"rec-([0-9a-f]{8})-([0-9a-f]{8})\.bin")
_PROC8 = re.compile(r"[0-9A-Za-z_-]{1,8}")


@dataclass(frozen=True)
class AskEntry:
    """One asked recording: ``canon`` is its path on the card (the proof object the files layer takes)."""

    proc8: str
    session: int
    seq: int
    canon: str


class AskLogProblem(Exception):
    """The log cannot be trusted (unreadable, torn or unparsable); the text says why."""


def rec_fields(canon: str) -> AskEntry | None:
    """The entry a ``rec-<session>-<seq>.bin`` path in ``<root>/<proc8>/`` names, else None."""
    head, _, name = canon.rpartition("/")
    found = _REC.fullmatch(name)
    proc8 = head.rpartition("/")[2]
    if found is None or not _PROC8.fullmatch(proc8):
        return None
    return AskEntry(proc8, int(found.group(1), 16), int(found.group(2), 16), canon)


def _parse(line: str) -> tuple[str, AskEntry]:
    data = json.loads(line)
    if type(data) is not dict:
        raise ValueError("a line is an object")
    event = data["event"]
    if event not in ("asked", "removed"):
        raise ValueError(f"unknown event {event!r}")
    proc8, canon, session, seq = data["proc8"], data["canon"], data["session"], data["seq"]
    if type(proc8) is not str or type(canon) is not str or type(session) is not int or type(seq) is not int:
        raise ValueError("proc8 and canon are text, session and seq are whole numbers")
    return event, AskEntry(proc8, session, seq, canon)


_BAD = (ValueError, KeyError, TypeError, OverflowError, RecursionError)  # every way a garbled line can fail to parse


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte (``os.write`` may write less); a write that makes no progress raises."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("a write to the ask log made no progress")
        view = view[written:]


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class AskLog:
    """The persisted ask log. ``root`` gives the runs root (None while there is no folder to keep it in)."""

    def __init__(self, root: Callable[[], Path | None], *, now: Callable[[], datetime] | None = None) -> None:
        self._root = root
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    def _path(self) -> Path:
        base = self._root()
        if base is None:
            raise AskLogProblem("there is no runs folder to keep the ask log in")
        return base / ASK_LOG

    @contextmanager
    def _held(self) -> Iterator[Path]:
        """The log's path, with this process's thread lock and the cross-process ``flock`` held."""
        with self._lock:
            path = self._path()
            fd = os.open(path.with_name(LOCK_NAME), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield path
            finally:
                os.close(fd)  # closing drops the flock

    def _read_lines(self, path: Path) -> list[str]:
        """The log's lines; ``[]`` when the file is absent; ``AskLogProblem`` when it is unreadable or its last line is torn."""
        try:
            size = path.stat().st_size
            if size > MAX_READ_BYTES:
                raise AskLogProblem(f"{ASK_LOG} is {size} bytes, more than is read")
            raw = path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise AskLogProblem(f"{ASK_LOG} cannot be read ({type(exc).__name__})") from exc
        if raw and not raw.endswith(b"\n"):
            raise AskLogProblem(f"{ASK_LOG} ends in a torn line")
        try:
            return raw.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise AskLogProblem(f"{ASK_LOG} is not text") from exc

    def _open_entries(self, path: Path) -> dict[tuple[str, int, int, str], str]:
        """Open entries, key -> last ``asked`` line text; ``AskLogProblem`` for any unparsable line."""
        state: dict[tuple[str, int, int, str], str] = {}
        for number, line in enumerate(self._read_lines(path), 1):
            try:
                event, entry = _parse(line)
            except _BAD as exc:
                raise AskLogProblem(f"{ASK_LOG} line {number} cannot be parsed") from exc
            key = (entry.proc8, entry.session, entry.seq, entry.canon)
            if event == "asked":
                state[key] = line
            else:
                state.pop(key, None)
        return state

    def _set_aside(self, path: Path) -> str:
        """Move a damaged log to ``probe-asks.jsonl.bad-<utc>`` (same folder, 0600); the sentence says what happened. Lock held."""
        stamp = self._now().strftime("%Y%m%dT%H%M%SZ")
        for n in range(100):
            aside = path.with_name(f"{ASK_LOG}.bad-{stamp}" + (f"-{n}" if n else ""))
            if not os.path.lexists(aside):
                break
        else:
            return "it could not be set aside (too many set-aside logs)"
        try:
            os.rename(path, aside)
            try:
                os.chmod(aside, 0o600)
            except OSError:
                pass
            _fsync_dir(path.parent)
        except OSError as exc:
            return f"it could not be set aside ({type(exc).__name__})"
        return (
            f"the damaged log was set aside as {aside.name} and a fresh one starts with the next ask; "
            "recordings asked for before now cannot be fetched across sessions"
        )

    def find_open(self, entry: AskEntry) -> tuple[AskEntry | None, str]:
        """(the entry, "") when its last line is ``asked``; (None, why) otherwise, ``why`` naming a damaged log or a plain "not in the log".

        A damaged log is refused for this read and moved aside, so the next ``asked`` starts a fresh one."""
        try:
            with self._held() as path:
                try:
                    state = self._open_entries(path)
                except AskLogProblem as exc:
                    return None, f"the ask log cannot be trusted: {exc}; {self._set_aside(path)}"
        except AskLogProblem as exc:
            return None, f"the ask log cannot be trusted: {exc}"
        except OSError as exc:
            return None, f"the ask log cannot be trusted: its lock cannot be taken ({type(exc).__name__})"
        if (entry.proc8, entry.session, entry.seq, entry.canon) in state:
            return entry, ""
        return None, "it is not an open entry of the ask log (never asked for, or already fetched)"

    def asked(self, canon: str, run: str) -> None:
        """Append the ``asked`` line for the ``rec-`` path ``canon``. Raises (``AskLogProblem``/``OSError``) when it cannot be written."""
        self._append("asked", canon, run)

    def removed(self, canon: str, run: str) -> None:
        """Append the ``removed`` line for ``canon`` (closes the entry). Raises when it cannot be written."""
        self._append("removed", canon, run)

    def _append(self, event: str, canon: str, run: str) -> None:
        entry = rec_fields(canon)
        if entry is None:
            raise ValueError(f"{canon!r} is not a rec- path")
        line = json.dumps(
            {"event": event, "proc8": entry.proc8, "session": entry.session, "seq": entry.seq, "canon": canon, "run": run,
             "time": self._now().strftime("%Y-%m-%dT%H:%M:%SZ")},
            sort_keys=True,
        ) + "\n"  # fmt: skip
        with self._held() as path:
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                size = 0
            if size and not self._ends_whole(path):
                self._set_aside(path)  # a torn tail: a new line glued on would damage the log for good
            elif size > MAX_BYTES:
                try:
                    self._compact(path)
                except AskLogProblem:
                    self._set_aside(path)  # a damaged log is never rewritten, only moved aside
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                _write_all(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)

    @staticmethod
    def _ends_whole(path: Path) -> bool:
        try:
            with open(path, "rb") as handle:
                handle.seek(-1, os.SEEK_END)
                return handle.read(1) == b"\n"
        except OSError:
            return False

    def _too_old(self, line: str) -> bool:
        try:
            asked = datetime.strptime(json.loads(line)["time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except _BAD:
            return True  # no readable time: it cannot be aged, so it goes (only a refusal follows)
        return (self._now() - asked).days > MAX_OPEN_DAYS

    def _compact(self, path: Path) -> None:
        """Rewrite the log with its open entries only, the newest ``MAX_OPEN`` not older than ``MAX_OPEN_DAYS`` (unique temp file,
        fsync, atomic replace, fsync of the folder). A damaged log raises ``AskLogProblem`` and is left as it is. Lock held."""
        keep = [line for line in self._open_entries(path).values() if not self._too_old(line)][-MAX_OPEN:]
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=ASK_LOG + ".", suffix=".tmp")  # mode 0600
        try:
            try:
                _write_all(fd, "".join(line + "\n" for line in keep).encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _fsync_dir(path.parent)
