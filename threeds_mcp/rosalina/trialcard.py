"""The update-trial record on a card, read on the Mac, and what the person must do with the card (AU4a2).

The module writes `/3ds-mcp/link/update-trial` while a module update is open (AUTO-UPDATE-PLAN 4.4). If the console
stops with it there, the card holds the old module under one of four names and a wrong move (an install, a delete)
can destroy the only good copy. `advice` names the one safe move. This file only reads and prints; the person renames
the files, and no printed line deletes a module file.
"""

from __future__ import annotations

import ftplib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

REC_LEN = 84
REC_PATH = "3ds-mcp/link/update-trial"
REC_TMP_PATH = f"{REC_PATH}.tmp"
_MAGIC = b"UPT1"
_FNV_BASIS = 2166136261
_FNV_PRIME = 16777619

# Record states, byte 4: AUTO-UPDATE-PLAN 4.4 and `TrialState` in rosalina-mcp/src/core/trial.h. The file holds 1-5 and 7.
STATE_APPLIED = 1
STATE_PENDING = 2
STATE_ROLLBACK_OWED = 3
STATE_ROLLED_BACK = 4
STATE_STUCK = 5
STATE_APPLYING = 7
STATE_NAMES = {
    STATE_APPLIED: "APPLIED", STATE_PENDING: "PENDING", STATE_ROLLBACK_OWED: "ROLLBACK_OWED",
    STATE_ROLLED_BACK: "ROLLED_BACK", STATE_STUCK: "STUCK", STATE_APPLYING: "APPLYING",
}
_VERDICT_MAX = 2  # 0 none, 1 timer, 2 page

RECORD_PATH_TEXT = "/3ds-mcp/link/update-trial"
_MOVE = "rename rosalina.cxi to rosalina.cxi.bad (if that name is taken, rename the old one to rosalina.cxi.bad2 first)"
NAMES = ("cxi", "bak", "new", "bad")  # the keys of `advice`'s `shas`: rosalina.cxi, .bak, .new, .bad


@dataclass(frozen=True)
class Record:
    """A parsed 84-byte record."""

    state: int
    verdict: int
    boots: int
    new_build: int
    bak_build: int
    new_sha: str  # hex
    bak_sha: str  # hex


@dataclass(frozen=True)
class Found:
    """What the card holds for the record: `kind` none, damaged or record; `tmp` when the answer came from the `.tmp`."""

    kind: Literal["none", "damaged", "record"]
    record: Record | None = None
    tmp: bool = False
    both: bool = False  # the record and a `.tmp` are both there
    note: str = ""  # said next to a ``none``: a cut `.tmp` alone was left behind and the module drops it


def fnv1a(data: bytes) -> int:
    """32-bit FNV-1a, the record's checksum."""
    value = _FNV_BASIS
    for byte in data:
        value = ((value ^ byte) * _FNV_PRIME) & 0xFFFFFFFF
    return value


def parse(data: bytes) -> Record | None:
    """The record in `data`, or None when it is not a whole good one (length, magic, checksum, zero byte, state, verdict)."""
    if len(data) != REC_LEN or data[:4] != _MAGIC or data[7] != 0:
        return None
    if int.from_bytes(data[80:84], "little") != fnv1a(data[:80]):
        return None
    if data[4] not in STATE_NAMES or data[5] > _VERDICT_MAX:
        return None
    return Record(data[4], data[5], data[6], int.from_bytes(data[8:12], "little"), int.from_bytes(data[12:16], "little"),
                  data[16:48].hex(), data[48:80].hex())


def read_record(target) -> Found:
    """The record first, else the `.tmp`; `target` is an `install.Target`. A file that cannot be read is damaged, never none."""
    from threeds_mcp.rosalina import install  # late: install imports this module for its refusal

    answers: list[tuple[str, bytes | None]] = []  # None: the file is there and could not be read
    for path in (REC_PATH, REC_TMP_PATH):
        try:
            size = target.size(path)
            data = None if size is None else target.read(path)
        except (install.InstallError, OSError, *ftplib.all_errors):  # the file may be there: damaged, never "no record" (plan 4.4)
            answers.append((path, None))
            continue
        if data is not None:
            answers.append((path, data))
    if not answers:
        return Found("none")
    path, data = answers[0]
    record = None if data is None else parse(data)
    if record is None and path == REC_TMP_PATH and data is not None and len(answers) == 1:
        # The module drops a cut `.tmp` that stands alone and goes on as "no record" (trial.c); so does the Mac (m8).
        return Found("none", note=f"a cut {RECORD_PATH_TEXT}.tmp was left on the card; the module drops it by itself")
    return Found("record" if record else "damaged", record, tmp=path == REC_TMP_PATH, both=len(answers) == 2)


def _record_names(found: Found) -> str:
    """How the advice names "the record": the file, and the `.tmp` too when both are there."""
    if found.tmp:
        return f"{RECORD_PATH_TEXT}.tmp"
    return RECORD_PATH_TEXT + (f" (and {RECORD_PATH_TEXT}.tmp)" if found.both else "")


def describe(found: Found) -> str:
    """One line: the record's state and builds."""
    record = found.record
    if record is None:
        return "update record: damaged (it cannot be read as a whole record)"
    return (f"update record: state {STATE_NAMES[record.state]}, verdict {record.verdict}, boots {record.boots}, "
            f"new build {record.new_build}, old build {record.bak_build}")


def advice(found: Found, shas: Mapping[str, str | None], unreadable: tuple[str, ...] = ()) -> str:
    """What to do with the card, one text. `shas` maps `cxi`, `bak`, `new`, `bad` to the file's SHA-256 (hex) or None
    (absent or not readable; the unreadable names go in `unreadable`). The old module is the file whose hash is the
    record's `bak_sha`, wherever it is. First matching row of the brief's table wins; rows 1 to 8 beat an unreadable
    other file. No line deletes a module file."""
    rec = _record_names(found)
    delete = f"delete {rec}"
    record = found.record
    if record is None:
        return _row9(unreadable, "the record is damaged")
    old = record.bak_sha
    cxi, bak, new, bad = (shas.get(name) for name in NAMES)
    has_cxi = cxi is not None or "cxi" in unreadable
    if cxi == old and record.state == STATE_STUCK:
        return f"the old module is in place; {delete} and nothing else"  # row 1
    if record.state != STATE_STUCK and (cxi == old or (cxi == record.new_sha and old in (bak, new))):
        return ("nothing to do on the card: put it back and start the console. It finishes by itself, or waits for A or X "
                "on the MCP page")  # row 2
    if bak == old:  # rows 3, 4
        return (f"rename rosalina.cxi.bak to rosalina.cxi (the old module), then {delete}" if not has_cxi else
                f"{_MOVE}, then rename rosalina.cxi.bak to rosalina.cxi, then {delete}")
    if new == old:  # rows 5, 6
        tail = f"then rename rosalina.cxi.new to rosalina.cxi, then {delete}; never run the install: "
        return (f"rename rosalina.cxi.new to rosalina.cxi, then {delete}; never run the install: that file is the only good module"
                if not has_cxi else f"{_MOVE}, {tail}it would delete that file")
    if bad == old:  # rows 7, 8
        return (f"rename rosalina.cxi.bad to rosalina.cxi, then {delete}" if not has_cxi else
                f"rename rosalina.cxi to rosalina.cxi.bad2, then rosalina.cxi.bad to rosalina.cxi, then {delete}")
    return _row9(unreadable, "no file here is provably the old module")  # row 9


def _row9(unreadable: tuple[str, ...], why: str) -> str:
    named = f" (could not be read: {', '.join(f'rosalina.cxi.{n}' if n != 'cxi' else 'rosalina.cxi' for n in unreadable)})" if unreadable else ""
    return (f"{why}{named}. Copy /luma/sysmodules and /3ds-mcp/link to the Mac first; then delete the record and run the "
            "install with a build you trust")


def card_shas(target) -> tuple[dict[str, str | None], tuple[str, ...]]:
    """(SHA-256 of rosalina.cxi, .bak, .new and .bad by `NAMES` key (None when absent or unreadable), the unreadable keys).

    A file that cannot be read is named, never counted as absent and never as another file's hash."""
    import hashlib

    from threeds_mcp.rosalina import install

    names = {"cxi": install.MODULE, "bak": install.MODULE_BAK, "new": install.MODULE_NEW, "bad": install.MODULE_BAD}
    shas: dict[str, str | None] = {}
    unreadable = []
    for key, path in names.items():
        try:
            shas[key] = None if target.size(path) is None else hashlib.sha256(target.read(path)).hexdigest()
        except (install.InstallError, OSError, *ftplib.all_errors):
            shas[key] = None
            unreadable.append(key)
    return shas, tuple(unreadable)
