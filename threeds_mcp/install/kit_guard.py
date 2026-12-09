"""The kit app's install guard (KIT-PLAN R5.1, K10-3b): no CIA goes over the kit app's title id unless its SHA-256 is reviewed.

``kitapp/REVIEWED-HASHES.txt`` is tracked, and only the K10 security review's commit changes it. One line per reviewed build::

    <sha256> <git commit of kitapp/> <build id> <review file>

Blank lines and ``#`` lines are comments. The file is empty of hashes until the second K10-0 read. Fail closed: a missing, unreadable
or malformed file reviews nothing, so every install over the kit title is REFUSED ``kit_hash_unreviewed``.

``check_review_files`` is the machine check of S7: each line's review file exists under ``docs/rosalina-mcp/reviews/`` and holds
the line's SHA-256, the line ``C10 scan: no secure-value hit`` and the line ``test_kitapp_rsf: passed``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parents[2]
HASHES_FILE = REPO / "kitapp" / "REVIEWED-HASHES.txt"
REVIEWS_DIR = REPO / "docs" / "rosalina-mcp" / "reviews"

#: The kit app's title id: 0x0004000000000000 | (unique id 0xF3DE8 << 8), the id kept in ``kitapp/Makefile`` (APP_UNIQUE_ID);
#: ``test_kit_install_guard`` ties the two. ``build_link_title_tools(kit_title_id=...)`` overrides it (tests, the doctor).
KIT_TITLE_ID: int | None = 0x000400000F3DE800

SCAN_LINE = "C10 scan: no secure-value hit"
RSF_LINE = "test_kitapp_rsf: passed"
_SHA = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_BUILD = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_REVIEW_FILE = re.compile(r"[A-Za-z0-9._-]{1,96}\.md")


class ReviewedHash(NamedTuple):
    sha256: str
    commit: str
    build_id: str
    review_file: str


class HashFileError(ValueError):
    """A line of ``REVIEWED-HASHES.txt`` is not in the four-field format."""


def parse_lines(text: str) -> list[ReviewedHash]:
    rows: list[ReviewedHash] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(" ")
        if len(parts) != 4 or not (_SHA.fullmatch(parts[0]) and _COMMIT.fullmatch(parts[1]) and _BUILD.fullmatch(parts[2]) and _REVIEW_FILE.fullmatch(parts[3])):
            raise HashFileError(f"line {number}: want '<sha256 lower case> <git commit> <build id> <review file>.md', one space apart")
        rows.append(ReviewedHash(*parts))
    return rows


def load_reviewed(path: Path = HASHES_FILE) -> frozenset[str]:
    """The reviewed SHA-256s. A file that cannot be read or whose any line is bad reviews nothing (fail closed)."""
    try:
        return frozenset(row.sha256 for row in parse_lines(path.read_text(encoding="ascii")))
    except (OSError, ValueError):
        return frozenset()


def check_install(title_id: int, sha256: str, *, kit_title_id: int | None = None, reviewed: Iterable[str] | None = None) -> str | None:
    """None when the install may go on; else the REFUSED text (``kit_hash_unreviewed``). Only a CIA over the kit title is checked."""
    kit = KIT_TITLE_ID if kit_title_id is None else kit_title_id
    if kit is None or title_id != kit:
        return None
    ok = load_reviewed() if reviewed is None else frozenset(reviewed)
    if sha256.lower() in ok:
        return None
    return (f"this CIA ({sha256[:12]}...) is the kit app's title but its SHA-256 is not in kitapp/REVIEWED-HASHES.txt; "
            "only a build the security review passed is installed; nothing was sent")


def check_review_files(rows: Iterable[ReviewedHash], reviews: Path = REVIEWS_DIR) -> list[str]:
    """The S7 machine check: a list of faults, empty when every line's review file names it."""
    faults: list[str] = []
    for row in rows:
        path = reviews / row.review_file
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            faults.append(f"{row.sha256[:12]}: review file {row.review_file} is not under {reviews.name}/")
            continue
        text = "\n".join(lines)
        if row.sha256 not in text:
            faults.append(f"{row.sha256[:12]}: {row.review_file} does not hold the SHA-256")
        for want in (SCAN_LINE, RSF_LINE):
            if want not in (line.strip() for line in lines):
                faults.append(f"{row.sha256[:12]}: {row.review_file} has no line '{want}'")
    return faults


__all__ = ["HASHES_FILE", "KIT_TITLE_ID", "REVIEWS_DIR", "HashFileError", "ReviewedHash", "check_install", "check_review_files", "load_reviewed", "parse_lines"]
