"""The runner's put journal (R2-N12, MULTI-CONSOLE 4.3): each name is appended to ``<state>/stress/puts.jsonl`` and fsynced BEFORE its put, so
a killed runner leaves a list and the next start deletes those names (and only those) before its first step. Never a wildcard over a folder."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

PREFIX_ROOT = "mcstress-"
PREFIX_FORMAT = PREFIX_ROOT + "{gid}-"


class PutJournal:
    def __init__(self, path: Path, prefix: str) -> None:
        self._path = path
        self._prefix = prefix

    def record(self, console_id: str, folder: str, name: str) -> None:
        """Append and fsync the line; raises ``OSError`` (the caller then does not put) or ``ValueError`` for a name outside the prefix."""
        if not name.startswith(self._prefix) or "/" in name or "*" in name or ".." in name:
            raise ValueError("a runner file name carries the prefix and no folder part or wildcard")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._append(json.dumps({"console": console_id, "folder": folder, "name": name}))

    def pending(self) -> list[tuple[str, str, str]]:
        """Every recorded (console, folder, name) not yet marked done. A torn last line (a kill mid-write) is skipped."""
        done: set[tuple[str, str, str]] = set()
        todo: list[tuple[str, str, str]] = []
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        for raw in text.splitlines():
            try:
                item = json.loads(raw)
                key = (str(item["console"]), str(item["folder"]), str(item["name"]))
            except (ValueError, KeyError, TypeError):
                continue
            if item.get("done"):
                done.add(key)
            elif key not in todo:
                todo.append(key)
        return [key for key in todo if key not in done]

    def mark_done(self, console_id: str, folder: str, name: str) -> None:
        self._append(json.dumps({"console": console_id, "folder": folder, "name": name, "done": True}))

    def compact(self) -> bool:
        """After a clean run (nothing pending): empty the journal so it does not grow for ever (n3-2). Returns True when it was emptied; a
        journal that still has a name pending is left alone."""
        if self.pending():
            return False
        try:
            os.truncate(self._path, 0)
        except FileNotFoundError:
            return False
        return True

    def _append(self, text: str) -> None:
        """Append one line and fsync. A last line a kill tore (no newline) is closed first, so the new line is never glued onto it."""
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            size = os.fstat(fd).st_size
            torn = size > 0 and os.pread(fd, 1, size - 1) != b"\n"
            os.write(fd, (("\n" if torn else "") + text + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def delete_recorded(self, delete: Callable[[str, str, str], bool]) -> list[str]:
        """Delete exactly the recorded names through ``delete(console, folder, name) -> bool`` (True: gone). Returns the names left."""
        left: list[str] = []
        for console_id, folder, name in self.pending():
            if not name.startswith(PREFIX_ROOT) or "/" in name or "*" in name or ".." in name:  # a line of another kind is never deleted
                left.append(name)
                continue
            if delete(console_id, folder, name):
                self.mark_done(console_id, folder, name)
            else:
                left.append(name)
        return left
