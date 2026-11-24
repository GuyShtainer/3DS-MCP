"""The two on-disk latch records in the state dir (PLAN 3.3, R2-B3).

* ``latch.json``         guard-owned; the guard writes it, loads it at start, clears it on ``c``.
* ``latch-pending.json`` server-written when the guard is gone; the guard loads it at start.

The server READS the first and WRITES the second; it never deletes either. Only the guard's
``c`` key (then ``y``) clears them. An unreadable record counts as latched. Lane K owns the
record format; the server needs only existence plus a best-effort ``reason``.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import time
from pathlib import Path

from threeds_mcp.config import state_dir

ONE_CONSOLE_ID = "n1"  # the one console's id until MULTI-CONSOLE's slots land (KIT-PLAN R1.14)
GUARD_LATCH_FILE = "latch.json"
PENDING_LATCH_FILE = "latch-pending.json"


def check_console_id(console_id: str) -> str:
    """Return ``console_id`` when it is the one slot's id (``n1``); any other id is a coding error until MC-1b1's slots."""
    if console_id != ONE_CONSOLE_ID:
        raise ValueError(f"unknown console id {console_id!r}: only {ONE_CONSOLE_ID!r} exists with one slot")
    return console_id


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
    """Return the reason of the first on-disk latch record found, or None when both are absent."""
    base = directory or state_dir()
    for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE):
        reason = _reason_of(base / name)
        if reason is not None:
            return reason
    return None


def write_pending(reason: str, directory: Path | None = None, *, console_id: str = ONE_CONSOLE_ID) -> Path:
    """Write ``latch-pending.json`` atomically (never overwrites a reason with a later one). With one slot the file is
    today's whatever the console id (``n1`` only; KIT-PLAN R1.14)."""
    check_console_id(console_id)
    base = directory or state_dir()
    base.mkdir(parents=True, exist_ok=True)
    target = base / PENDING_LATCH_FILE
    if _reason_of(target) is not None:
        return target  # the first reason stands
    temp = base / (PENDING_LATCH_FILE + ".tmp")
    payload = {"reason": reason, "pid": os.getpid(), "wall": time.time()}
    temp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temp, target)
    return target
