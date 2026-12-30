"""The acceptance record (R2-m6): which widening digest of which manifest a human said yes to.

``<state dir>/manifests-accepted.json`` (mode 0600, written atomically). A manifest whose widening digest
is not recorded is *pending*; deleting the file re-asks for everything. Only an explicit guard ``confirm``
yes is recorded.

Limits, stated plainly: the record is protected by its owner and mode (ignored unless owned by this user and
not group- or world-writable) and by an flock around every update, but any process running as the SAME user can
still write a valid record, because the digest algorithm is public. The control against that is the fence that
keeps the assistant's own tools away from the state directory, not this file (W1-8).
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threeds_mcp.guard import MAX_QUESTION
from threeds_mcp.files.paths import is_under, key as path_key
from threeds_mcp.manifests.schema import PROBE_TREE, WIDENING_FIELDS, ManifestModel

ACCEPTED_FILE = "manifests-accepted.json"
MAX_RECORD_BYTES = 1024 * 1024
# The guard shows a confirm question cut to this many characters (guard.MAX_QUESTION). A question
# longer than this would be shown cut, so such a manifest is refused instead (W1-6): fail closed, never truncate.
GUARD_QUESTION_MAX = MAX_QUESTION
QUESTION_TOO_LARGE = "manifest too large to confirm at the guard; shrink it"
VERSION = 1
LOCK_FILE = f".{ACCEPTED_FILE}.lock"


@dataclass(frozen=True)
class AcceptOutcome:
    """Whether ``accept`` recorded a yes. ``reason`` says why not."""

    accepted: bool
    reason: str = ""


def probe_tree_paths(model: ManifestModel) -> list[str]:
    """Paths of ``model``'s transient / backup / saves / writable / optional_saves lists that lie under the probe tree
    (Phase 3 PLAN 3.7, M4): such a manifest is refused at parse and never recorded as accepted."""
    root = path_key(PROBE_TREE)
    lists = (model.transient, model.backup, model.saves, model.writable, model.optional_saves)
    return [path for entries in lists for path in entries if is_under(path_key(path).rstrip("/"), root)]


def _show(value: Any) -> str:
    """``value`` in full, on one line (the guard window is one line)."""
    return json.dumps(value, sort_keys=True, separators=(", ", ": "))


def changed_fields(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """Names of the widening fields that differ from the accepted snapshot (all of them when none is accepted). A field a
    snapshot leaves out (``probe``, when the manifest has none) counts as absent, not as a value: gaining or losing it is a
    change, and a field absent from both is no change."""
    if old is None:
        return [key for key in WIDENING_FIELDS if key in new]
    return [key for key in WIDENING_FIELDS if (key in old) != (key in new) or old.get(key) != new.get(key)]


_APP_LISTS = ("saves", "optional_saves", "backup", "transient")


def _reads_outside(model: ManifestModel, fields: list[str]) -> bool:
    """HF-AF: True when the manifest has an ``app_folder`` and either it changed or a changed list holds a path below it."""
    if not model.app_folder:
        return False
    if "app_folder" in fields:
        return True
    root = path_key(model.app_folder)
    return any(is_under(path_key(path).rstrip("/"), root) for key in _APP_LISTS if key in fields for path in model.widening[key])


def question_for(model: ManifestModel, old: dict[str, Any] | None) -> str:
    """The guard question: names the manifest and lists, in full, the widening fields that changed (all on first sight).

    Never cut: the caller compares its length with :data:`GUARD_QUESTION_MAX` and refuses when it does not fit.
    """
    fields = changed_fields(old, model.widening)
    head = (
        f"Accept manifest '{model.name}' (title {model.title_id}, process {model.process_name})? "
        + ("First time seen." if old is None else "Its safety-relevant fields CHANGED since you accepted it.")
        + " It lets the assistant use these:"
    )
    lines = []
    if "max_hold_ms" in fields and model.max_hold_ms:
        lines.append(
            f"HOLDS KEYS: the assistant may HOLD buttons, the circle pad and the touch screen in this app for up to {model.max_hold_ms / 1000:.1f} seconds"
        )
    if _reads_outside(model, fields):
        folder = _show(model.app_folder + "/")
        lines.append(f"READS OUTSIDE /3ds: {folder} (this app's own folder; the saves listed there become readable)")
    for key in fields:
        if key not in model.widening:  # the field was removed (e.g. ``probe``)
            lines.append(f"- {key}: {_show(old[key]) if old else 'none'}  ->  removed")
        elif old is None or key not in old:
            lines.append(f"- {key}: {_show(model.widening[key])}")
        else:
            lines.append(f"- {key}: {_show(old[key])}  ->  {_show(model.widening[key])}")
    return head + " " + " | ".join(lines)


class AcceptanceStore:
    """Reads and atomically writes the acceptance record in ``state_dir``."""

    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / ACCEPTED_FILE
        self.note = ""  # why the record was ignored, when it was

    def load(self) -> dict[str, dict[str, Any]]:
        """The accepted entries by manifest name; a missing, unsafe or corrupt record reads as empty (all pending)."""
        self.note = ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            return {}
        except OSError:
            self.note = "acceptance record ignored (unreadable, or a link)"
            return {}
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECORD_BYTES:
                self.note = "acceptance record ignored (not a plain file, or too large)"
                return {}
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                self.note = "acceptance record ignored (not owned by you, or writable by others)"
                return {}
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(MAX_RECORD_BYTES + 1)
        except OSError:
            self.note = "acceptance record unreadable"
            return {}
        finally:
            os.close(fd)
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            self.note = "acceptance record ignored (corrupt)"
            return {}
        entries = document.get("manifests") if isinstance(document, dict) else None
        if not isinstance(entries, dict) or document.get("version") != VERSION:
            self.note = "acceptance record ignored (unknown format)"
            return {}
        return {
            name: entry
            for name, entry in entries.items()
            if isinstance(name, str) and isinstance(entry, dict) and isinstance(entry.get("widening_digest"), str)
            and isinstance(entry.get("widening"), dict) and entry.get("answer") == "yes"
        }  # fmt: skip

    def record(self, model: ManifestModel, answer: str = "yes", by: str = "") -> None:
        """Record ``answer`` for ``model``'s current digests; ``by`` names who answered when it was not the owner.

        Read-modify-write under an exclusive flock, so two servers cannot lose each other's entry; the file is
        replaced atomically with mode 0600.
        """
        if probe_tree_paths(model):  # belt and braces: parse_manifest refuses these, a hand-built model must not be recorded
            raise ValueError(f"manifest {model.name} names probe-folder paths in a write, copy or transient list; not recorded")
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            entries = self.load()
            entries[model.name] = {
                "digest": model.digest,
                "widening_digest": model.widening_digest,
                "widening": model.widening,
                "answer": answer,
                "accepted_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                **({"by": by} if by else {}),
            }
            self._write({"version": VERSION, "manifests": entries})
        finally:
            os.close(lock_fd)  # closing releases the flock

    def _write(self, document: dict[str, Any]) -> None:
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = directory / f".{ACCEPTED_FILE}.{os.getpid()}.tmp"
        payload = json.dumps(document, indent=2, sort_keys=True).encode()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            temp.unlink(missing_ok=True)
            fd = os.open(temp, flags, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fchmod(handle.fileno(), 0o600)
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise


def _is_regular(mode: int) -> bool:
    return stat.S_ISREG(mode)
