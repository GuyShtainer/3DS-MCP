"""Once a day the keeper says what it did (UNATTENDED-PLAN 4.3).

``note_park`` leaves the one record of a park that lasts: ``parked.json`` is removed when the park ends.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

PARK_LOG = "park-log.jsonl"


def note_park(folder: Path, reason: str, since: float) -> None:
    """Append ``{"t": since, "reason": reason}`` to the console's park log, 0600 and durable. Raises ``OSError``.

    The same park may be noted twice (a keeper restart); the reader counts each ``(t, reason)`` once. A torn last line stays
    as it is: the new line starts on its own.
    """
    line = json.dumps({"t": since, "reason": reason}).encode("utf-8") + b"\n"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / PARK_LOG, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{PARK_LOG} is not a regular file")
        if info.st_size and os.pread(fd, 1, info.st_size - 1) != b"\n":
            line = b"\n" + line
        if os.write(fd, line) != len(line):
            raise OSError(f"{PARK_LOG}: short write")
        os.fsync(fd)
    finally:
        os.close(fd)


__all__ = ["PARK_LOG", "note_park"]
