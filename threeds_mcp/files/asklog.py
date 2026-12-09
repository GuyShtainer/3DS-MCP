"""The ask log (SDL-N9): which ``rec-`` recordings this server asked an app to write, across server sessions.

One append-only JSONL file, ``probe-asks.jsonl``, beside the run folders (in the runs root). Two kinds of line:

* ``{"event": "asked", "proc8", "session", "seq", "canon", "run", "time"}`` before a ``record`` request goes out;
* ``{"event": "removed", ...}`` (same fields) after the recording was deleted from the card.

An entry is OPEN when its last line is ``asked``. Only an open entry lets ``n3ds_probe_record_get`` fetch (and then delete) a
recording of an older server session; the transcript fence of the current run stays the only proof for every other kind.

Fail closed: a missing file means nothing is open; a file that cannot be read, or has a torn or unparsable line, means
:meth:`AskLog.find_open` returns no entry and says why (never an open answer from a damaged log). Past ``MAX_BYTES`` an append
first rewrites the log without its closed entries (atomic replace); a damaged log is never rewritten.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ASK_LOG = "probe-asks.jsonl"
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
    event = data["event"]
    if event not in ("asked", "removed"):
        raise ValueError(f"unknown event {event!r}")
    entry = AskEntry(str(data["proc8"]), int(data["session"]), int(data["seq"]), str(data["canon"]))
    if isinstance(data["session"], bool) or isinstance(data["seq"], bool):
        raise ValueError("session and seq are numbers")
    return event, entry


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
            except (ValueError, KeyError, TypeError) as exc:
                raise AskLogProblem(f"{ASK_LOG} line {number} cannot be parsed") from exc
            key = (entry.proc8, entry.session, entry.seq, entry.canon)
            if event == "asked":
                state[key] = line
            else:
                state.pop(key, None)
        return state

    def find_open(self, entry: AskEntry) -> tuple[AskEntry | None, str]:
        """(the entry, "") when its last line is ``asked``; (None, why) otherwise, ``why`` naming a damaged log or a plain "not in the log"."""
        with self._lock:
            try:
                state = self._open_entries(self._path())
            except AskLogProblem as exc:
                return None, f"the ask log cannot be trusted: {exc}"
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
        with self._lock:
            path = self._path()
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                size = 0
            if size > MAX_BYTES:
                self._compact(path)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)

    def _compact(self, path: Path) -> None:
        """Rewrite the log with its open entries only (atomic replace). A damaged log raises and is left as it is."""
        keep = self._open_entries(path)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, "".join(line + "\n" for line in keep.values()).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
