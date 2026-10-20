"""Paths and ``console.toml``.

Every program reads its locations from ``THREEDS_MCP_CONFIG_DIR``, ``THREEDS_MCP_STATE_DIR``
and ``THREEDS_MCP_GUARD_SOCK`` when set (defaults ``~/.config/3ds-mcp``,
``~/.local/state/3ds-mcp``, ``<state>/guard.sock``). ``console.toml`` holds ``host``,
``combo``, ``denylist``, ``read_paths`` and ``put_sources``; it is read with ``tomllib`` and written by a tiny
stdlib-only writer. The combo is data the tool reads, never something it sets.
"""

from __future__ import annotations

import ipaddress
import os
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ENV_CONFIG_DIR = "THREEDS_MCP_CONFIG_DIR"
ENV_STATE_DIR = "THREEDS_MCP_STATE_DIR"
ENV_GUARD_SOCK = "THREEDS_MCP_GUARD_SOCK"
ENV_IR_PORT = "THREEDS_MCP_IR_PORT"  # test hook: UDP port instead of 4950, loopback hosts only
ENV_ALLOW_LOOPBACK = "THREEDS_MCP_ALLOW_LOOPBACK"  # test hook: accept 127.x as a console
ENV_GDB_PORT = "THREEDS_MCP_GDB_PORT"  # test hook: TCP port instead of 4000, loopback hosts only
ENV_VFILE_PORT = "THREEDS_MCP_VFILE_PORT"  # test hook: TCP port instead of 4002, loopback hosts only
ENV_FTP_PORT = "THREEDS_MCP_FTP_PORT"  # test hook: TCP port instead of 5000, loopback hosts only

DEFAULT_COMBO = "L+DOWN+SELECT"  # Rosalina's own default; the operator remaps it by hand later


class ConfigError(ValueError):
    """The configuration is missing or malformed."""


def config_dir() -> Path:
    """Return the configuration directory (``THREEDS_MCP_CONFIG_DIR`` or the default)."""
    value = os.environ.get(ENV_CONFIG_DIR)
    return Path(value) if value else Path.home() / ".config" / "3ds-mcp"


def state_dir() -> Path:
    """Return the state directory (``THREEDS_MCP_STATE_DIR`` or the default)."""
    value = os.environ.get(ENV_STATE_DIR)
    return Path(value) if value else Path.home() / ".local" / "state" / "3ds-mcp"


def guard_socket_path() -> Path:
    """Return the guard's Unix socket path."""
    value = os.environ.get(ENV_GUARD_SOCK)
    return Path(value) if value else state_dir() / "guard.sock"


def ir_port(host: str | None = None) -> int:
    """Return the console's InputRedirection UDP port.

    4950 always, unless a test sets ``THREEDS_MCP_IR_PORT`` AND ``host`` is a loopback
    address: a stray exported variable must never redirect a real console's packets.
    """
    from threeds_mcp.ir import IR_PORT

    return loopback_port(ENV_IR_PORT, host, IR_PORT)


def loopback_port(variable: str, host: str | None, default: int) -> int:
    """Return ``default``, or the port in environment ``variable`` when it is set AND ``host`` is loopback.

    The test hook of every console port (IR, GDB, vFile, FTP): a stray exported variable must never redirect a
    real console's traffic. Raises ``ConfigError`` for a value that is not a port number.
    """
    value = os.environ.get(variable)
    if not value or host is None or not ipaddress.ip_address(host).is_loopback:
        return default
    try:
        port = int(value)
    except ValueError:
        raise ConfigError(f"{variable} must be an integer") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"{variable} out of range")
    return port


def console_toml_path() -> Path:
    """Return the path of ``console.toml``."""
    return config_dir() / "console.toml"


@dataclass(frozen=True)
class ConsoleConfig:
    """The contents of ``console.toml``."""

    host: str
    combo: str = DEFAULT_COMBO
    denylist: str = ""
    read_paths: tuple[str, ...] = ()
    """Extra SD paths ``n3ds_get`` may read, e.g. ``read_paths = ["sdmc:/3ds/ftpd/ftpd.cfg"]``: a user-written
    list, one canonical ``sdmc:/...`` file or directory per entry. Checked by ``threeds_mcp.files.policy``."""
    put_sources: tuple[str, ...] = ()
    """Host directories ``n3ds_put`` may read local files from, besides the current run folder, e.g.
    ``put_sources = ["/srv/payloads"]``. Checked by ``threeds_mcp.files.local``."""


def validate_host(host: str) -> str:
    """Return ``host`` if it is a unicast IPv4 literal; raise ConfigError otherwise.

    The console is addressed over an IPv4 UDP socket, so IPv6, unspecified (0.0.0.0),
    multicast and broadcast addresses are refused. Loopback is refused too, unless the
    test hook ``THREEDS_MCP_ALLOW_LOOPBACK`` is set.
    """
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        raise ConfigError(f"host {host!r} is not an IPv4 address") from None
    if address.is_unspecified or address.is_multicast or address == ipaddress.IPv4Address("255.255.255.255"):
        raise ConfigError(f"host {host!r} is not a unicast address")
    if address.is_loopback and not os.environ.get(ENV_ALLOW_LOOPBACK):
        raise ConfigError(f"host {host!r} is a loopback address, not a console")
    return host


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def dumps(config: ConsoleConfig) -> str:
    """Return ``config`` as TOML text (the tiny writer; strings and one string list)."""
    text = (
        f"host = {_quote(config.host)}\n"
        f"combo = {_quote(config.combo)}\n"
        f"denylist = {_quote(config.denylist)}\n"
    )
    if config.read_paths:
        text += "read_paths = [" + ", ".join(_quote(item) for item in config.read_paths) + "]\n"
    if config.put_sources:
        text += "put_sources = [" + ", ".join(_quote(item) for item in config.put_sources) + "]\n"
    return text


def write_console_config(config: ConsoleConfig, path: Path | None = None) -> Path:
    """Write ``console.toml`` (creating its directory) and return its path."""
    validate_host(config.host)
    target = path or console_toml_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dumps(config), encoding="utf-8")
    return target


def read_console_config(path: Path | None = None) -> ConsoleConfig:
    """Read ``console.toml``; raise ConfigError when missing, malformed or hostless."""
    target = path or console_toml_path()
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{target} not found; run `3ds-mcp setup --host <ip>`") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{target} is not valid TOML: {exc}") from exc
    host = data.get("host")
    if not isinstance(host, str):
        raise ConfigError(f"{target} has no host")
    combo = data.get("combo", DEFAULT_COMBO)
    denylist = data.get("denylist", "")
    if not isinstance(combo, str) or not isinstance(denylist, str):
        raise ConfigError(f"{target}: combo and denylist must be strings")
    read_paths = data.get("read_paths", [])
    if not isinstance(read_paths, list) or not all(isinstance(item, str) for item in read_paths):
        raise ConfigError(f"{target}: read_paths must be a list of strings")
    put_sources = data.get("put_sources", [])
    if not isinstance(put_sources, list) or not all(isinstance(item, str) for item in put_sources):
        raise ConfigError(f"{target}: put_sources must be a list of strings")
    return ConsoleConfig(validate_host(host), combo, denylist, tuple(read_paths), tuple(put_sources))


def resolve_host(override: str | None) -> str:
    """Return the console host: the ``--host`` override if given, else console.toml."""
    if override:
        return validate_host(override)
    return read_console_config().host


OUTSIDE_COMBO_BUTTONS = frozenset({"L", "R", "Y"})
_SHOULDERS = frozenset({"L", "R"})


def validate_combo_for_outside(combo: str | Sequence[str]) -> str | None:
    """Return an error text, or None when ``combo`` is safe to press OUTSIDE an inert app.

    The combo is "L+Y" style text or a sequence of names. It is safe only when its buttons
    are a subset of {L, R, Y}, it includes Y, and it holds at most one shoulder button
    (two shoulders open the camera applet on HOME; d-pad keys move FBI's cursor).
    """
    names = combo.split("+") if isinstance(combo, str) else list(combo)
    names = [n.strip().upper() for n in names]
    if not names or any(not n for n in names):
        return "combo is empty"
    stray = sorted(set(names) - OUTSIDE_COMBO_BUTTONS)
    if stray:
        return f"combo holds {stray}; outside an inert app only L, R and Y are allowed"
    if "Y" not in names:
        return "combo must include Y"
    if len(_SHOULDERS & set(names)) > 1:
        return "combo holds both shoulder buttons; at most one is allowed"
    return None
