"""The kit ledger (SD-LEFTOVERS-PLAN B.3, K4-L): which ``mcp-<id>.3dsx`` files ``n3ds_3dsx_run`` put on the SD card.

One JSON line per kit name in ``state_dir()/kits.jsonl`` on the Mac (never tracked): ``name``, ``sha256`` and ``size`` of the
bytes that were sent, ``build_id``, ``at`` and ``state`` (``sent`` before the first socket, ``ok`` after an OK send). The
newest line per name wins, so a resend of the same name keeps one line. This module only records; nothing here deletes
anything on the console; the tidy (``hbtools``) reads the candidates from here and keeps the ledger in step (plan Q2 is answered yes).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

NAME_RE = re.compile(r"mcp-[0-9a-z]{1,8}\.3dsx")
SHA_RE = re.compile(r"[0-9a-f]{64}")
STATES = ("sent", "ok", "deleting")  # "deleting": the tidy wrote its line and has not seen the delete settle
MAX_NAMES = 64  # hash cap: the ledger never holds more names than this (the oldest fall out)
FILE_NAME = "kits.jsonl"
KEEP_KITS = 3  # the newest OK kit names the tidy never touches


@dataclass(frozen=True)
class KitEntry:
    """One kit name's newest line."""

    name: str
    sha256: str
    size: int
    build_id: str
    at: str
    state: str


def _parse(line: str) -> KitEntry | None:
    """The entry a line holds, or None for torn JSON or any invalid field (it is skipped, never repaired)."""
    try:
        raw = json.loads(line)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    name, sha, size, build_id, at, state = (raw.get(k) for k in ("name", "sha256", "size", "build_id", "at", "state"))
    if not (isinstance(name, str) and NAME_RE.fullmatch(name) and isinstance(sha, str) and SHA_RE.fullmatch(sha)):
        return None
    if not (isinstance(size, int) and not isinstance(size, bool) and size >= 0 and state in STATES):
        return None
    if not (isinstance(build_id, str) and isinstance(at, str)):
        return None
    return KitEntry(name, sha, size, build_id, at, state)


class KitLedger:
    """The ledger file at ``path``. Every method reads the file fresh; writes go through a temp file and ``os.replace``."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def entries(self) -> list[KitEntry]:
        """The newest valid line per name, oldest name first (a name moves to the end when it is written again)."""
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
        found: dict[str, KitEntry] = {}
        for line in text.splitlines():
            entry = _parse(line)
            if entry is not None:
                found.pop(entry.name, None)
                found[entry.name] = entry
        return list(found.values())

    def ok_names(self) -> list[str]:
        """Names whose newest line is ``ok`` (an OK send), newest first. A ``sent`` name is not counted."""
        return [e.name for e in reversed(self.entries()) if e.state == "ok"]

    def record_sent(self, name: str, data: bytes, build_id: str, at: str) -> KitEntry:
        """Write the ``sent`` line for ``data`` (the bytes about to go out, hashed here, never re-read). Call before the first socket."""
        entry = KitEntry(name, hashlib.sha256(data).hexdigest(), len(data), build_id, at, "sent")
        if not NAME_RE.fullmatch(name):
            raise ValueError(f"not a kit name: {name!r}")
        self._write(self._without(name) + [entry])
        return entry

    def mark_ok(self, name: str) -> bool:
        """Flip ``name``'s newest line to ``ok``. False when there is no valid line for it (nothing is written)."""
        return self.set_state(name, "ok") is not None

    def set_state(self, name: str, state: str) -> KitEntry | None:
        """Set ``name``'s newest line to ``state`` (its place in the order stays). Returns the line as it was before, or None when
        there is no valid line for the name (nothing is written)."""
        if state not in STATES:
            raise ValueError(f"not a kit state: {state!r}")
        entries = self.entries()
        for index, entry in enumerate(entries):
            if entry.name == name:
                entries[index] = KitEntry(entry.name, entry.sha256, entry.size, entry.build_id, entry.at, state)
                self._write(entries)
                return entry
        return None

    def drop(self, name: str) -> bool:
        """Remove ``name``'s line. False when it had none (nothing is written)."""
        entries = self.entries()
        kept = [e for e in entries if e.name != name]
        if len(kept) == len(entries):
            return False
        self._write(kept)
        return True

    def tidy_candidates(self, just_sent: str, keep: int = KEEP_KITS) -> list[KitEntry]:
        """The lines the tidy may look at, in the order it takes them: first the ``ok`` names beyond the newest ``keep`` (oldest
        first; they may be deleted when their bytes match), then every line that is not ``ok`` (an unconfirmed send or an unfinished
        delete; they may go only when empty or not found). Never ``just_sent``."""
        entries = [e for e in self.entries() if e.name != just_sent]
        newest = set(self.ok_names()[:keep])
        old_ok = [e for e in entries if e.state == "ok" and e.name not in newest]
        return old_ok + [e for e in entries if e.state != "ok"]

    def _without(self, name: str) -> list[KitEntry]:
        return [e for e in self.entries() if e.name != name]

    def _write(self, entries: list[KitEntry]) -> None:
        kept = entries[-MAX_NAMES:]
        body = "".join(json.dumps(e.__dict__, sort_keys=True) + "\n" for e in kept)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix=FILE_NAME + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise


__all__ = ["FILE_NAME", "KEEP_KITS", "KitEntry", "KitLedger", "MAX_NAMES", "NAME_RE"]
