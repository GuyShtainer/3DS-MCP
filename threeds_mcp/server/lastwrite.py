"""The note of the last write (UN-U3c-1b): what the newest write to a console was, kept on this Mac for the recovery checks.

One file per console folder, two slots: ``file`` (the card) and ``title`` (installed programs). It is written before the write it
describes, so a write that ends UNKNOWN is described whatever happened to it. A write that cannot be described is noted as not
known, never left as the write before it. The file never goes into a tool's answer.
"""

from __future__ import annotations

import contextlib
import enum
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from threeds_mcp.config import console_state_dir, current_console_id

LAST_WRITE_FILE = "last-write.json"
FILE_SLOT, TITLE_SLOT = "file", "title"
SLOTS = (FILE_SLOT, TITLE_SLOT)
NONE_YET, UNKNOWN_WRITE, PUT, INSTALL, DELETE = "none", "unknown", "put", "install", "delete"


class NotAWrite(enum.Enum):
    """The type of ``NOT_A_WRITE``: a call with an effect that writes nothing a check looks at (a launch, an arm, a close)."""

    NOT_A_WRITE = "not a write"


NOT_A_WRITE: Final = NotAWrite.NOT_A_WRITE
Wrote = Callable[[], None] | NotAWrite
_LOCK = threading.Lock()  # a folder copy's own thread and a tool call may write at once: one read-change-replace at a time


def here() -> Path:
    """The folder of the console the code runs for."""
    return console_state_dir(current_console_id())


def _slot(what: str, **facts: Any) -> dict[str, Any]:
    return {"t": time.time(), "what": what, **facts}


def read(folder: Path) -> dict[str, dict[str, Any]]:
    """Both slots. Raises ``OSError`` when the file is absent or cannot be read, ``ValueError`` when it is damaged."""
    try:
        data = json.loads((folder / LAST_WRITE_FILE).read_text(encoding="utf-8"))
    except RecursionError as error:
        raise ValueError("the note of the last write is damaged") from error
    if not isinstance(data, dict):
        raise ValueError("the note of the last write is damaged")
    for name in SLOTS:
        slot = data.get(name)
        if not isinstance(slot, dict) or not isinstance(slot.get("t"), float) or not isinstance(slot.get("what"), str):
            raise ValueError("the note of the last write is damaged")
    return {name: data[name] for name in SLOTS}


def _replace(folder: Path, slots: dict[str, dict[str, Any]]) -> None:
    """Write the whole file: a temp name of this writer's own, fsync, rename, fsync of the folder."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = folder / f"{LAST_WRITE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(slots))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, folder / LAST_WRITE_FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    folder_fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(folder_fd)
    finally:
        os.close(folder_fd)


def _note(folder: Path, changed: dict[str, dict[str, Any]]) -> None:
    with _LOCK:
        try:
            slots = read(folder)
        except (OSError, ValueError):  # what the other slot held is lost: it reads as not known, never as "nothing written yet"
            slots = {name: _slot(UNKNOWN_WRITE, why="the note before this one could not be read") for name in SLOTS}
        _replace(folder, {**slots, **changed})


def note_put(folder: Path, path: str, sha256: str, size: int) -> None:
    """The file at ``path`` (the console's form) is about to get these bytes."""
    _note(folder, {FILE_SLOT: _slot(PUT, path=path, sha256=sha256, size=size)})


def note_title(folder: Path, kind: str, title_id: int, old: int | None, new: int | None) -> None:
    """A title is about to be installed or deleted (``kind``). ``old`` is its version before (None: not there), ``new`` the one an
    install brings."""
    _note(folder, {TITLE_SLOT: _slot(kind, title_id=title_id, old=old, new=new)})


def note_unknown(folder: Path, slot: str, what: str) -> None:
    """A write is about to go out that no check can look for: ``slot`` reads as not known from here."""
    _note(folder, {slot: _slot(UNKNOWN_WRITE, why=what)})


def note_both_unknown(folder: Path, what: str) -> None:
    """``note_unknown`` for both slots in one replace."""
    _note(folder, {name: _slot(UNKNOWN_WRITE, why=what) for name in SLOTS})


def begin(folder: Path) -> None:
    """Say "nothing written yet" in both slots when there is no file. A file that is there, damaged or not, is left as it is."""
    with _LOCK:
        path = folder / LAST_WRITE_FILE
        if path.exists() or path.is_symlink():
            return
        _replace(folder, {name: _slot(NONE_YET) for name in SLOTS})


__all__ = ["DELETE", "FILE_SLOT", "INSTALL", "LAST_WRITE_FILE", "NONE_YET", "NOT_A_WRITE", "PUT", "SLOTS", "TITLE_SLOT", "UNKNOWN_WRITE",
           "NotAWrite", "Wrote", "begin", "here", "note_both_unknown", "note_put", "note_title", "note_unknown", "read"]
