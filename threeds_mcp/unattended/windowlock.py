"""The lock by which the guard window tells the keeper to step aside (UNATTENDED-PLAN 3.2 point 5).

A ``flock`` on a file beside the guard socket: the window holds it for its whole life, the keeper only probes it. The
kernel frees it when the window's process ends, however it ends.
"""

from __future__ import annotations

import fcntl
import os
import stat
import time
from pathlib import Path

LOCK_NAME = "guard-window.lock"
TAKE_S = 1.0  # the keeper's probe holds a shared lock for an instant, so one try is not enough


def lock_path(sock_path: Path) -> Path:
    """The lock file beside the guard socket at ``sock_path``."""
    return Path(sock_path).with_name(LOCK_NAME)


def take(path: Path, wait: float = TAKE_S) -> int:
    """Lock ``path`` (made 0600 when missing, a symlink refused) and return the descriptor for ``release``.

    Tries for at most ``wait`` seconds. Raises ``OSError`` when it cannot.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise
        time.sleep(0.01)


def release(fd: int) -> None:
    """Free the lock taken by ``take``."""
    os.close(fd)


def held(path: Path) -> bool:
    """True when a window holds ``path``. No file: False. Anything that cannot be read: True (input stops, never widens)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def taken(path: Path) -> bool:
    """True only when another's lock on ``path`` is seen. No file, or one that cannot be opened or locked: False. For
    saying that something is at work; ``held`` is for deciding whether to go on."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
