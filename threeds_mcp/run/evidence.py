"""Where a kit tool saves raw evidence (KIT-PLAN R7).

A run's raw output (debug output, crash reports, register sets, stack bytes, memory reads, shots, audio, counters)
lands in that run's folder, never in a tracked file or a reply. ``evidence_path`` is the one way to get the path: it
refuses a folder inside a git work tree and creates folders 0700.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class EvidenceRefused(Exception):
    """The evidence path is not allowed."""


def _inside_git_tree(path: Path) -> bool:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return True
    return False


def evidence_path(run: object, kind: str, name: str) -> Path:
    """Return ``<run folder>/<kind>/<name>``, its folders created 0700.

    ``run`` is a ``RunInfo`` (or anything with a ``folder`` attribute) or the folder itself. Refused when the run
    folder is inside a git work tree, or ``kind`` or ``name`` is not one plain path part.
    """
    folder = Path(getattr(run, "folder", run)).resolve()  # type: ignore[arg-type]
    for part in (kind, name):
        if not _SAFE.match(part) or part in {".", ".."}:
            raise EvidenceRefused(f"{part!r} is not a plain file or folder name")
    if _inside_git_tree(folder):
        raise EvidenceRefused("the run folder is inside a git work tree")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(folder)
    sub = folder / kind
    if sub.is_symlink():
        raise EvidenceRefused(f"{kind!r} in the run folder is a link")
    sub.mkdir(mode=0o700, exist_ok=True)
    _private_dir(sub)
    target = sub / name
    if target.is_symlink():
        raise EvidenceRefused(f"{name!r} in the {kind!r} folder is a link")
    return target


def _private_dir(directory: Path) -> None:
    """chmod 0700 a folder without following a link at its name (a link is refused)."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise EvidenceRefused(f"{directory.name!r} is not a plain folder: {exc.strerror}") from exc
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def write_evidence(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` (from ``evidence_path``) 0600, never through a link at the name (``OSError`` otherwise)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
