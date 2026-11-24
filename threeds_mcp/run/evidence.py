"""Where a kit tool saves raw evidence (KIT-PLAN R7).

A run's raw output (debug output, crash reports, register sets, stack bytes, memory reads, shots, audio, counters)
lands in that run's folder, never in a tracked file or a reply. ``evidence_path`` is the one way to get the path: it
refuses a folder inside a git work tree and creates folders 0700.
"""

from __future__ import annotations

import os
import re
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
    for directory in (folder, folder / kind):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    return folder / kind / name
