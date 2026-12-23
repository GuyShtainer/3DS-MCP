"""The history of a console's latches: ``latch-history.jsonl`` in its state folder (UNATTENDED-PLAN 3.7).

One JSON line per latch event and per clear, appended and never rewritten. Every line has ``t`` (epoch), ``event`` (``latch``,
``clear``, ``ledger_clear``); a clear also has ``by`` (``person`` or ``maint_recover``). The file is evidence, not a latch: nothing
is latched or free because of what it says. Standard library only, and it imports nothing of this package.

No lock: one line is one ``write`` on an ``O_APPEND`` descriptor.
"""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Mapping
from pathlib import Path

HISTORY_FILE = "latch-history.jsonl"


class HistoryUnreadable(Exception):
    """The history, or one line of it, cannot be read: what it would have said is not known."""


def append_event(directory: Path, event: Mapping[str, object]) -> None:
    """Append ``event`` as one line and make it durable; ``t`` is added when the caller gives none.

    Raises ``OSError`` when the line did not reach the disk whole (a short write included), ``TypeError`` or ``ValueError`` when
    ``event`` cannot be written as JSON. A torn last line stays as it is: the new line starts on its own.
    """
    line = json.dumps({"t": time.time(), **event}).encode("utf-8") + b"\n"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / HISTORY_FILE, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{HISTORY_FILE} is not a regular file")
        if info.st_size and os.pread(fd, 1, info.st_size - 1) != b"\n":
            line = b"\n" + line
        if os.write(fd, line) != len(line):
            raise OSError(f"{HISTORY_FILE}: short write")
        os.fsync(fd)
    finally:
        os.close(fd)
    if not info.st_size:  # a new file: its name must survive too
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def read_history(directory: Path) -> list[dict]:
    """Every line of the history, oldest first; ``[]`` when there is no file. Raises ``HistoryUnreadable`` when the file or any line
    of it cannot be read (a line without its newline is torn, whatever it holds)."""
    try:
        fd = os.open(directory / HISTORY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HistoryUnreadable(f"{HISTORY_FILE} unreadable ({exc.strerror})") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise HistoryUnreadable(f"{HISTORY_FILE} is not a regular file")
            raw = handle.read()
    except OSError as exc:
        raise HistoryUnreadable(f"{HISTORY_FILE} unreadable ({exc.strerror})") from exc
    lines = raw.split(b"\n")
    if lines.pop() != b"":
        raise HistoryUnreadable(f"{HISTORY_FILE}: the last line is torn")
    events = []
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
            raise HistoryUnreadable(f"{HISTORY_FILE}: line {number} cannot be read") from exc
        if not isinstance(event, dict):
            raise HistoryUnreadable(f"{HISTORY_FILE}: line {number} is not an object")
        events.append(event)
    return events
