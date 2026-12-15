"""Paths and ``console.toml``.

Every program reads its locations from ``THREEDS_MCP_CONFIG_DIR``, ``THREEDS_MCP_STATE_DIR``
and ``THREEDS_MCP_GUARD_SOCK`` when set (defaults ``~/.config/3ds-mcp``,
``~/.local/state/3ds-mcp``, ``<state>/guard.sock``). ``console.toml`` holds ``host``,
``combo``, ``denylist``, ``read_paths``, ``put_sources``, (optional) ``tools`` and (optional) ``recipe_dirs``; it is read with ``tomllib`` and
written by a tiny stdlib-only writer. The combo is data the tool reads, never something it sets.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tempfile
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
ENV_LINK_PORT = "THREEDS_MCP_LINK_PORT"  # test hook: the Rosalina-MCP link's TCP port instead of 4960, loopback hosts only
ENV_FTP_USER = "THREEDS_MCP_FTP_USER"  # the console ftpd login; both variables or neither
ENV_FTP_PASS = "THREEDS_MCP_FTP_PASS"
ENV_TOOLS = "THREEDS_MCP_TOOLS"  # tool group (core | default | all); overrides console.toml's `tools`; empty = unset

DEFAULT_COMBO = "L+DOWN+SELECT"  # Rosalina's own default; the operator remaps it by hand later


class ConfigError(ValueError):
    """The configuration is missing or malformed."""


def config_dir() -> Path:
    """Return the configuration directory (``THREEDS_MCP_CONFIG_DIR`` or the default)."""
    value = os.environ.get(ENV_CONFIG_DIR)
    return Path(value) if value else Path.home() / ".config" / "3ds-mcp"


def profiles_dir() -> Path:
    """Return the reset profiles folder (``<config dir>/profiles``): the one place the reset tool, the recipe pins and the services name it."""
    return config_dir() / "profiles"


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
    tools: str | None = None
    """The tool group key, kept as written (``None``: the key is absent). It is NOT validated here: a typo must not
    make the host unreadable, it must start the server narrow and loud (``server.groups.resolve_tools``)."""
    recipe_dirs: tuple[str, ...] = ()
    """Extra folders of recipes (Phase 4), e.g. ``recipe_dirs = ["/srv/app/3ds-mcp/recipes"]``: a user-written list of
    absolute host directories, each holding ``<app>/<name>.toml``. Only the type is checked here; a relative or unsafe
    entry is skipped, with a reason, by ``threeds_mcp.recipes.loader`` (never a crash)."""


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
    if config.tools is not None:
        text += f"tools = {_quote(config.tools)}\n"
    if config.recipe_dirs:
        text += "recipe_dirs = [" + ", ".join(_quote(item) for item in config.recipe_dirs) + "]\n"
    return text


MANAGED_KEYS = ("host", "combo", "denylist", "read_paths", "put_sources", "tools", "recipe_dirs")
_TABLE_HEADER = re.compile(r"\s*\[")


def _consume_value(lines: list[str], start: int) -> int:
    """Return the index just past the ``key = value`` that begins at ``lines[start]`` (a value may span lines)."""
    for stop in range(start + 1, len(lines) + 1):
        try:
            tomllib.loads("".join(lines[start:stop]))
        except tomllib.TOMLDecodeError:
            continue
        return stop
    raise ConfigError("console.toml has a managed key whose value cannot be read; fix the file by hand")


def merge_console_toml(existing: str, config: ConsoleConfig) -> str:
    """Return ``existing`` with only the managed top-level keys set from ``config``.

    Every other line (comments, unknown keys, tables such as ``[ftp]``) is kept byte for byte. A managed key that
    ``config`` leaves unset is removed. Raises ConfigError when the result would change anything unmanaged; the message
    never holds a value from the file."""
    wanted = {line.split(" = ", 1)[0]: line for line in dumps(config).splitlines(keepends=True)}
    lines = existing.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    out: list[str] = []
    done: set[str] = set()
    insert_at: int | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        if insert_at is None and _TABLE_HEADER.match(line):
            insert_at = len(out)
        key = line.split("=", 1)[0].strip() if insert_at is None and "=" in line and not line.lstrip().startswith("#") else None
        if key in MANAGED_KEYS:
            index = _consume_value(lines, index)
            if key in wanted and key not in done:
                out.append(wanted[key])
                done.add(key)
            continue
        out.append(line)
        index += 1
    missing = [wanted[key] for key in MANAGED_KEYS if key in wanted and key not in done]
    out[len(out) if insert_at is None else insert_at:len(out) if insert_at is None else insert_at] = missing
    merged = "".join(out)
    try:
        before, after = tomllib.loads(existing), tomllib.loads(merged)
    except tomllib.TOMLDecodeError:
        raise ConfigError("console.toml could not be rewritten safely; it was left unchanged") from None
    unmanaged = lambda data: {k: v for k, v in data.items() if k not in MANAGED_KEYS}  # noqa: E731
    if unmanaged(before) != unmanaged(after):
        raise ConfigError("console.toml could not be rewritten safely; it was left unchanged")
    return merged


def write_console_config(config: ConsoleConfig, path: Path | None = None) -> Path:
    """Write ``console.toml`` (creating its directory) and return its path.

    An existing file keeps every key, comment and table it holds besides the managed keys (host, combo, denylist,
    read_paths, put_sources, tools). The write is atomic (temp file in the same folder, then ``os.replace``). A new file
    is mode 0600; an existing one keeps its mode, forced to 0600 when it holds an ``[ftp]`` table. Raises ConfigError
    for a bad host or an existing file that is not valid TOML (nothing is dropped, nothing is changed)."""
    validate_host(config.host)
    target = path or console_toml_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    try:
        existing = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = dumps(config)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{target.name} cannot be read ({type(exc).__name__}); it was left unchanged") from None
    else:
        try:
            has_ftp = "ftp" in tomllib.loads(existing)
        except tomllib.TOMLDecodeError:
            raise ConfigError(f"{target.name} is not valid TOML; fix or remove it first (it was left unchanged)") from None
        if not has_ftp:
            mode = target.stat().st_mode & 0o777
        text = merge_console_toml(existing, config)
    fd, temp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".part", dir=target.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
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
    recipe_dirs = data.get("recipe_dirs", [])
    if not isinstance(recipe_dirs, list) or not all(isinstance(item, str) for item in recipe_dirs):
        raise ConfigError(f"{target}: recipe_dirs must be a list of strings")
    return ConsoleConfig(validate_host(host), combo, denylist, tuple(read_paths), tuple(put_sources), _tools_text(data),
                         tuple(recipe_dirs))


def _tools_text(data: dict[str, object]) -> str | None:
    """The ``tools`` key as text: None when absent, the string as written, ``repr`` of anything else (never a valid group).

    A non-string value (``tools = 3``) is therefore rewritten by ``setup --host`` as the string ``"3"``. That is still not
    a group, so the server still starts narrow and says so; the rewrite never turns a bad value into a good one."""
    if "tools" not in data:
        return None
    value = data["tools"]
    return value if isinstance(value, str) else repr(value)


class ToolsKeyUnreadable(Exception):
    """``console.toml`` exists but its ``tools`` key cannot be read (not valid TOML, or not readable)."""


def read_tools_key(path: Path | None = None) -> str | None:
    """The raw ``tools`` key of ``console.toml``, or None (no file, or no such key). Independent of the host:
    a console.toml with a bad host still carries its tool group (the server is inert then; the group is reported).

    Raises ``ToolsKeyUnreadable`` when the file is present but is not valid TOML (or cannot be read): the key might be
    in there, so the caller must not report ``default``. ``server.groups.resolve_tools`` turns that into the narrow
    start with ``source "error"``."""
    target = path or console_toml_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolsKeyUnreadable(f"{target.name} cannot be read ({type(exc).__name__})") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ToolsKeyUnreadable(f"{target.name} is not valid TOML") from exc
    return _tools_text(data)


def env_tools() -> str | None:
    """``THREEDS_MCP_TOOLS`` as set, or None when unset or empty (an empty variable counts as unset)."""
    return os.environ.get(ENV_TOOLS) or None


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


def read_ftp_login(path: Path | None = None) -> tuple[str, str] | None:
    """The ftpd login: ``THREEDS_MCP_FTP_USER`` + ``THREEDS_MCP_FTP_PASS`` when set, else ``console.toml`` ``[ftp]``
    ``user`` + ``password``; None when neither is given. Raises ConfigError for half a login or a malformed table.

    The password is a secret: callers must never print or log it (the messages here never hold it)."""
    user, password = os.environ.get(ENV_FTP_USER), os.environ.get(ENV_FTP_PASS)
    if user is not None or password is not None:
        if not user or password is None:
            raise ConfigError(f"set both {ENV_FTP_USER} and {ENV_FTP_PASS}, or neither")
        return user, password
    target = path or console_toml_path()
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{target.name} cannot be read for the ftpd login ({type(exc).__name__})") from exc
    table = data.get("ftp")
    if table is None:
        return None
    if not isinstance(table, dict) or not isinstance(table.get("user"), str) or not isinstance(table.get("password"), str) \
            or not table["user"]:
        raise ConfigError(f"{target.name}: [ftp] needs string user and password")
    return table["user"], table["password"]


ROSALINA_KEY_NAME = "rosalina-key.bin"
ROSALINA_KEY_LEN = 32


def rosalina_key_path() -> Path:
    """Return the path of the Rosalina-MCP link key (inside the config folder, never in a repo)."""
    return config_dir() / ROSALINA_KEY_NAME


def read_rosalina_key() -> bytes | None:
    """Return the stored link key, or None when there is none. Raises ConfigError when the file is not 32 bytes.

    The key is a secret: callers must never print or log it.
    """
    path = rosalina_key_path()
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        return None
    if len(key) != ROSALINA_KEY_LEN:
        raise ConfigError(f"{path.name} is {len(key)} bytes, not {ROSALINA_KEY_LEN}")
    return key


def store_rosalina_key(key: bytes) -> Path:
    """Store the 32-byte link key in the config folder with file mode 0600 and return the path.

    The key is written to a new 0600 file and moved into place, so it is never readable by others, not even briefly.
    An existing key is replaced only by the same bytes; a different key raises ConfigError (nothing is replaced here).
    """
    if len(key) != ROSALINA_KEY_LEN:
        raise ConfigError(f"the link key must be {ROSALINA_KEY_LEN} bytes")
    existing = read_rosalina_key()
    if existing is not None:
        if existing != key:
            raise ConfigError("a different link key is already stored; it is never replaced")
        return rosalina_key_path()
    target = rosalina_key_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(part, target)
    if target.read_bytes() != key:
        target.unlink(missing_ok=True)
        raise ConfigError(f"{target.name} read back differently from what was written")
    return target
