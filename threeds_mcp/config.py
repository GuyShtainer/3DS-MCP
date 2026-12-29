"""Paths and ``console.toml``.

Every program reads its locations from ``THREEDS_MCP_CONFIG_DIR``, ``THREEDS_MCP_STATE_DIR``
and ``THREEDS_MCP_GUARD_SOCK`` when set (defaults ``~/.config/3ds-mcp``,
``~/.local/state/3ds-mcp``, ``<state>/guard.sock``). ``console.toml`` holds ``host``,
``combo``, ``denylist``, ``read_paths``, ``put_sources``, (optional) ``tools`` and (optional) ``recipe_dirs``, (optional) ``list_scope`` and ``list_roots`` (what ``ls`` may list; a bad value falls back to ``"read"``); it is read with ``tomllib`` and
written by a tiny stdlib-only writer. The combo is data the tool reads, never something it sets.

The top-level key ``app_close = true`` (read once at server start, off when missing) lets a direct ``n3ds_kill`` close an app through a debug module build
that has the close switched on; no writer sets it and a rewrite keeps the line. The known fault: the app ends but HOME keeps its card, and the app can freeze
when opened again, so close the card from HOME first.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
import tempfile
import tomllib
import contextlib
import contextvars
from collections.abc import Iterator, Sequence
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

ONE_CONSOLE_ID = "n1"  # the console whose files stay where they always were (MULTI-CONSOLE 2.1)
CONSOLES_FOLDER = "consoles"  # every other console: <config>/consoles/<id>/ and <state>/consoles/<id>/
CONSOLE_ID_PATTERN = re.compile(r"[a-z][a-z0-9]{1,7}")  # a hostname or a serial can never become an id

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


DISARM_FAILED_FILE = "disarm-failed"  # in a console's folder: a server left and its switch-off did not happen


def state_dir() -> Path:
    """Return the state directory (``THREEDS_MCP_STATE_DIR`` or the default)."""
    value = os.environ.get(ENV_STATE_DIR)
    return Path(value) if value else Path.home() / ".local" / "state" / "3ds-mcp"


_CURRENT_CONSOLE: contextvars.ContextVar[str] = contextvars.ContextVar("threeds_mcp_current_console", default=ONE_CONSOLE_ID)


def current_console_id() -> str:
    """The id the code runs for: ``n1`` unless a slot's call or build runs inside ``using_console`` (MULTI-CONSOLE 2.2). Every
    reader below that takes no id (``read_console_config``, ``resolve_host``, ``read_ftp_login``, ``read_rosalina_key``,
    ``link.client.default_link_target``) reads this, so a slot's code reaches its own console's files without every call site
    passing the id. Task and thread-offload contexts inherit it."""
    return _CURRENT_CONSOLE.get()


@contextlib.contextmanager
def using_console(console_id: str) -> Iterator[None]:
    """Run the block for ``console_id`` (see ``current_console_id``)."""
    token = _CURRENT_CONSOLE.set(validate_console_id(console_id))
    try:
        yield
    finally:
        _CURRENT_CONSOLE.reset(token)


def validate_console_id(console_id: str) -> str:
    """Return ``console_id`` when it has the id form (``n1``, ``o3``: a letter, then 1 to 7 lower-case letters or digits);
    raise ConfigError otherwise. The message never repeats the value (it could be a hostname)."""
    if not isinstance(console_id, str) or CONSOLE_ID_PATTERN.fullmatch(console_id) is None:
        raise ConfigError("a console id is a letter and 1 to 7 lower-case letters or digits, for example n1 or o2")
    return console_id


def console_config_dir(console_id: str = ONE_CONSOLE_ID) -> Path:
    """The config folder of ``console_id``: today's folder for ``n1``, ``<config>/consoles/<id>`` for every other id."""
    validate_console_id(console_id)
    if console_id == ONE_CONSOLE_ID:
        return config_dir()
    return config_dir() / CONSOLES_FOLDER / console_id


def console_state_dir(console_id: str = ONE_CONSOLE_ID) -> Path:
    """The state folder of ``console_id``: today's folder for ``n1``, ``<state>/consoles/<id>`` for every other id."""
    validate_console_id(console_id)
    if console_id == ONE_CONSOLE_ID:
        return state_dir()
    return state_dir() / CONSOLES_FOLDER / console_id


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


def console_toml_path(console_id: str | None = None) -> Path:
    """Return the path of ``console.toml`` (of ``console_id``; ``n1`` is today's file)."""
    return console_config_dir(console_id or current_console_id()) / "console.toml"


LIST_SCOPES = ("read", "roots", "all")
DEFAULT_LIST_SCOPE = "roots"
DEFAULT_LIST_ROOTS = ("sdmc:/3ds", "sdmc:/cias", "sdmc:/3ds-mcp")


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
    list_scope: str = DEFAULT_LIST_SCOPE
    """What ``ls`` may list: ``"read"`` (only readable trees), ``"roots"`` (also ``list_roots``) or ``"all"`` (the whole card).
    The never-list set always wins. A value that is not one of ``LIST_SCOPES`` gives ``"read"`` and a ``list_note``."""
    list_roots: tuple[str, ...] = DEFAULT_LIST_ROOTS
    """The folders ``ls`` may list under scope ``"roots"``, one ``sdmc:/...`` entry each."""
    list_note: str = ""
    """Not a file key: names the ``list_*`` key that was malformed and ignored (empty when both were fine)."""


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


def read_console_config(path: Path | None = None, *, console_id: str | None = None) -> ConsoleConfig:
    """Read ``console.toml`` (of ``console_id`` unless ``path`` is given); raise ConfigError when missing, malformed or hostless."""
    target = path or console_toml_path(console_id)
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
    list_scope, list_roots, list_note = _list_settings(data)
    return ConsoleConfig(validate_host(host), combo, denylist, tuple(read_paths), tuple(put_sources), _tools_text(data),
                         tuple(recipe_dirs), list_scope, list_roots, list_note)


def _list_settings(data: dict[str, object]) -> tuple[str, tuple[str, ...], str]:
    """``(scope, roots, note)`` from the two list keys. Never raises: a typo must not make the host unreadable, so a bad
    scope or bad roots give scope ``"read"`` (the narrow one) and a note naming the key."""
    scope = data.get("list_scope", DEFAULT_LIST_SCOPE)
    roots = data.get("list_roots", list(DEFAULT_LIST_ROOTS))
    notes = []
    if not isinstance(scope, str) or scope not in LIST_SCOPES:
        notes.append(f"list_scope must be one of {', '.join(LIST_SCOPES)}")
        scope = "read"
    if not isinstance(roots, list) or not all(isinstance(item, str) for item in roots):
        notes.append("list_roots must be a list of strings")
        roots = list(DEFAULT_LIST_ROOTS)
        scope = "read"
    return scope, tuple(roots), "; ".join(notes)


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


APP_CLOSE_NOT_BOOL_NOTE = "app_close is not true or false: the close stays off"
APP_CLOSE_UNREADABLE_NOTE = "console.toml cannot be read: the close stays off"


def read_app_close(path: Path | None = None) -> tuple[bool, str]:
    """The top-level ``app_close`` key of ``console.toml`` as ``(on, note)``; never raises. No file or no key: ``(False, "")``;
    ``true`` or ``false``: that value and no note; any other value (``1`` is not ``true``), an unreadable file or bad TOML:
    ``(False, note)`` with a note that names neither the path nor the value. Off is the answer to every doubt."""
    target = path or console_toml_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, ""
    except (OSError, UnicodeDecodeError):
        return False, APP_CLOSE_UNREADABLE_NOTE
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False, APP_CLOSE_UNREADABLE_NOTE
    if "app_close" not in data:
        return False, ""
    value = data["app_close"]
    if isinstance(value, bool):
        return value, ""
    return False, APP_CLOSE_NOT_BOOL_NOTE


def env_tools() -> str | None:
    """``THREEDS_MCP_TOOLS`` as set, or None when unset or empty (an empty variable counts as unset)."""
    return os.environ.get(ENV_TOOLS) or None


def resolve_host(override: str | None, console_id: str | None = None) -> str:
    """Return the console host: the ``--host`` override if given, else the console's ``console.toml``."""
    if override:
        return validate_host(override)
    return read_console_config(console_id=console_id).host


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


def read_ftp_login(path: Path | None = None, *, console_id: str | None = None) -> tuple[str, str] | None:
    """The ftpd login: ``THREEDS_MCP_FTP_USER`` + ``THREEDS_MCP_FTP_PASS`` when set (``n1`` only: one login for every
    console would be wrong), else the console's ``console.toml`` ``[ftp]`` ``user`` + ``password``; None when neither is
    given. Raises ConfigError for half a login or a malformed table.

    The password is a secret: callers must never print or log it (the messages here never hold it)."""
    console_id = console_id or current_console_id()
    user, password = os.environ.get(ENV_FTP_USER), os.environ.get(ENV_FTP_PASS)
    if console_id == ONE_CONSOLE_ID and (user is not None or password is not None):
        if not user or password is None:
            raise ConfigError(f"set both {ENV_FTP_USER} and {ENV_FTP_PASS}, or neither")
        return user, password
    target = path or console_toml_path(console_id)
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


class KeyShared(ConfigError):
    """Two console ids would hold the same link key (MULTI-CONSOLE 2.1, S1). ``ids`` names both; the key is never shown."""

    def __init__(self, ids: tuple[str, str]) -> None:
        super().__init__(f"{ids[0]} and {ids[1]} would share one link key; each console needs its own (re-key one with "
                         f"`rosalina install --sd MOUNT --console <id> --new-key`)")
        self.ids = ids


def rosalina_key_path(console_id: str = ONE_CONSOLE_ID) -> Path:
    """Return the path of the Rosalina-MCP link key of ``console_id`` (inside the config folder, never in a repo)."""
    return console_config_dir(console_id) / ROSALINA_KEY_NAME


def read_rosalina_key(console_id: str | None = None) -> bytes | None:
    """Return the stored link key of ``console_id``, or None when there is none. Raises ConfigError when the file is not 32 bytes.

    The key is a secret: callers must never print or log it.
    """
    path = rosalina_key_path(console_id or current_console_id())
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        return None
    if len(key) != ROSALINA_KEY_LEN:
        raise ConfigError(f"{path.name} is {len(key)} bytes, not {ROSALINA_KEY_LEN}")
    return key


def key_ids_with_folders() -> list[str]:
    """Every id that has a config folder: ``n1`` (always listed) and each ``consoles/<id>`` of the id form, sorted."""
    root = config_dir() / CONSOLES_FOLDER
    try:
        names = sorted(entry.name for entry in root.iterdir() if entry.is_dir() and CONSOLE_ID_PATTERN.fullmatch(entry.name))
    except OSError:
        names = []
    return [ONE_CONSOLE_ID, *(name for name in names if name != ONE_CONSOLE_ID)]


def find_key_owner(key: bytes, *, excluding: str | None = None) -> str | None:
    """The id of another console whose stored key equals ``key`` (compared here, on the Mac only), or None. A key file
    that cannot be read or has the wrong size is skipped: it equals nothing."""
    for other in key_ids_with_folders():
        if other == excluding:
            continue
        try:
            other_key = rosalina_key_path(other).read_bytes()
        except OSError:
            continue
        if len(other_key) == ROSALINA_KEY_LEN and hmac.compare_digest(other_key, key):
            return other
    return None


def store_rosalina_key(key: bytes, console_id: str = ONE_CONSOLE_ID, *, replace: bool = False) -> Path:
    """Store the 32-byte link key of ``console_id`` in the config folder with file mode 0600 and return the path.

    The key is written to a new 0600 file and moved into place, so it is never readable by others, not even briefly.
    An existing key is replaced only by the same bytes; a different key raises ConfigError, unless ``replace`` (the
    ``--new-key --replace`` and ``pair --replace`` ways). A key equal to another id's key raises ``KeyShared`` first.
    """
    if len(key) != ROSALINA_KEY_LEN:
        raise ConfigError(f"the link key must be {ROSALINA_KEY_LEN} bytes")
    other = find_key_owner(key, excluding=console_id)
    if other is not None:
        raise KeyShared((console_id, other))
    existing = read_rosalina_key(console_id)
    if existing is not None and not replace:
        if existing != key:
            raise ConfigError("a different link key is already stored; it is never replaced")
        return rosalina_key_path(console_id)
    target = rosalina_key_path(console_id)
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
        if existing is None:
            target.unlink(missing_ok=True)
        raise ConfigError(f"{target.name} read back differently from what was written")
    return target
