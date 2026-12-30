"""The two on-disk latch records in a console's state folder (PLAN 3.3, R2-B3; MULTI-CONSOLE 2.5 L1 to L3).

* ``latch.json``         guard-owned; the guard writes it, loads it at start, clears it on ``c``.
* ``latch-pending.json`` server-written when the guard is gone; the guard loads it at start. It holds a LIST of reasons (S3): each
  entry has its source id, its group id (if any), its words and its time. An old one-reason file reads as a list of one.

The server READS the first and APPENDS to the second; it never deletes either. Only the guard clears them: its ``c`` key (then ``y``),
or a keeper's ``clear_checked`` (by serial, evidence first; called by the keeper's recovery only). A person's clear removes only the entries shown. Every append and every clear holds one ``flock`` on
``latch.lock`` in the same folder (R2-S2), so the server, the guard and the fan-out's threads never lose a reason. An unreadable
record counts as latched. Server code names the folder of the console it works for on every call (R2-S1): a test fails a call
without it. Lane K owns the record format; the server needs only existence plus a best-effort ``reason``.

Each latch event has a serial and a class (UNATTENDED-PLAN 3.7), and leaves a line in the history (``latchlog``).
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from threeds_mcp.config import state_dir, validate_console_id
from threeds_mcp.server.latchlog import append_event

ONE_CONSOLE_ID = "n1"  # the one console's id until MULTI-CONSOLE's slots land (KIT-PLAN R1.14)
GUARD_LATCH_FILE = "latch.json"
PENDING_LATCH_FILE = "latch-pending.json"
LAST_LATCH_FILE = "last-latch.json"  # the serial of the last latch event; not a latch, a run reads it (``run/transcript``)
FTP_OPEN_PREFIX = "ftp-open-"  # an FTP step begun and not settled (``files/ftprecord.py``); here so that the fence's CLI can see it


LATCH_LOCK_FILE = "latch.lock"
LOCK_WAIT_S = 10.0  # the longest a writer waits for the kernel lock; past it the write fails (OSError) and the caller falls back to memory
LOCK_STEP_S = 0.005
_TEMP_SEQ = 0

CATCH_STOPPED = "catch_lost_stopped"  # a lost catch with the app standing still: only a person clears it
OTHER_CLASS = "other"  # anything not named: the strictest check a machine has
NET_FIX_CLASS = "network_fix"  # the network fixture on this Mac; no check is built, so a person clears it
POWER_CLASS = "power"  # a console sent a power off and not seen off: only a person clears it, no check exists
POWER_FILE = "power-off.json"  # what was sent (``poweroff``); a person's clear of a ``power`` latch removes it
CLASSES = ("input", "link_write", "install", "network_fix", CATCH_STOPPED, "catch_lost", "wireless", "group", "module_update",
           POWER_CLASS, OTHER_CLASS)


def check_console_id(console_id: str) -> str:
    """Return ``console_id`` when it has the id form (``n1``, ``o3``); raise ``ValueError`` otherwise (a coding error)."""
    try:
        return validate_console_id(console_id)
    except Exception as exc:  # ConfigError: the message never repeats the value
        raise ValueError(str(exc)) from exc


def class_of(value: object) -> str:
    """Return ``value`` when it names a latch class, else ``other``."""
    return value if isinstance(value, str) and value in CLASSES else OTHER_CLASS


def stricter_class(old: str, new: str) -> str:
    """The class of one record that now stands for two events: never one with a lighter check than either asked for. A stopped
    catch stays person-only, then a power off does; two other different classes become ``other``."""
    if old == new:
        return old
    if CATCH_STOPPED in (old, new):
        return CATCH_STOPPED
    return POWER_CLASS if POWER_CLASS in (old, new) else OTHER_CLASS


def new_serial() -> str:
    """A fresh serial for one latch event."""
    return secrets.token_hex(8)


@dataclass(frozen=True)
class Entry:
    """One reason in a pending record (S3)."""

    text: str
    id: str | None = None
    gid: str | None = None
    time: float = 0.0
    serial: str = ""  # one per latch event; empty on a record written before serials
    cls: str = OTHER_CLASS

    def as_json(self) -> dict[str, object]:
        return {"id": self.id, "gid": self.gid, "text": self.text, "time": self.time, "serial": self.serial, "class": self.cls}


def needs_person(entry: Entry) -> bool:
    """True when no machine check may clear ``entry``: a lost catch with the app stopped (by class, or by its words on a record
    without one), a power off nobody saw,
    or a record with no serial (an old or unreadable one)."""
    return entry.cls in (CATCH_STOPPED, POWER_CLASS) or entry.text.startswith(CATCH_STOPPED) or not entry.serial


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
    """The entries of a pending or a guard record: None when the file is absent, a list of one "unreadable" entry when it cannot be parsed (it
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
                               gid if isinstance(gid, str) else None, float(when) if isinstance(when, (int, float)) and not isinstance(when, bool) else 0.0,
                               _serial_of(item), class_of(item.get("class"))))
        return found
    wall = data.get("wall")
    return [Entry(reason, None, None, float(wall) if isinstance(wall, (int, float)) and not isinstance(wall, bool) else 0.0,
                  _serial_of(data), class_of(data.get("class")))]


def _serial_of(record: dict) -> str:
    serial = record.get("serial")
    return serial if isinstance(serial, str) else ""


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


def write_pending(reason: str, directory: Path | None = None, *, console_id: str = ONE_CONSOLE_ID, gid: str | None = None,
                  cls: str = OTHER_CLASS, lock_wait_s: float = LOCK_WAIT_S) -> Path:
    """Append ``reason`` to ``latch-pending.json`` under ``latch.lock`` (S3, R2-S2): it no longer keeps only the first. ``console_id`` is
    the entry's source id, ``gid`` its group and ``cls`` its latch class. The same (text, id, gid) again is a new event: that entry is
    replaced in place with a new serial and time (one that had no serial keeps none, so it stays a person's). Every call leaves one
    line in the history, after the record. A record that exists and cannot be read is left alone (it latches already). A
    record that cannot be written raises ``OSError``, and the event is still marked in ``last-latch.json``."""
    check_console_id(console_id)
    base = directory or state_dir()
    base.mkdir(parents=True, exist_ok=True)
    target = base / PENDING_LATCH_FILE
    try:
        return _append_pending(base, target, reason, console_id, gid, cls, lock_wait_s)
    except OSError:
        _mark_event(base, new_serial())  # a latch all the same: no run open now may PASS. No history line, the keeper retries
        raise


def _append_pending(base: Path, target: Path, reason: str, console_id: str, gid: str | None, cls: str,
                    lock_wait_s: float) -> Path:
    with latch_lock(base, wait_s=lock_wait_s):
        if _reason_of(target) is not None and not _parses(target):
            log_latch(base, console_id, Entry(reason, console_id, gid, cls=class_of(cls)))
            return target  # an unreadable record stays as it is: a human looks at it
        entries = read_entries(target) or []
        new = Entry(reason, console_id, gid, time.time(), new_serial(), class_of(cls))
        for index, old in enumerate(entries):
            if (old.text, old.id, old.gid) == (new.text, new.id, new.gid):
                new = replace(new, serial=new.serial if old.serial else "", cls=stricter_class(old.cls, new.cls))
                entries[index] = new
                break
        else:
            entries.append(new)
        _write_entries(base, entries)
        log_latch(base, console_id, new)
        return target


def write_last_latch(directory: Path, serial: str, *, only_if_absent: bool = False) -> None:
    """Write ``last-latch.json`` whole (mode 0600, a temp name, fsync, rename). With ``only_if_absent`` a file that is there
    stays as it is. Raises ``OSError``."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / LAST_LATCH_FILE
    temp = directory / f"{LAST_LATCH_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"serial": serial}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if only_if_absent:
            with contextlib.suppress(FileExistsError):
                os.link(temp, target)  # exclusive, and the file appears whole
        else:
            os.replace(temp, target)
    finally:
        with contextlib.suppress(OSError):
            temp.unlink()  # gone already after a rename


def read_last_latch(directory: Path) -> str | None:
    """The serial in ``last-latch.json``; None when there is no file or it cannot be read."""
    try:
        data = json.loads((directory / LAST_LATCH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    serial = data.get("serial") if isinstance(data, dict) else None
    return serial if isinstance(serial, str) else None


def _mark_event(directory: Path, serial: str) -> None:
    """``serial`` in ``last-latch.json``. A serial that cannot be written takes the old file with it: no file, no PASS for the
    runs open now. Never raises ``OSError``."""
    try:
        write_last_latch(directory, serial)
    except OSError:
        with contextlib.suppress(OSError):
            (directory / LAST_LATCH_FILE).unlink(missing_ok=True)


def log_latch(directory: Path, console_id: str, entry: Entry) -> None:
    """The event's serial in ``last-latch.json``, then one ``latch`` line in the history. Neither write stops or undoes a
    latch."""
    _mark_event(directory, entry.serial or new_serial())  # a record without a serial is still a new event
    with contextlib.suppress(OSError):
        append_event(directory, {"event": "latch", "console": console_id, "serial": entry.serial, "class": entry.cls,
                                 "text": entry.text, "gid": entry.gid})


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
