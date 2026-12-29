"""The machine-wide console lock (PLAN 3.1 gate step 3, R2-m10).

An ``fcntl.flock`` on ``<state dir>/console.lock``, taken at the first console tool and held
until ``n3ds_release`` (only when idle) or 30 minutes without a console tool. Another server
process, in any session, is refused with the holder's pid and session directory. The holder
writes ``{"pid", "session_dir", "since_wall"}`` into the lock file so ``status`` can name it.

The record also says ``in_use``: whether the holder wants the link to itself now. The screens window's live view
(``screenswindow/feed.py``) reads it and steps aside. A record without the word counts as in use.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.config import state_dir
from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S

LOCK_FILE = "console.lock"
LAST_USED_WRITE_S = 5.0  # the last use goes into the lock file at most this often (``touch`` runs after every tool)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # EPERM: it exists
        return True
    return True


@dataclass(frozen=True)
class LockHolder:
    """Who holds the lock."""

    pid: int
    session_dir: str
    since_wall: float
    is_self: bool = False
    last_used_wall: float | None = None  # the wall time of the holder's last use; None: an older holder that writes none
    in_use: bool = True  # False only when the holder says the link is free for the live view


class MachineLock:
    """Take, keep and release the lock; ``clock`` is a monotonic seconds source (a test passes its own)."""

    def __init__(self, directory: Path | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._dir = directory or state_dir()
        self._clock = clock
        self._fd: int | None = None
        self._last_used = 0.0
        self._info: dict[str, object] = {}  # what this process wrote into the lock file
        self._written_at = 0.0
        self._width = 0  # the longest record written: a shorter one is padded to it, so no tail of an old one stays
        self.generation = 0  # +1 on every release this process makes (``release``, hence ``release_if_idle``): Phase 4's taint source

    @property
    def path(self) -> Path:
        """The lock file."""
        return self._dir / LOCK_FILE

    @property
    def held(self) -> bool:
        """True while this process holds the lock."""
        return self._fd is not None

    def acquire(self) -> LockHolder | None:
        """Take the lock (or refresh idle time). Return None on success, the other holder on refusal."""
        if self._fd is not None:
            self.touch()
            return None
        self._dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            other = self._read_info(fd)
            os.close(fd)
            return other or LockHolder(0, "unknown", 0.0)
        now = time.time()
        self._info = {"pid": os.getpid(), "session_dir": os.getcwd(), "since_wall": now, "last_used_wall": now, "in_use": True,
                      "seats": 1}  # this server takes seats (``unattended.seats``), so it is not one from before them
        data = json.dumps(self._info).encode("utf-8")
        os.ftruncate(fd, 0)
        os.pwrite(fd, data, 0)
        self._fd = fd
        self._width = len(data)
        self._last_used = self._written_at = self._clock()
        return None

    def touch(self) -> None:
        """Mark the lock as used just now (a console tool finished); tell the lock file, at most every ``LAST_USED_WRITE_S``."""
        self._last_used = self._clock()
        if self._fd is None or self._last_used - self._written_at < LAST_USED_WRITE_S:
            return
        self._info["last_used_wall"] = time.time()
        self._write()

    def mark(self, in_use: bool) -> None:
        """Say in the lock file whether the holder wants the link to itself now. Written at once, and only on a change."""
        if self._fd is None or self._info.get("in_use") is in_use:
            return
        self._info["in_use"] = in_use
        self._write()

    def _write(self) -> None:
        self._written_at = self._clock()
        data = json.dumps(self._info).encode("utf-8")
        self._width = max(self._width, len(data))
        with contextlib.suppress(OSError):  # one write and never a truncate, so a reader finds a whole record; only the hint is lost
            os.pwrite(self._fd, data.ljust(self._width), 0)

    def release(self) -> bool:
        """Release the lock; True when it was held. The caller checks that the server is idle."""
        if self._fd is None:
            return False
        try:
            os.ftruncate(self._fd, 0)
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None
            self.generation += 1  # counted even if the unlock raised: the lock is no longer held either way
        return True

    def idle_for(self) -> float:
        """Seconds since a console tool of this process last used the lock (also after its release)."""
        return self._clock() - self._last_used

    def idle_due(self, busy: bool) -> bool:
        """True when the lock is held, no tool runs and ``LOCK_IDLE_RELEASE_S`` of idleness has passed."""
        return self._fd is not None and not busy and self._clock() - self._last_used >= LOCK_IDLE_RELEASE_S

    def release_if_idle(self, busy: bool) -> bool:
        """Release after ``LOCK_IDLE_RELEASE_S`` of idleness (never while a tool runs)."""
        return self.idle_due(busy) and self.release()

    def holder(self) -> LockHolder | None:
        """Return the current holder (this process included), or None when the lock is free."""
        if self._fd is not None:
            info = self._read_info(self._fd)
            return LockHolder(os.getpid(), os.getcwd(), info.since_wall if info else 0.0, True)
        # Read the holder file WITHOUT taking the lock (probing with flock would briefly hold it and could
        # make a starting server see a spurious holder). The holder truncates the file on release; a crash
        # leaves a stale record, which a dead pid exposes.
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError:
            return None
        try:
            info = self._read_info(fd)
        finally:
            os.close(fd)
        if info is None or not _pid_alive(info.pid):
            return None
        return info

    def unheld(self) -> bool:
        """True when no process holds the flock now (probed with a non-blocking ``LOCK_EX``, released at once).

        Only the recovery at server start uses it (S-K1-1): a lock file left by a ``kill -9`` still names the dead server,
        and a reused pid would make ``holder()`` report a live holder. The flock itself cannot lie. A probe that lands
        while another server starts makes that server see ``console_busy`` once; it retries.
        """
        if self._fd is not None:
            return False
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError:
            return True  # no lock file: nobody has ever held it
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        finally:
            os.close(fd)  # closing drops the probe's flock too
        return True

    @staticmethod
    def _read_info(fd: int) -> LockHolder | None:
        try:
            data = json.loads(os.pread(fd, 4096, 0) or b"{}")
            used = data.get("last_used_wall")
            used = float(used) if isinstance(used, int | float) else None
            return LockHolder(int(data["pid"]), str(data["session_dir"]), float(data["since_wall"]), last_used_wall=used,
                              in_use=data.get("in_use") is not False)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
