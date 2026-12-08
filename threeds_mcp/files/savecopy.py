"""The rule-9 save copy (PLAN 5.6, 7.2): every path in a manifest's ``saves``, ``optional_saves`` and ``backup``
(and nothing else) is read with vFile into ``<run>/save-copy/``, with a SHA-1 per file.

Order: (1) every path is checked with ``exists`` before any byte is read (a missing required file is REFUSED
``SAVE_MISSING``); (2) each file is read in chunks of at most ``cap_bytes``, one
transfer (one meter) per chunk, and the running total is held to ``save_copy_kib`` WHILE reading (FAILED
``SAVE_TOO_LARGE``): Luma's ``stat`` has no size (tio.c), so nothing is judged before the bytes are read. A file is written (temp + rename) only after it verified; a stop removes the whole
new folder, and an earlier copy is never overwritten. ``copy.json`` marks a copy that finished. The app is not running and only files are read: no input, no latch.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from threeds_mcp.files.paths import basename
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.files.vfile import tail_status
from threeds_mcp.server.deadlines import SAVE_COPY_MAX_DEADLINE_S, SAVE_COPY_PER_FILE_S, save_copy_deadline_s
from threeds_mcp.server.results import Reason, Refused

FOLDER_NAME = "save-copy"
EXISTS_BATCH = 16  # SdFiles.MAX_STAT_BATCH
PER_FILE_EXTRA_S = SAVE_COPY_PER_FILE_S
REHASH_LIMIT_BYTES = 64 * 1024 * 1024  # rehash has no manifest bound; this is the schema's largest save_copy_kib


def _failed(code: str, text: str) -> FilesFailed:
    """A FAILED row: the reason is the new ``Reason`` member when the enum has it; the text always starts with the code."""
    return FilesFailed(f"{code}: {text}", Reason[code])


class _Files(Protocol):
    """The part of ``SdFiles`` the copy uses."""

    async def exists_many(self, paths: Sequence[str]) -> list[bool]: ...

    async def read_chunk(self, path: str, offset: int, count: int) -> bytes: ...


@dataclass(frozen=True)
class CopiedFile:
    """One manifest path: copied, or an optional save that did not exist."""

    path: str
    status: Literal["copied", "missing_optional"]
    sha1: str | None
    length: int
    tail: str = "unverifiable"  # one_byte_missing (the data ends in #, $, * or }, so a byte Luma cannot return is missing) or unverifiable

@dataclass(frozen=True)
class SaveCopy:
    """The result: one entry per manifest path (saves, optional_saves, backup order), the bytes copied, the folder."""

    files: tuple[CopiedFile, ...]
    total_bytes: int
    folder: Path


def _new_folder(root: Path) -> Path:
    """A fresh ``<root>/<seq>-<utc>/``: never an existing folder, so an earlier copy (the rule-9 backup) is never touched."""
    root.mkdir(parents=True, exist_ok=True)
    seq = 1 + sum(1 for entry in root.iterdir() if entry.is_dir())
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    while True:
        folder = root / f"{seq:03d}-{stamp}"
        try:
            folder.mkdir(exist_ok=False)
        except FileExistsError:
            seq += 1
            continue
        return folder


def _write_atomic(target: Path, data: bytes) -> None:
    """Write ``target`` as ``target.part`` then rename it: a crash never leaves a truncated file under its real name."""
    part = target.with_name(target.name + ".part")
    part.write_bytes(data)
    os.replace(part, target)


def write_new_file(target: Path, data: bytes) -> bool:
    """Keep ``data`` as ``target`` without ever replacing a file: make the parent folder, write ``target.part``, check its size,
    rename it. Returns False when ``target`` already holds the same bytes (nothing is written), True when it was written.
    Raises ``FileExistsError`` when ``target`` exists with other bytes, and ``OSError`` when the write or the size check fails;
    the ``.part`` left by a failed write is removed first (a failed clean-up never hides the real error)."""
    target.parent.mkdir(exist_ok=True)
    if target.exists():
        if target.read_bytes() == data:
            return False
        raise FileExistsError(str(target))
    part = target.with_name(target.name + ".part")
    try:
        part.write_bytes(data)
        if part.stat().st_size != len(data):
            raise OSError("the saved file is not the size written")
        os.replace(part, target)
    except OSError:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        raise
    return True


def deadline_s(total_bytes: int, cap_bytes: int, file_count: int) -> float:
    """The tool deadline: ``ceil(total / cap)`` transfers of 30 s each, plus 10 s per file (PLAN 5.6)."""
    return save_copy_deadline_s(total_bytes, cap_bytes, file_count)


def check_fits_a_lease(manifest: Any, cap_bytes: int) -> None:
    """Raise ``Refused(SAVE_TOO_LARGE)`` before anything is sent when the copy's deadline would pass
    ``SAVE_COPY_MAX_DEADLINE_S`` (so it could never run inside a lease and the machine lock's idle release)."""
    required, optional = manifest_paths(manifest)
    wanted = deadline_s(int(manifest.save_copy_kib) * 1024, cap_bytes, len(required) + len(optional))
    if wanted > SAVE_COPY_MAX_DEADLINE_S:
        raise Refused(
            Reason.SAVE_TOO_LARGE,
            f"SAVE_TOO_LARGE: copying up to {manifest.save_copy_kib} KiB at {cap_bytes} bytes per transfer would need "
            f"{wanted:.0f} s, over the {SAVE_COPY_MAX_DEADLINE_S:.0f} s a copy may take; lower save_copy_kib in the manifest "
            "or copy the files by hand with n3ds_get",
        )


def manifest_paths(manifest: Any) -> tuple[list[str], list[str]]:
    """``(required, optional)``: ``saves`` + ``backup`` are required, ``optional_saves`` may be missing."""
    required = [*manifest.saves, *manifest.backup]
    return required, list(manifest.optional_saves)


async def _stream(
    files: _Files, path: str, cap_bytes: int, limit: int, sink: Callable[[bytes], None]
) -> int:
    """Read ``path`` to its end in chunk transfers, feeding ``sink``; returns the length read.

    Stops with TOO_LARGE once more than ``limit`` bytes would be read.
    """
    offset = 0
    while True:
        want = min(cap_bytes, limit - offset + 1)  # one byte past the bound proves "over"
        chunk = await files.read_chunk(path, offset, want)
        offset += len(chunk)
        if offset > limit:
            raise _failed("SAVE_TOO_LARGE", f"{path} is larger than the copy bound of {limit} bytes")
        sink(chunk)
        if len(chunk) < want:
            break
    return offset


async def save_copy(files: _Files, manifest: Any, run_dir: Path, *, cap_bytes: int) -> SaveCopy:
    """Copy the manifest's saves, optional saves and backup files into ``run_dir/save-copy`` (see the module text)."""
    required, optional = manifest_paths(manifest)
    wanted = [*required, *optional]
    if not wanted:
        return SaveCopy((), 0, Path(run_dir) / FOLDER_NAME)
    bound = int(manifest.save_copy_kib) * 1024
    if bound <= 0:
        raise Refused(Reason.BAD_ARGUMENT, "the manifest lists saves but has no save_copy_kib (the bound of the copy)")
    if cap_bytes <= 0:
        raise Refused(Reason.BAD_ARGUMENT, "the transfer cap is zero")
    # 1. exists first: nothing is read until every path is known.
    found: list[bool] = []
    for start in range(0, len(wanted), EXISTS_BATCH):
        found += await files.exists_many(wanted[start : start + EXISTS_BATCH])
    present = dict(zip(wanted, found, strict=True))
    missing = [path for path in required if not present[path]]
    if missing:
        raise Refused(Reason.SAVE_MISSING, "SAVE_MISSING: nothing was read; missing " + ", ".join(missing))
    # 2. read, verify, write, into a folder of its own; any failure removes that folder (no partial copy stays).
    folder = _new_folder(Path(run_dir) / FOLDER_NAME)
    try:
        copied: list[CopiedFile] = []
        total = 0
        for index, path in enumerate(wanted):
            if not present[path]:
                copied.append(CopiedFile(path, "missing_optional", None, 0))
                continue
            digest, parts = hashlib.sha1(), []  # noqa: S324 - a checksum for comparison, not security

            def sink(chunk: bytes, digest: Any = digest, parts: list[bytes] = parts) -> None:
                digest.update(chunk)
                parts.append(chunk)

            length = await _stream(files, path, cap_bytes, bound - total, sink)
            _write_atomic(folder / f"{index:02d}-{basename(path)}", b"".join(parts))
            total += length
            copied.append(CopiedFile(path, "copied", digest.hexdigest(), length, tail_status(b"".join(parts))))
        rows = [
            {"path": f.path, "status": f.status, "sha1": f.sha1, "length": f.length, "tail": f.tail}
            for f in copied
        ]
        _write_atomic(folder / "copy.json", json.dumps({"files": rows, "total_bytes": total}, indent=1).encode())
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return SaveCopy(tuple(copied), total, folder)


async def rehash(files: _Files, paths: Sequence[str], *, cap_bytes: int) -> dict[str, tuple[str, int] | None]:
    """``{path: (sha1, length)}`` of each path read now by the same chunked read; None for a path that is missing."""
    result: dict[str, tuple[str, int] | None] = {}
    for path in paths:
        if not (await files.exists_many([path]))[0]:
            result[path] = None
            continue
        digest = hashlib.sha1()  # noqa: S324
        length = await _stream(files, path, cap_bytes, REHASH_LIMIT_BYTES, digest.update)
        result[path] = (digest.hexdigest(), length)
    return result
