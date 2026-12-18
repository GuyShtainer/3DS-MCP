"""Which apps ``n3ds_explore`` may press buttons on (B2 plan section 5; Guy's decision of 2026-12-15: any accepted manifest).

Any app with an accepted manifest may be explored, if its title id is in the plain application category and its manifest
says ``kill_safe = true``. A console explore also needs the ``home_menu`` template, so a press that leaves the app can be
seen. An app whose manifest declares ``save_size > 0`` is backed up first (``backup_save``): the save is read to the run
folder through the existing rule-9 copy (reads only, no console write) and verified; no backup, no first press.
The emulator explore needs no backup.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.files.savecopy import save_copy
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.screens.templates import TemplateError
from threeds_mcp.server.results import Reason, Refused

HOME_MENU = "home_menu"  # the left-the-app template (saved at the HOME menu, hardware row HX-0)
APPLICATION_HIGH_WORD = 0x00040000  # platform 0004, category 0000: a normal application; anything else is a system title


class _Manifest(Protocol):
    title_id: str
    save_size: int
    kill_safe: bool


class _Templates(Protocol):
    def load(self, name: str) -> object: ...


def _refuse(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def _high_word(title_id: str) -> int | None:
    try:
        return int(title_id, 16) >> 32 if len(title_id) == 16 else None
    except ValueError:
        return None


def check_app(manifest: _Manifest, store: _Templates, *, console: bool) -> None:
    """Return when ``manifest`` may be explored; raise ``Refused`` (``bad_argument``) naming the first rule it fails.

    ``console`` is True for ``n3ds_explore`` (needs the ``home_menu`` template in ``store``), False for the emulator.
    """
    high = _high_word(manifest.title_id)
    if high != APPLICATION_HIGH_WORD:  # defence in depth: system apps, applets and modules carry a category bit up here
        raise _refuse("explore refuses a title outside the plain application category (system apps, applets and modules)")
    if not manifest.kill_safe:
        raise _refuse("explore needs kill_safe = true in the manifest")
    if console:
        try:
            store.load(HOME_MENU)
        except TemplateError as exc:
            raise _refuse(f"a console explore needs the {HOME_MENU} template (save it at the HOME menu with n3ds_template_save)") from exc


class _SaveFiles(Protocol):
    async def exists_many(self, paths: Sequence[str]) -> list[bool]: ...

    async def read_chunk(self, path: str, offset: int, count: int) -> bytes: ...


@dataclass(frozen=True)
class SaveBackup:
    """A verified backup: its folder and one ``(path, length, sha1)`` row per file copied."""

    folder: Path
    files: tuple[tuple[str, int, str], ...]


async def backup_save(files: _SaveFiles, manifest: Any, run_dir: Path, *, cap_bytes: int) -> SaveBackup | None:
    """Back up the save of a console explore target before its first press; return None when no save is declared.

    Reads only (the rule-9 ``save_copy``). Raises ``Refused`` when the manifest declares ``save_size > 0`` and the backup
    cannot be made or does not verify (no save path listed, no byte read, a copy failure); the caller sends no press then.
    """
    if manifest.save_size <= 0:
        return None
    try:
        copy = await save_copy(files, manifest, run_dir, cap_bytes=cap_bytes)
    except FilesFailed as exc:
        raise Refused(exc.reason, f"explore refused: the save backup failed ({exc.text})") from exc
    except Refused as exc:
        raise Refused(exc.reason, f"explore refused: the save backup could not be made ({exc.text})") from exc
    short = [f.path for f in copy.files if f.status == "copied" and f.tail == "one_byte_missing"]
    if short:
        raise _refuse(f"explore refused: the save backup of {', '.join(short)} is one byte short (Luma cannot return a trailing #, $, * or }})")
    rows = tuple((f.path, f.length, f.sha1) for f in copy.files if f.status == "copied" and f.sha1 is not None)
    if not rows or copy.total_bytes <= 0:
        raise _refuse("explore refused: the manifest declares a save but no save file could be backed up (list it in saves)")
    return SaveBackup(copy.folder, rows)
