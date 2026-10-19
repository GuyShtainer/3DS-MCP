"""Paths and config for the probes: console.toml, the state dir and the run folder.

Everything is read from THREEDS_MCP_CONFIG_DIR / THREEDS_MCP_STATE_DIR when set (defaults
``~/.config/3ds-mcp`` and ``~/.local/state/3ds-mcp``).  Nothing here ever writes into the repo.
"""
from __future__ import annotations

import json
import os
import tomllib
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_COMBO = ("L", "DOWN", "SELECT")   # Rosalina's factory combo; the console keeps it until row 7 remaps
SHOULDERS = ("L", "R", "ZL", "ZR")
RUN_REUSE_S = 8 * 3600


class ConfigError(ValueError):
    """console.toml is missing something a probe needs."""


def config_dir() -> Path:
    return Path(os.environ.get("THREEDS_MCP_CONFIG_DIR") or Path.home() / ".config/3ds-mcp")


def state_dir() -> Path:
    return Path(os.environ.get("THREEDS_MCP_STATE_DIR") or Path.home() / ".local/state/3ds-mcp")


def load_console() -> dict:
    """Parse console.toml; a missing file is an empty config."""
    path = config_dir() / "console.toml"
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def parse_combo(value: object) -> tuple[str, ...]:
    """Accept ``"L+Y"`` or ``["L", "Y"]``; refuse more than one shoulder button (plan 1.1)."""
    if value is None:
        combo = DEFAULT_COMBO
    elif isinstance(value, str):
        combo = tuple(part.strip().upper() for part in value.split("+") if part.strip())
    else:
        combo = tuple(str(part).upper() for part in value)
    if not combo:
        raise ConfigError("empty combo")
    if sum(1 for part in combo if part in SHOULDERS) > 1:
        raise ConfigError("the combo may hold at most one shoulder button")
    return combo


def combo_from_config() -> tuple[str, ...]:
    return parse_combo(load_console().get("combo"))


def host_from_config() -> str | None:
    value = load_console().get("host")
    return str(value) if value else None


def utc_stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")


def run_dir(explicit: str | None = None, *, reuse: bool = True, now: datetime | None = None) -> Path:
    """The run folder ``<state>/runs/phase0-<stamp>``: explicit, else the newest recent one, else new."""
    if explicit:
        path = Path(explicit).resolve()
        if any((parent / ".git").exists() for parent in (path, *path.parents)):
            raise ConfigError("the run folder is inside a git checkout; results never go into a repository")
        path.mkdir(parents=True, exist_ok=True)
        return path
    runs = state_dir() / "runs"
    if reuse and runs.is_dir():
        recent = [p for p in runs.glob("phase0-*") if p.is_dir()]
        if recent:
            newest = max(recent, key=lambda p: p.stat().st_mtime)
            if datetime.now(UTC).timestamp() - newest.stat().st_mtime < RUN_REUSE_S:
                return newest
    path = runs / f"phase0-{utc_stamp(now)}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n")
