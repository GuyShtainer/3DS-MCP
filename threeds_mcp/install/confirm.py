"""The install confirm record (Phase 2 PLAN 7.3): ``state/installs.json``.

The human is asked once per (manifest widening digest, title id, route) on this console; a yes is recorded here and a new build of the
same manifest is not asked again. A missing, unsafe or corrupt record reads as empty (the human is asked again: the safe side).
The agent has no way to write it: only ``record`` after a guard ``yes`` does.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

INSTALLS_FILE = "installs.json"
MAX_RECORD_BYTES = 1 << 20
VERSION = 1


class InstallConfirms:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / INSTALLS_FILE

    @staticmethod
    def key(route: str, digest: str, title_id: int) -> str:
        """The route is part of the key (Phase 2 AMENDMENT-1): each route asks its own question, so a yes for one is no yes for another."""
        return f"{route}:{digest}:{title_id:016X}"

    def _load(self) -> dict[str, dict[str, str]]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError:
            return {}
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECORD_BYTES or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                return {}
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(MAX_RECORD_BYTES + 1)
        except OSError:
            return {}
        finally:
            os.close(fd)
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
        entries = document.get("confirmed") if isinstance(document, dict) and document.get("version") == VERSION else None
        return {k: v for k, v in entries.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(entries, dict) else {}

    def has(self, route: str, digest: str, title_id: int) -> bool:
        return self.key(route, digest, title_id) in self._load()

    def record(self, route: str, digest: str, title_id: int) -> None:
        """Record a human yes (atomic replace, mode 0600). Raises OSError when it cannot be written."""
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        entries = self._load()
        entries[self.key(route, digest, title_id)] = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        temp = directory / f".{INSTALLS_FILE}.{os.getpid()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(json.dumps({"version": VERSION, "confirmed": entries}, indent=2, sort_keys=True).encode())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
