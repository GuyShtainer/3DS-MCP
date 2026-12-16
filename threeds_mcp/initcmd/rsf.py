"""A small line reader for the makerom RSF (B1 plan 2.1). Production code; the test-only ``parse_rsf`` stays untouched.

Fields read: BasicInfo.Title, TitleInfo.Category and UniqueId, SystemControlInfo.SaveDataSize and CpuSpeed,
AccessControlInfo.EnableL2Cache and CanAccessCore2. ``$(VAR)`` is expanded from ``values`` (the caller puts the makerom ``-D``
defines first, then the Makefile's); an unresolved one makes that field unknown (in ``unknown``, value None), never a guess.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.initcmd.makefile import expand
from threeds_mcp.initcmd.model import InitRefused, _Unknown

MAX_RSF_BYTES = 1 << 20
_KEY = re.compile(r"^(\s*)([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)$")
_SIZE = re.compile(r"^(\d+)\s*([KkMm])?[Bb]?$")


@dataclass(frozen=True)
class RsfFacts:
    """The RSF's facts. A field that is absent is None (Category: ``Application``, makerom's default; the bools: False);
    one that is present but unresolved is None and named in ``unknown``."""

    title: str | None
    category: str | None
    unique_id: int | None
    save_size: int | None
    cpu_804: bool | None
    l2: bool | None
    core2: bool | None
    unknown: frozenset[str]


def title_id_from_unique(uid: int) -> str:
    """The 16-digit title id makerom builds from a UniqueId: high half 00040000, low half ``uid << 8``."""
    return f"00040000{(uid << 8) & 0xFFFFFFFF:08X}"


def _clean(value: str) -> str:
    value = value.strip()
    if value[:1] in "\"'":
        q = value[0]
        end = value.find(q, 1)
        return value[1:end] if end > 0 else value[1:]
    return value.split("#", 1)[0].strip()


def _size(text: str) -> int | None:
    m = _SIZE.match(text.strip())
    if not m:
        return None
    unit = (m.group(2) or "").upper()
    return int(m.group(1)) * {"": 1, "K": 1 << 10, "M": 1 << 20}[unit]


def _int(text: str) -> int | None:
    try:
        return int(text.strip(), 0)
    except ValueError:
        return None


def parse_rsf(text: str, values: Mapping[str, str]) -> RsfFacts:
    """Read RSF ``text`` (see module doc)."""
    fields: dict[tuple[str, str], str] = {}
    section = ""
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _KEY.match(raw)
        if not m:
            continue
        indent, key, rest = len(m.group(1)), m.group(2), m.group(3)
        if indent == 0:
            section = key
            continue
        fields.setdefault((section, key), rest)
    unknown: set[str] = set()

    def get(sec: str, key: str) -> str | None:
        raw = fields.get((sec, key))
        if raw is None:
            return None
        val = expand(_clean(raw), values)
        if isinstance(val, _Unknown):
            unknown.add(key)
            return None
        return val

    def flag(sec: str, key: str) -> bool | None:
        val = get(sec, key)
        if val is None:
            return None if key in unknown else False
        return val.strip().lower() == "true"

    uid_text = get("TitleInfo", "UniqueId")
    size_text = get("SystemControlInfo", "SaveDataSize")
    speed = get("SystemControlInfo", "CpuSpeed")
    category = get("TitleInfo", "Category")
    return RsfFacts(
        title=get("BasicInfo", "Title"),
        category=category if category is not None or "Category" in unknown else "Application",
        unique_id=_int(uid_text) if uid_text is not None else None,
        save_size=_size(size_text) if size_text is not None else None,
        cpu_804=(speed.strip().startswith("804") if speed is not None else (None if "CpuSpeed" in unknown else False)),
        l2=flag("AccessControlInfo", "EnableL2Cache"),
        core2=flag("AccessControlInfo", "CanAccessCore2"),
        unknown=frozenset(unknown),
    )


def read_rsf(path: Path, values: Mapping[str, str]) -> RsfFacts:
    """Read the RSF at ``path`` (a regular file of at most 1 MiB); ``InitRefused`` when it cannot be read."""
    try:
        if not path.is_file() or path.stat().st_size > MAX_RSF_BYTES:
            raise InitRefused("rsf", "the RSF is not a regular file of at most 1 MiB")
        data = path.read_bytes()
    except OSError as exc:
        raise InitRefused("rsf", f"cannot read the RSF ({exc.strerror or 'error'})") from exc
    return parse_rsf(data.decode("utf-8", errors="replace"), values)
