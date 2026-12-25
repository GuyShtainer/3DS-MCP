"""The keeper's last refusal, in a file: what kept it from starting, for a person who was not there to read its log.

``keeper-refused`` (0600) in the state folder holds the code and nothing else. A file that cannot be read or written never
changes what the keeper does.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import sys
from collections.abc import Callable
from pathlib import Path

from threeds_mcp.config import state_dir

REFUSED_FILE = "keeper-refused"
_CODE = re.compile(r"[a-z_]{1,40}")


def _path() -> Path:
    return state_dir() / REFUSED_FILE


def read_refusal() -> str | None:
    """The code of the last refusal; None when there is none or the file cannot be read as one."""
    try:
        fd = os.open(_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            code = os.read(fd, 64).decode("ascii")
        finally:
            os.close(fd)
    except (OSError, UnicodeDecodeError):
        return None
    return code if _CODE.fullmatch(code) else None


def note_refusal(code: str, line: str, *, log: Callable[[str], None]) -> None:
    """Log ``line`` when the file does not hold ``code`` yet, or when stderr is a terminal (a person who typed it must see
    why); then keep ``code``. So a keeper that is started again and again writes one line, not one each time."""
    try:
        terminal = sys.stderr.isatty()
    except (AttributeError, OSError, ValueError):
        terminal = False
    if terminal or read_refusal() != code:
        log(line)
    with contextlib.suppress(OSError):  # unkept: the next refusal is logged again
        state_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, code.encode("ascii"))
        finally:
            os.close(fd)


def clear_refusal() -> None:
    """Forget the last refusal. Never raises ``OSError``."""
    with contextlib.suppress(OSError):
        os.unlink(_path())
