"""The guard-owned standing-approval log (PLAN 3.9 item 8; rules S8 and S11).

One JSON line per auto-yes, appended and fsynced *before* the yes is answered. A line holds only the allowed keys:
no title id, no app name, no path. A failed write raises ``OSError`` and the caller shows the question instead.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

ALLOWED_KEYS: frozenset[str] = frozenset({"time", "grant", "class", "digest12", "tool", "slot", "verdict"})

_VERDICT = "auto-yes"
_MAX_VALUE = 64
_HEX12 = re.compile(r"[0-9a-fA-F]{12}")
# A 16-hex run is a title id; a slash is a path; a control character would break the one-line form.
_PRIVATE_LOOKING = re.compile(r"[0-9a-fA-F]{16}|[/\\\x00-\x1f]")


def make_line(*, time: str, grant: str, klass: str, digest: str, tool: str, slot: str) -> dict[str, str]:
    """Build one log line from its parts; only the first 12 hex digits of the digest are kept."""
    return {
        "time": time,
        "grant": grant,
        "class": klass,
        "digest12": digest[:12],
        "tool": tool,
        "slot": slot,
        "verdict": _VERDICT,
    }


def _check(line: Mapping[str, object]) -> None:
    """Raise ``ValueError`` unless ``line`` has exactly the allowed keys and only short, non-private strings."""
    if set(line) != ALLOWED_KEYS:
        raise ValueError("standing log line keys differ from the allowed set")
    for key, value in line.items():
        if not isinstance(value, str) or not value or len(value) > _MAX_VALUE:
            raise ValueError(f"standing log value for {key!r} is not a short string")
        if key != "digest12" and _PRIVATE_LOOKING.search(value):
            raise ValueError(f"standing log value for {key!r} looks like a title id or a path")
    if not _HEX12.fullmatch(str(line["digest12"])):
        raise ValueError("standing log digest12 is not 12 hex digits")
    if line["verdict"] != _VERDICT:
        raise ValueError("standing log verdict must be auto-yes")


class StandingLog:
    """Append-only log file, mode 0600, one fsynced line per call."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def append(self, line: Mapping[str, object]) -> None:
        """Append ``line`` and fsync. Raises ``ValueError`` for a bad line (nothing written), ``OSError`` on I/O."""
        _check(line)
        data = (json.dumps(dict(line), sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)  # a planted link is refused (ELOOP), a fifo does not block (ENXIO)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"standing log {self.path.name} is not a regular file")
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
