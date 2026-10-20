"""Directory listing over ftpd (vFile has no listing). Used only while ftpd is the running app.

ftpd (the 3DS homebrew FTP server) serves the SD card at ``/``; the client logs in anonymously
and issues NLST for one directory. Blocking: the async layer runs it in a thread.

Everything the card sends is untrusted text: names are cleaned (:func:`sanitise_name`), ``.``/``..`` are
dropped, the listing stops at ``MAX_ENTRIES`` (and says so), and the whole read has a total deadline.
"""

from __future__ import annotations

import ftplib
import re
import time
from collections.abc import Iterable
from typing import Protocol

FTPD_PROCESS = "ftpd"
FTPD_PORT = 5000
MAX_ENTRIES = 500
MAX_NAME_CHARS = 255
LS_DEADLINE_S = 10.0  # total, for the whole listing (the socket timeout alone is per call)
NAME_ALTERED = " [name altered]"
FTP_ERRORS = (ftplib.Error, EOFError)

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")


class Listing(list):
    """Cleaned entry names (a plain list to every consumer) plus what the cut-off hid."""

    truncated: bool = False
    seen: int = 0  # entries read before the listing stopped: at least this many exist


def sanitise_name(raw: str) -> str | None:
    """Return a safe display name, or None for ``.``/``..``/empty. A name that had to change is marked."""
    name = raw.rsplit("/", 1)[-1]
    if name in ("", ".", ".."):
        return None
    cleaned = "".join(char for char in _ANSI.sub("", name) if char.isprintable())
    if cleaned in (".", ".."):
        return None
    if cleaned == "":
        return NAME_ALTERED.strip()
    if cleaned == name and len(name) <= MAX_NAME_CHARS:
        return name
    return cleaned[: MAX_NAME_CHARS - len(NAME_ALTERED)] + NAME_ALTERED


def clean_names(raw: Iterable[str], *, truncated: bool = False, seen: int | None = None) -> Listing:
    """Sanitise ``raw`` names, drop ``.``/``..``, cap at ``MAX_ENTRIES``; idempotent."""
    names = list(raw)
    out = Listing(n for n in map(sanitise_name, names[:MAX_ENTRIES]) if n is not None)
    out.truncated = truncated or len(names) > MAX_ENTRIES
    out.seen = seen if seen is not None else len(names)
    return out


class FtpLister(Protocol):
    """Lists one directory; ``path`` is the card-relative path (``/3ds-mcp``)."""

    def list_dir(self, path: str) -> list[str]:
        """Return entry names (a :class:`Listing` when it knows it was cut); raises OSError / ftplib errors."""
        ...


class _Enough(Exception):
    """Raised from the NLST callback to stop reading once ``MAX_ENTRIES + 1`` names are in."""


class FtplibLister:
    """The stdlib ``ftplib`` lister."""

    def __init__(self, host: str, *, port: int = FTPD_PORT, timeout: float = 5.0, total_s: float = LS_DEADLINE_S) -> None:
        self.host, self.port, self.timeout, self.total_s = host, port, timeout, total_s

    def list_dir(self, path: str) -> Listing:
        """NLST ``path`` on a fresh anonymous connection, streaming, within ``total_s`` and ``MAX_ENTRIES``."""
        deadline = time.monotonic() + self.total_s
        raw: list[str] = []
        truncated = False

        def collect(line: str) -> None:
            if time.monotonic() > deadline:
                raise TimeoutError(f"the listing passed its {self.total_s:g} s limit")
            raw.append(line)
            if len(raw) > MAX_ENTRIES:
                raise _Enough

        ftp = ftplib.FTP()
        try:
            ftp.connect(self.host, self.port, min(self.timeout, self.total_s))
            ftp.login()
            ftp.timeout = max(0.1, min(self.timeout, deadline - time.monotonic()))
            try:
                ftp.retrlines(f"NLST {path}", collect)
            except _Enough:
                truncated = True
        finally:
            ftp.close()
        return clean_names(raw, truncated=truncated, seen=len(raw))
