"""The two on-disk latch records in a console's state folder (PLAN 3.3, R2-B3; MULTI-CONSOLE 2.5 L1 to L3).

* ``latch.json``         guard-owned; the guard writes it, loads it at start, clears it on ``c``.
* ``latch-pending.json`` server-written when the guard is gone; the guard loads it at start. It holds a LIST of reasons (S3): each
  entry has its source id, its group id (if any), its words and its time. An old one-reason file reads as a list of one.

The server READS the first and APPENDS to the second; it never deletes either. Only the guard's ``c`` key (then ``y``) clears them,
and a clear removes only the entries the human was shown (``clear_entries``). Every append and every clear holds one ``flock`` on
``latch.lock`` in the same folder (R2-S2), so the server, the guard and the fan-out's threads never lose a reason. An unreadable
record counts as latched. Server code names the folder of the console it works for on every call (R2-S1): a test fails a call
without it. Lane K owns the record format; the server needs only existence plus a best-effort ``reason``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.config import state_dir, validate_console_id

ONE_CONSOLE_ID = "n1"  # the one console's id until MULTI-CONSOLE's slots land (KIT-PLAN R1.14)
GUARD_LATCH_FILE = "latch.json"
PENDING_LATCH_FILE = "latch-pending.json"


LATCH_LOCK_FILE = "latch.lock"
LOCK_WAIT_S = 10.0  # the longest a writer waits for the kernel lock; past it the write fails (OSError) and the caller falls back to memory
LOCK_STEP_S = 0.005
_TEMP_SEQ = 0


def check_console_id(console_id: str) -> str:
    """Return ``console_id`` when it has the id form (``n1``, ``o3``); raise ``ValueError`` otherwise (a coding error)."""
    try:
        return validate_console_id(console_id)
    except Exception as exc:  # ConfigError: the message never repeats the value
        raise ValueError(str(exc)) from exc


@dataclass(frozen=True)
class Entry:
    """One reason in a pending record (S3)."""

    text: str
    id: str | None = None
    gid: str | None = None
    time: float = 0.0

    def as_json(self) -> dict[str, object]:
        return {"id": self.id, "gid": self.gid, "text": self.text, "time": self.time}


@contextlib.contextmanager
def latch_lock(directory: Path, *, wait_s: float = LOCK_WAIT_S) -> Iterator[None]:
    """Hold the folder's ``latch.lock`` (R2-S2): one kernel ``flock`` per acquisition, so it excludes other processes and other
    threads of this one alike. Raises ``OSError`` (``ETIMEDOUT``) when it is not free within ``wait_s``."""
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LATCH_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OSError(errno.ETIMEDOUT, f"{LATCH_LOCK_FILE} is held too long") from None
                time.sleep(LOCK_STEP_S)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _reason_of(path: Path) -> str | None:
    """Return the reason a record stands for, or None when the file is absent (ENOENT only).

    Any other problem (unreadable directory, symlink, not a file, bad JSON) counts as a latch;
    ``Path.exists()`` is not used because it hides permission errors.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{path.name} unreadable ({errno.errorcode.get(exc.errno or 0, 'error')})"
    if stat.S_ISLNK(mode):
        return f"{path.name} unreadable (a symlink)"
    if not stat.S_ISREG(mode):
        return f"{path.name} unreadable (not a file)"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return f"{path.name} unreadable"
    reason = data.get("reason") if isinstance(data, dict) else None
    return str(reason) if reason else f"{path.name} present"


def read_latch(directory: Path | None = None) -> str | None:
    """Return the reason of the first on-disk latch record found, or None when both are absent. Server code passes the folder of its
    console (R2-S1); ``None`` is n1's folder, for the CLI and the older tests."""
    base = directory or state_dir()
    for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE):
        reason = _reason_of(base / name)
        if reason is not None:
            return reason
    return None


def read_entries(path: Path) -> list[Entry] | None:
    """The entries of a pending record: None when the file is absent, a list of one "unreadable" entry when it cannot be parsed (it
    still latches). An old one-reason file is a list of one."""
    reason = _reason_of(path)
    if reason is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return [Entry(reason)]
    if not isinstance(data, dict):
        return [Entry(reason)]
    raw = data.get("reasons")
    if isinstance(raw, list) and raw:
        found: list[Entry] = []
        for item in raw:
            if not isinstance(item, dict):
                return [Entry(reason)]
            ident, gid, when = item.get("id"), item.get("gid"), item.get("time")
            found.append(Entry(str(item.get("text", "")) or reason, ident if isinstance(ident, str) else None,
                               gid if isinstance(gid, str) else None, float(when) if isinstance(when, (int, float)) and not isinstance(when, bool) else 0.0))
        return found
    wall = data.get("wall")
    return [Entry(reason, None, None, float(wall) if isinstance(wall, (int, float)) and not isinstance(wall, bool) else 0.0)]


def _write_entries(base: Path, entries: list[Entry]) -> Path:
    """Write the pending record atomically: a temp name unique to this writer (pid, thread, count), fsync, rename. The caller holds the lock."""
    global _TEMP_SEQ  # noqa: PLW0603 - a counter so two writes of one thread never share a name
    _TEMP_SEQ += 1
    target = base / PENDING_LATCH_FILE
    temp = base / f"{PENDING_LATCH_FILE}.{os.getpid()}.{threading.get_ident()}.{_TEMP_SEQ}.tmp"
    payload = {"reason": entries[0].text, "reasons": [e.as_json() for e in entries], "pid": os.getpid(), "wall": time.time()}
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    return target


def write_pending(reason: str, directory: Path | None = None, *, console_id: str = ONE_CONSOLE_ID, gid: str | None = None) -> Path:
    """Append ``reason`` to ``latch-pending.json`` under ``latch.lock`` (S3, R2-S2): it no longer keeps only the first. ``console_id`` is
    the entry's source id and ``gid`` its group. A record that exists and cannot be read is left alone (it latches already)."""
    check_console_id(console_id)
    base = directory or state_dir()
    base.mkdir(parents=True, exist_ok=True)
    target = base / PENDING_LATCH_FILE
    with latch_lock(base):
        if _reason_of(target) is not None and not _parses(target):
            return target  # an unreadable record stays as it is: a human looks at it
        entries = read_entries(target) or []
        new = Entry(reason, console_id, gid, time.time())
        if any((e.text, e.id, e.gid) == (new.text, new.id, new.gid) for e in entries):
            return target  # the same reason again adds nothing
        return _write_entries(base, [*entries, new])


def _parses(path: Path) -> bool:
    try:
        return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except (OSError, ValueError, RecursionError):
        return False


def clear_entries(directory: Path, shown: list[Entry]) -> bool:
    """Clear what a human was shown (R2-S2, S3): under ``latch.lock``, rewrite ``latch-pending.json`` without the entries in ``shown`` and
    delete it only when nothing is left, so a reason added after the list was shown survives. """
    target = directory / PENDING_LATCH_FILE
    with latch_lock(directory):
        entries = read_entries(target)
        if entries is None:
            return True
        keep = [e for e in entries if e not in shown]
        if not keep:
            target.unlink(missing_ok=True)
            return True
        if len(keep) != len(entries):
            _write_entries(directory, keep)
        return True
