"""The builds a module update may send: ``approved_builds.json`` beside this file, a tracked file.

A chat (``chatupdate.py``), the Terminal's ``update --apply`` and the guard app's update card each take a build only when this
list names its full SHA-256. A build is added by a person's commit, never by a tool. One row is
``{"build": 7, "sha256": "<64 hex>", "set": "launch-auto-pack", "frozen_key": "<64 hex>", "second_console": false}``;
``second_console`` true lets a chat put it on a second console after the first one has proven it (``chatupdate.py``).
A file that is not exactly that refuses every build.
"""

from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.rosalina import install

APPROVED_FILE = Path(__file__).with_name("approved_builds.json")
_KEYS = frozenset({"build", "sha256", "set", "frozen_key", "second_console"})
_HEX64 = re.compile(r"[0-9a-f]{64}")
_SET = re.compile(r"[a-z0-9][a-z0-9-]*")


class ApprovedError(Exception):
    """The list cannot be used; its text names the file by name only."""


@dataclass(frozen=True)
class Approved:
    build: int
    sha256: str
    set_name: str
    frozen_key: str
    second_console: bool


def _row(data: object) -> Approved:
    if not isinstance(data, dict) or set(data) != _KEYS:
        raise ValueError("a row has other keys than the five")
    build, sha, name, key, second = (data[k] for k in ("build", "sha256", "set", "frozen_key", "second_console"))
    if not (type(build) is int and build > 0 and type(second) is bool and isinstance(sha, str) and _HEX64.fullmatch(sha)
            and isinstance(key, str) and _HEX64.fullmatch(key) and isinstance(name, str) and _SET.fullmatch(name)):
        raise ValueError("a row has a value of another kind")
    return Approved(build, sha, name, key, second)


def load() -> tuple[Approved, ...]:
    """Every approved build, or ``ApprovedError``."""
    try:
        data = json.loads(APPROVED_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {"builds"} or not isinstance(data["builds"], list):
            raise ValueError("it is not one list named builds")
        rows = tuple(_row(item) for item in data["builds"])
        if len({row.sha256 for row in rows}) != len(rows):
            raise ValueError("one SHA-256 is listed twice")
    except (OSError, ValueError, RecursionError) as exc:
        raise ApprovedError(f"the list of approved builds ({APPROVED_FILE.name}) cannot be used") from exc
    return rows


def by_sha(sha256: str) -> Approved | None:
    """The row of exactly this SHA-256, or None."""
    return next((row for row in load() if row.sha256 == sha256.lower()), None)


def folders(entry: Approved) -> list[tuple[Path, install.Build]]:
    """The folders under ``rosalina-mcp/out/sets/`` that hold exactly this build, each with what it loads as."""
    found: list[tuple[Path, install.Build]] = []
    with contextlib.suppress(OSError):
        for folder in sorted((install.DEFAULT_BUILD_DIR / "sets").iterdir()):
            try:
                build = install.load_build(folder, False, entry.set_name)
            except (install.InstallError, OSError, ValueError):
                continue
            if build.sha256 == entry.sha256 and build.build_number == entry.build:
                found.append((folder, build))
    return found
