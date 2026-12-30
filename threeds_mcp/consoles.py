"""The set of consoles on this Mac (MULTI-CONSOLE 2.1): which ids exist, which are enabled, what is wrong with the set.

A console is *configured* when its folder holds a ``console.toml`` with a host, and *enabled* when it is configured, holds a
32-byte link key and its ``console.toml`` does not say ``enabled = false``. Only enabled consoles get a slot (MC-1b1); a
disabled one is never contacted by an MCP tool. ``audit`` is the start-up check: two enabled ids on one host get
``CONSOLE_HOST_DUPLICATE``, two ids on one key get ``KEY_SHARED``, and in both cases neither gets a slot until a human
fixes the files. The messages name ids only, never a host or a key.

Stray state (N8, R2-N8): ``scan_state`` reads every latch, ledger, ``release-pending.json`` and ``radio-off.json`` under
``<state>/consoles/*/`` (and ``latch*.json`` of ``n1``), plus ``<state>/groups/*.json``, enabled or not. A record that holds
a latch on a disabled or unknown id blocks enabling that id; a file that does not parse is a latch ("state file unreadable").
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp import config
from threeds_mcp.config import ConfigError, ONE_CONSOLE_ID
from threeds_mcp.server.lastwrite import LAST_WRITE_FILE
from threeds_mcp.server.latchfiles import FTP_OPEN_PREFIX
from threeds_mcp.server.latchlog import HISTORY_FILE
from threeds_mcp.server.results import Reason

STATE_RECORDS = ("latch.json", "latch-pending.json", "unknown-pending.json", "release-pending.json", "radio-off.json",
                 "radio-off.json.bad", "power-off.json",
                 "power-off.json.bad", HISTORY_FILE, LAST_WRITE_FILE)
LEDGER_RECORD = "unknown-pending.json"
GROUPS_FOLDER = "groups"
UNREADABLE = "state file unreadable"


@dataclass(frozen=True)
class Problem:
    """One thing wrong with the set of consoles. ``reason`` is None for a console file that cannot be read at all."""

    reason: Reason | None
    ids: tuple[str, ...]
    text: str


@dataclass(frozen=True)
class Audit:
    """The result of ``audit``: the ids that may get a slot, and what kept the others out."""

    slots: tuple[str, ...]
    problems: tuple[Problem, ...]


@dataclass(frozen=True)
class StateRecord:
    """One state file found by ``scan_state``. ``console_id`` is None for a group file. ``latched`` is true when the
    file says something is unresolved (or cannot be read); ``reason`` is the text to show."""

    console_id: str | None
    name: str
    latched: bool
    reason: str


def _toml_data(console_id: str) -> dict[str, object] | None:
    """The parsed ``console.toml`` of ``console_id``; None when it is absent. ConfigError when it cannot be read."""
    path = config.console_toml_path(console_id)
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ConfigError(f"the console.toml of {console_id} cannot be read") from None


def configured_ids() -> list[str]:
    """The ids whose folder holds a ``console.toml`` with a host (an unreadable file counts: it is configured, and wrong),
    ``n1`` first. A console file is looked for in every folder of the id form under ``<config>/consoles/``."""
    found = []
    for console_id in config.key_ids_with_folders():
        try:
            data = _toml_data(console_id)
        except ConfigError:
            found.append(console_id)
            continue
        if data is not None and "host" in data:
            found.append(console_id)
    return found


def is_enabled(console_id: str) -> bool:
    """True when ``console_id`` holds a host and a key and its ``console.toml`` does not say ``enabled = false``."""
    try:
        data = _toml_data(console_id)
        key = config.read_rosalina_key(console_id)
    except (ConfigError, OSError):
        return False
    return data is not None and "host" in data and key is not None and data.get("enabled") is not False


def enabled_ids() -> list[str]:
    """Every enabled id, ``n1`` first."""
    return [console_id for console_id in configured_ids() if is_enabled(console_id)]


def host_of(console_id: str) -> str | None:
    """The host of ``console_id``, or None when it is not configured or its file is unreadable."""
    try:
        return config.read_console_config(console_id=console_id).host
    except ConfigError:
        return None


def check_host_free(console_id: str, host: str) -> None:
    """Raise ConfigError (a fix line, ids only) when another configured id already uses ``host``: used before a host is saved."""
    for other in configured_ids():
        if other != console_id and host_of(other) == host:
            raise ConfigError(f"{other} already uses that address; two consoles cannot share one (CONSOLE_HOST_DUPLICATE)")


def audit() -> Audit:
    """Check the set at server start. Returns the ids that may get a slot and the problems that kept others out."""
    problems: list[Problem] = []
    candidates: list[str] = []
    for console_id in enabled_ids():
        if host_of(console_id) is None:
            problems.append(Problem(None, (console_id,), f"the console.toml of {console_id} cannot be read; it gets no slot"))
        else:
            candidates.append(console_id)
    barred: set[str] = set()
    for index, first in enumerate(candidates):
        for second in candidates[index + 1:]:
            if host_of(first) == host_of(second):
                problems.append(Problem(Reason.CONSOLE_HOST_DUPLICATE, (first, second),
                                        f"{first} and {second} resolve to the same console; neither gets a slot"))
                barred.update((first, second))
            first_key, second_key = config.read_rosalina_key(first), config.read_rosalina_key(second)
            if first_key is not None and first_key == second_key:
                problems.append(Problem(Reason.KEY_SHARED, (first, second),
                                        f"{first} and {second} hold the same link key; neither gets a slot until one is re-keyed"))
                barred.update((first, second))
    return Audit(tuple(c for c in candidates if c not in barred), tuple(problems))


def union_denylist() -> str:
    """The denylist of the whole Mac: every console file's entries (split on commas and white space), ``n1``'s first, each
    once. Never narrower than ``n1``'s: a console file can add entries, never take one away. An unreadable file adds none."""
    seen: dict[str, None] = {}
    for console_id in configured_ids():
        try:
            text = config.read_console_config(console_id=console_id).denylist
        except ConfigError:
            continue
        for entry in re.split(r"[,\s]+", text):
            if entry:
                seen.setdefault(entry)
    return ",".join(seen)


def _record_state(path: Path, console_id: str | None) -> StateRecord:
    name = path.name
    if name in (HISTORY_FILE, LAST_WRITE_FILE):  # what happened, not something unresolved: it never latches
        return StateRecord(console_id, name, False, "")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return StateRecord(console_id, name, True, UNREADABLE)
    if not isinstance(data, dict):
        return StateRecord(console_id, name, True, UNREADABLE)
    if name == LEDGER_RECORD:
        count = data.get("count")
        if not isinstance(count, int) or isinstance(count, bool):
            return StateRecord(console_id, name, True, UNREADABLE)
        return StateRecord(console_id, name, count > 0, f"{count} unresolved UNKNOWN call(s)" if count > 0 else "")
    if name.startswith(FTP_OPEN_PREFIX):  # an FTP step left open: a cut upload touched no real name, anything else latches
        return StateRecord(console_id, name, data.get("op") != "stor", f"an FTP step was left open ({name})" if data.get("op") != "stor" else "")
    reason = data.get("reason")
    return StateRecord(console_id, name, True, str(reason) if reason else f"{name} present")


def scan_state() -> list[StateRecord]:
    """Every state record of every id, enabled or not, and every group file. A file that does not parse is latched."""
    found: list[StateRecord] = []
    root = config.state_dir() / config.CONSOLES_FOLDER
    folders: list[tuple[str, Path]] = [(ONE_CONSOLE_ID, config.state_dir())]
    try:
        folders += [(entry.name, entry) for entry in sorted(root.iterdir())
                    if entry.is_dir() and config.CONSOLE_ID_PATTERN.fullmatch(entry.name)]
    except OSError:
        pass
    for console_id, folder in folders:
        for name in (*STATE_RECORDS, f"{FTP_OPEN_PREFIX}{console_id}.json"):
            path = folder / name
            if path.is_file() or path.is_symlink():
                found.append(_record_state(path, console_id))
    try:
        group_files = sorted((config.state_dir() / GROUPS_FOLDER).glob("*.json"))
    except OSError:
        group_files = []
    found += [_record_state(path, None) for path in group_files]
    return found


def stray_latches() -> list[StateRecord]:
    """The latched records that belong to an id that is not enabled (shown in ``n3ds_status``; they block enabling that id)."""
    enabled = set(enabled_ids())
    return [r for r in scan_state() if r.latched and r.console_id is not None and r.console_id not in enabled]


#: Records an enabled console judges itself (the L5 watch and the radio gate delete them when the console is back): they are not a latch
#: a human clears, so they never block a call on an enabled slot (they still block enabling an id that has no slot).
JUDGED_RECORDS = ("release-pending.json", "radio-off.json", "power-off.json")


def enable_blocked_by(console_id: str, *, judged: bool = True) -> list[StateRecord]:
    """The latched records that stop ``console_id`` from being enabled until a human clears them. ``judged=False`` leaves out the records
    a running slot judges itself (``JUDGED_RECORDS``): the call-time check of an enabled slot uses that."""
    return [r for r in scan_state() if r.latched and r.console_id == console_id and (judged or not (r.name in JUDGED_RECORDS or r.name.startswith(FTP_OPEN_PREFIX)))]
