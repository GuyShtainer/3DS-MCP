"""The unattended policy file: read it, judge it, answer questions about it (UNATTENDED-PLAN revision 4, 3.3 to 3.9).

The owner writes one file once. It says which consoles, projects and apps may run with nobody there, and until when.
Only the standard library, ``threeds_mcp.config`` and the button table (``threeds_mcp.buttons``) are imported: ``cli.py`` will import this on the fence hook's path
(docs/map/rules.md). No error message repeats a value from the file: it may be an address, a title id or an app's name.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import stat
import subprocess
import time as clocks
import tomllib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from threeds_mcp.buttons import is_button
from threeds_mcp.config import CONSOLE_ID_PATTERN

# ---------------------------------------------------------------------------------------------- constants and errors
POLICY_PATH = Path("/Library/Application Support/3ds-mcp/unattended.toml")  # no variable or flag moves it
# The switch that ends full control: empty, root's and append-only, beside the rules. One line appended to it refuses
# every file that has full control; only the owner's password can empty it again. A file without it never looks.
OFF_PATH = POLICY_PATH.with_name("full-control-off")
MAX_TERM_DAYS = 90
WARN_DAYS = 3
RECOVER_ALLOWED = True  # the rule text that lets a machine clear an unclear result is in force (docs/map/rules.md)
EVERY_PAIRED = "every-paired"

# The sitting rows each switch needs before it may be true (plan 3.8, 4.1). "SN-" is the sheet SIT-NEXT.
REQUIRED_ROWS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "debugger_own": (
        "H2-1",      # sitting UN-P (plan 6.4, after sheet H2): the link arms the debugger
        "SN-A3",     # sheet SIT-NEXT, row A3: a crash is caught
        "SN-A7",     # sheet SIT-NEXT, row A7: let go when nobody comes
        "SN-A11",    # sheet SIT-NEXT, row A11: stopped, then let go
        "353-HOME",  # sitting UN-P, owed for item 353: a debugger read that fails behind HOME
    ),
    "wireless_off": (
        "W-H1",      # sitting UN-P: 30 s off, the radio returns by itself
        "W-H2",      # sitting UN-P: input armed again after an off
        "W-H6",      # sitting UN-P: power cut during an off
        "W-H6b",     # sitting UN-P: the radio is on after a restart
    ),
    "reboot_open_app": (
        "SN-B9",     # sheet SIT-NEXT, row B9: a forced restart with an app open
    ),
    "full_control": (
        "STOP-KILL",   # the guard app's own sitting: its Stop ends a running keeper
        "STOP-WIFI",   # the same with the Wi-Fi lost
        "STOP-FRONT",  # the same with another app in front
    ),
})


class PolicyError(ValueError):
    """The policy refuses. ``code`` is one short word for the reason; the text names the key or row and the rule."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


# ------------------------------------------------------------------------------------------------- the parsed policy
@dataclass(frozen=True)
class Title:
    """One app: its title ids (upper case), its save folder ("" for none), what the safety scan may find in it, and the key
    combinations (``"L+R+START"``) the keeper never sends to it."""

    title_ids: tuple[str, ...]
    save_folder: str
    scan_ok: tuple[str, ...]
    never_keys: tuple[str, ...] = ()
    install_uncommitted: bool = False  # full control only: a build with uncommitted sources may be installed
    chats_may_save: bool = False  # full control only: a chat's file tools may write in ``save_folder``


@dataclass(frozen=True)
class QuietHours:
    """The nightly hours; ``start`` counts, ``end`` does not."""

    start: time
    end: time


@dataclass(frozen=True)
class Network:
    """The network rules; the home router is kept only as a salted hash (both empty in a draft)."""

    private_only: bool
    gateway_salt: str
    gateway_hash: str


@dataclass(frozen=True)
class Latch:
    """How a latch may be cleared."""

    mode: str
    max_recoveries_per_day: int
    reboot_open_app: bool


@dataclass(frozen=True)
class ProofRow:
    """One passed sitting row: the day it passed and the module build it passed on."""

    passed_on: date
    build: int


@dataclass(frozen=True)
class Proofs:
    """The consoles the proof rows count for, and the rows."""

    consoles: tuple[str, ...]
    rows: Mapping[str, ProofRow]


@dataclass(frozen=True)
class Policy:
    """A policy that passed every check of ``parse_policy``. ``consoles`` is ``EVERY_PAIRED`` or a tuple of ids."""

    enabled: bool
    expires: date
    consoles: str | tuple[str, ...]
    projects: tuple[str, ...]
    notify_command: tuple[str, ...]
    titles: Mapping[str, Title]
    tools: Mapping[str, bool]
    quiet_hours: QuietHours
    network: Network
    latch: Latch
    proofs: Proofs
    full_control: bool = False  # the owner gave every answer a chat would ask him for, within the rules of this file
    module_update: str = "off"  # "auto": a chat under full control may update Rosalina-MCP; a file without it: "off"


# ------------------------------------------------------------------------------------------------------------ parsing
_TOP_KEYS = ("enabled", "expires", "consoles", "projects", "notify_command", "titles", "tools", "quiet_hours",
             "network", "latch", "proofs")
_OPTIONAL_TOP_KEYS = ("full_control", "module_update")
MODULE_UPDATE_WORDS = ("off", "auto")
_TOOL_KEYS = ("input", "screens", "files_own", "install_own", "sound", "stereo", "debugger_own", "wireless_off",
              "room_mic", "stimuli")
_TITLE_ID = re.compile(r"[0-9A-Fa-f]{16}")
_SCAN_FIND = re.compile(r"(service|svc) [!-~]{1,32}")  # a nand or save-id find has no form here, so it is never allowed
_HOUR = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
_SALT = re.compile(r"[0-9A-Fa-f]{32}")
_HASH = re.compile(r"[0-9A-Fa-f]{64}")
_KNOWN_ROWS = frozenset(row for rows in REQUIRED_ROWS.values() for row in rows)


def _require(ok: bool, where: str, rule: str) -> None:
    if not ok:
        raise PolicyError("bad_value", f"{where}: {rule}")


def _table(value: object, where: str, keys: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict:
    """``value`` as a table holding every one of ``keys``, any of ``optional`` and nothing else. The one place that refuses a missing or unknown key."""
    _require(isinstance(value, dict), where, "must be a table")
    for key in keys:
        if key not in value:
            raise PolicyError("missing_key", f"{where}: the key {key} is missing")
    if set(value) - set(keys) - set(optional):
        raise PolicyError("unknown_key", f"{where}: holds a key that is not one of {', '.join(keys + optional)}")
    return value


def _bool(value: object, where: str) -> bool:
    _require(type(value) is bool, where, "must be true or false")
    return value


def _texts(value: object, where: str) -> tuple[str, ...]:
    _require(isinstance(value, list) and all(isinstance(item, str) for item in value), where, "must be a list of texts")
    return tuple(value)


def _matching(value: object, pattern: re.Pattern[str], where: str, rule: str) -> str:
    _require(isinstance(value, str) and pattern.fullmatch(value) is not None, where, rule)
    return value


def _ids(value: object, where: str) -> tuple[str, ...]:
    ids = _texts(value, where)
    _require(all(CONSOLE_ID_PATTERN.fullmatch(item) for item in ids), where, "every item must be a console id")
    return ids


def _never_keys(value: object, where: str) -> tuple[str, ...]:
    """Each combination as upper-case button names joined by ``+``."""
    combos = []
    for text in _texts(value, where):
        names = [name.strip().upper() for name in text.split("+")]
        _require(all(names), where, 'a combination is empty or malformed: write it like "L+R+START"')
        for name in names:
            _require(is_button(name), where, f"{name!r} is not a button name")
        combos.append("+".join(names))
    return tuple(combos)


def _title(value: object) -> Title:
    where = "titles.<app>"  # the app's own name is private
    table = _table(value, where, ("title_ids", "save_folder", "scan_ok"),
                   ("never_keys", "install_uncommitted", "chats_may_save"))
    title_ids = _texts(table["title_ids"], f"{where}.title_ids")
    _require(all(_TITLE_ID.fullmatch(item) for item in title_ids), f"{where}.title_ids", "each must be 16 hex digits")
    folder = table["save_folder"]
    _require(isinstance(folder, str) and (folder == "" or (folder.startswith("sdmc:/") and len(folder) > len("sdmc:/")
                                                           and ".." not in folder and "//" not in folder)),
             f"{where}.save_folder", 'must be "" or sdmc:/... with no .. and no //')
    finds = _texts(table["scan_ok"], f"{where}.scan_ok")
    _require(all(_SCAN_FIND.fullmatch(item) for item in finds), f"{where}.scan_ok",
             "each must be 'service <name>' or 'svc <name>'")
    never = _never_keys(table.get("never_keys", []), f"{where}.never_keys")
    return Title(tuple(item.upper() for item in title_ids), folder, finds, never,
                 _bool(table.get("install_uncommitted", False), f"{where}.install_uncommitted"),
                 _bool(table.get("chats_may_save", False), f"{where}.chats_may_save"))


def _hour(value: object, where: str) -> time:
    return time.fromisoformat(_matching(value, _HOUR, where, 'must be "HH:MM"'))


def _quiet_hours(value: object) -> QuietHours:
    table = _table(value, "quiet_hours", ("start", "end"))
    hours = QuietHours(_hour(table["start"], "quiet_hours.start"), _hour(table["end"], "quiet_hours.end"))
    _require(hours.start != hours.end, "quiet_hours", "start and end must differ")
    return hours


def _network(value: object, draft: bool) -> Network:
    table = _table(value, "network", ("private_only", "gateway_salt", "gateway_hash"))
    _require(table["private_only"] is True, "network.private_only", "must be true")
    stored = []
    for key, pattern, digits in (("gateway_salt", _SALT, 32), ("gateway_hash", _HASH, 64)):
        if draft and table[key] == "":
            stored.append("")
        else:
            stored.append(_matching(table[key], pattern, f"network.{key}", f"must be {digits} hex digits").lower())
    return Network(True, *stored)


def _latch(value: object) -> Latch:
    table = _table(value, "latch", ("mode", "max_recoveries_per_day", "reboot_open_app"))
    mode, cap = table["mode"], table["max_recoveries_per_day"]
    _require(mode in ("recover", "human"), "latch.mode", "must be recover or human")
    if mode == "recover" and not RECOVER_ALLOWED:
        raise PolicyError("recover_not_signed", "latch.mode: recover needs the rule that lets a machine clear a latch")
    _require(type(cap) is int and 0 <= cap <= 10, "latch.max_recoveries_per_day", "must be a whole number, 0 to 10")
    return Latch(mode, cap, _bool(table["reboot_open_app"], "latch.reboot_open_app"))


def _proofs(value: object, today: date) -> Proofs:
    table = _table(value, "proofs", ("consoles", "rows"))
    consoles = _ids(table["consoles"], "proofs.consoles")
    _require(isinstance(table["rows"], dict), "proofs.rows", "must be a table")
    rows = {}
    for row_id, entry in table["rows"].items():
        _require(row_id in _KNOWN_ROWS, "proofs.rows", "holds a row id that no switch needs")
        where = f"proofs.rows {row_id}"
        entry = _table(entry, where, ("date", "build"))
        passed_on, build = entry["date"], entry["build"]
        _require(type(passed_on) is date and passed_on <= today, where, "date must be a day, not after today")
        _require(type(build) is int and build > 0, where, "build must be a whole number above 0")
        rows[row_id] = ProofRow(passed_on, build)
    return Proofs(consoles, MappingProxyType(rows))


def _module_update(value: object) -> str:
    _require(isinstance(value, str) and value in MODULE_UPDATE_WORDS, "module_update", 'must be "off" or "auto"')
    assert isinstance(value, str)
    return value


def _switched_on(policy: Policy, switch: str) -> bool:
    """The value of a switch; an unknown name is a KeyError."""
    if switch == "reboot_open_app":
        return policy.latch.reboot_open_app
    return policy.full_control if switch == "full_control" else policy.tools[switch]


def _check_proofs(policy: Policy) -> None:
    for switch, rows in REQUIRED_ROWS.items():
        if not _switched_on(policy, switch):
            continue
        for row_id in rows:
            if row_id not in policy.proofs.rows:
                raise PolicyError("proof_missing", f"{switch} is true but proofs.rows has no {row_id}")


def parse_policy(text: str, *, today: date, draft: bool = False) -> Policy:
    """Return the policy in ``text``, or raise PolicyError. ``draft`` accepts the two router lines still empty."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise PolicyError("bad_value", "the file is not valid TOML") from None
    top = _table(data, "the file", _TOP_KEYS, _OPTIONAL_TOP_KEYS)

    expires = top["expires"]
    _require(type(expires) is date, "expires", "must be a day, written YYYY-MM-DD")
    consoles = top["consoles"]
    if consoles != EVERY_PAIRED:
        consoles = _ids(consoles, "consoles")
        _require(bool(consoles), "consoles", f"must be {EVERY_PAIRED} or a list with at least one id")
    projects = _texts(top["projects"], "projects")
    _require(bool(projects) and all(PurePosixPath(item).is_absolute() for item in projects), "projects",
             "must be a list of absolute paths, not empty")
    notify = _texts(top["notify_command"], "notify_command")
    _require(not notify or PurePosixPath(notify[0]).is_absolute(), "notify_command", "the program must be an absolute path")
    _require(isinstance(top["titles"], dict), "titles", "must be a table")
    _require(len({name.casefold() for name in top["titles"]}) == len(top["titles"]), "titles",
             "two apps have names that differ only in capitals, so they would share one folder on the Mac: rename one")
    tools = _table(top["tools"], "tools", _TOOL_KEYS)

    policy = Policy(
        enabled=_bool(top["enabled"], "enabled"),
        expires=expires,
        consoles=consoles,
        projects=projects,
        notify_command=notify,
        titles=MappingProxyType({name: _title(value) for name, value in top["titles"].items()}),
        tools=MappingProxyType({key: _bool(tools[key], f"tools.{key}") for key in _TOOL_KEYS}),
        quiet_hours=_quiet_hours(top["quiet_hours"]),
        network=_network(top["network"], draft),
        latch=_latch(top["latch"]),
        proofs=_proofs(top["proofs"], today),
        full_control=_bool(top.get("full_control", False), "full_control"),
        module_update=_module_update(top.get("module_update", "off")),
    )
    if not policy.enabled:
        raise PolicyError("disabled", "enabled is false")
    if policy.expires < today:
        raise PolicyError("expired", "expires: that day has passed")
    _check_proofs(policy)
    return policy


# ------------------------------------------------------------------------------------------------------------- proofs
def allows(policy: Policy, console_id: str, switch: str) -> bool:
    """True when ``switch`` is on and, for a switch that needs proof rows, the rows count for ``console_id``."""
    if not _switched_on(policy, switch):
        return False
    return switch not in REQUIRED_ROWS or console_id in policy.proofs.consoles


def module_update_allowed(policy: Policy | None, console_id: str) -> bool:
    """True when the rules let a chat update Rosalina-MCP on ``console_id``: their own line says "auto", the console
    has full control (which needs rules in date) and ``latch.mode`` is "recover", so a dead update can be settled."""
    return (policy is not None and policy.module_update == "auto" and policy.latch.mode == "recover"
            and allows(policy, console_id, "full_control"))


def proofs_on_other_build(policy: Policy, running_build: int) -> list[str]:
    """The sorted row ids, of switched-on switches, that passed on another module build. It informs, never refuses."""
    return sorted(row_id
                  for switch, rows in REQUIRED_ROWS.items() if _switched_on(policy, switch)
                  for row_id in rows if policy.proofs.rows[row_id].build != running_build)


# ----------------------------------------------------------------------------------------------------------- consoles
def covers(policy: Policy, console_id: str, enabled_ids: Collection[str]) -> bool:
    """True when ``console_id`` is enabled now and the policy takes it. Pass the ids of ``consoles.audit().slots``."""
    if console_id not in enabled_ids:
        return False
    return policy.consoles == EVERY_PAIRED or console_id in policy.consoles


# --------------------------------------------------------------------------------------------- the installed file
class _RealFs:
    """The two file calls ``load_installed`` makes; tests pass a fake to set the owner and mode."""

    def lstat(self, path: Path) -> os.stat_result:
        return os.lstat(path)

    def read_bytes(self, path: Path) -> bytes:
        return path.read_bytes()


REAL_FS = _RealFs()


CLOCK_SLACK_S = 600  # how far the clock may lie behind a file's last write


def clock_behind(written: float | None, now: float) -> bool:
    """True when ``now`` is more than ``CLOCK_SLACK_S`` earlier than ``written``, a file's last write (None: no file). Then
    the clock was set back, and every time it says is too early."""
    return written is not None and now < written - CLOCK_SLACK_S


def _check_owned(fs: _RealFs, path: Path, *, folder: bool) -> os.stat_result:
    """Refuse ``path`` unless it is no link, root's, and not writable by group or others."""
    what = "a folder above the policy file" if folder else "the policy file"
    try:
        info = fs.lstat(path)
    except FileNotFoundError:
        raise PolicyError("absent", f"{what}: is not there") from None
    except OSError:
        raise PolicyError("unreadable", f"{what}: cannot be examined") from None
    if stat.S_ISLNK(info.st_mode):
        raise PolicyError("symlink", f"{what}: must not be a symbolic link")
    if info.st_uid != 0:
        raise PolicyError("not_root_owned", f"{what}: must belong to root")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise PolicyError("folder_writable" if folder else "writable", f"{what}: must not be writable by group or others")
    if not folder and not stat.S_ISREG(info.st_mode):
        raise PolicyError("unreadable", f"{what}: is not a plain file")
    return info


def _check_term(policy: Policy, today: date) -> None:
    if (policy.expires - today).days > MAX_TERM_DAYS:
        raise PolicyError("term_too_long", f"expires: may be at most {MAX_TERM_DAYS} days ahead")


def _check_off_file(fs: _RealFs) -> None:
    """Refuse unless ``OFF_PATH`` is there, plain, root's, append-only and empty: every other state means full control is off."""
    try:
        info = fs.lstat(OFF_PATH)
    except OSError:
        raise PolicyError("full_control_off", "full control: its off file is not there or cannot be examined") from None
    for ok, rule in ((stat.S_ISREG(info.st_mode), "is not a plain file"),
                     (info.st_uid == 0, "does not belong to root"),
                     (bool(getattr(info, "st_flags", 0) & stat.SF_APPEND), "is not append-only"),
                     (info.st_size == 0, "is not empty: full control was switched off")):
        if not ok:
            raise PolicyError("full_control_off", f"full control: its off file {rule}")


def load_installed(*, today: date, fs: _RealFs = REAL_FS) -> Policy:
    """The policy at ``POLICY_PATH``, the only place read. Raises PolicyError when it or a folder above it is not safe, or when
    the file has full control and the off file does not allow it."""
    return load_installed_with_bytes(today=today, fs=fs)[0]


def load_installed_with_bytes(*, today: date, fs: _RealFs = REAL_FS) -> tuple[Policy, bytes]:
    """``load_installed`` with the bytes that were judged."""
    written = getattr(_check_owned(fs, POLICY_PATH, folder=False), "st_mtime", None)
    for above in POLICY_PATH.parents:
        _check_owned(fs, above, folder=True)
    if clock_behind(written, clocks.time()):  # before the file's days are judged: a clock set back stretches them
        raise PolicyError("clock_behind", "the Mac's clock is more than 10 minutes behind the last write of the signed rules "
                                          "file: set the clock right")
    try:
        data = fs.read_bytes(POLICY_PATH)
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise PolicyError("unreadable", "the policy file: cannot be read as text") from None
    policy = parse_policy(text, today=today)
    _check_term(policy, today)  # also here: a file copied into place without the check must not run for years
    if policy.full_control:
        _check_off_file(fs)
    return policy, data


def check_draft(text: str, *, today: date) -> Policy:
    """Judge a file not installed yet: the router lines may be empty, the term limit holds."""
    policy = parse_policy(text, today=today, draft=True)
    _check_term(policy, today)
    return policy


def days_left(policy: Policy, today: date) -> int:
    """Days from ``today`` to ``expires`` (0 on the last day that counts)."""
    return (policy.expires - today).days


def warns(policy: Policy, today: date) -> bool:
    """True when ``WARN_DAYS`` or fewer are left."""
    return days_left(policy, today) <= WARN_DAYS


# ------------------------------------------------------------------------------------------------------------ network
_ROUTE, _ARP, _SCUTIL = "/sbin/route", "/usr/sbin/arp", "/usr/sbin/scutil"
_SERVICE_KEY = re.compile(r"State:/Network/Service/[0-9A-Fa-f-]{36}/IPv4")
_NO_ROUTER = "cannot read the home router; is a VPN on?"
_MAC_PART = re.compile(r"[0-9A-Fa-f]{1,2}")
_INTERFACE = re.compile(r"[a-z][a-z0-9]{0,15}")  # also keeps a parsed word from being read as an option


def check_console_host(host: str) -> None:
    """Refuse unless ``host`` is a private IPv4 literal that is not this machine; a name cannot be proven private."""
    try:
        address = ipaddress.IPv4Address(host) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or not address.is_private or address.is_loopback or address.is_unspecified or address.is_reserved:
        raise PolicyError("not_private", "a console's host must be a private IPv4 address")


def gateway_hash(salt_hex: str, mac: str) -> str:
    """sha256 over the salt bytes and the router's address, lower case with two digits per part."""
    parts = mac.split(":")
    if len(parts) != 6 or not all(_MAC_PART.fullmatch(part) for part in parts):
        raise PolicyError("gateway_unreadable", _NO_ROUTER)
    plain = ":".join(part.lower().zfill(2) for part in parts)
    return hashlib.sha256(bytes.fromhex(salt_hex) + plain.encode("ascii")).hexdigest()


def check_gateway(policy: Policy, mac: str) -> None:
    """Refuse unless the router at ``mac`` is the recorded one."""
    found = gateway_hash(policy.network.gateway_salt, mac)
    if not hmac.compare_digest(found, policy.network.gateway_hash):
        raise PolicyError("not_home_network", "network.gateway_hash: this is not the recorded home router")


def _output(run: Callable[..., subprocess.CompletedProcess], command: list[str], words: str | None = None) -> str:
    given = {"stdin": subprocess.DEVNULL} if words is None else {"input": words}
    try:
        done = run(command, **given, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
                   encoding="ascii", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        raise PolicyError("gateway_unreadable", _NO_ROUTER) from None
    if done.returncode != 0:
        raise PolicyError("gateway_unreadable", _NO_ROUTER)
    return done.stdout


def _found(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise PolicyError("gateway_unreadable", _NO_ROUTER)
    return match.group(1)


def _router(console_host: str, run: Callable[..., subprocess.CompletedProcess]) -> tuple[str, str]:
    """The interface that reaches the console and the router's IPv4 address on it."""
    check_console_host(console_host)
    interface = _found(r"^\s*interface:\s*(\S+)\s*$", _output(run, [_ROUTE, "-n", "get", console_host]))
    if _INTERFACE.fullmatch(interface) is None:
        raise PolicyError("gateway_unreadable", _NO_ROUTER)
    gateway = _found(r"^\s*gateway:\s*(\S+)\s*$", _output(run, [_ROUTE, "-n", "get", "-ifscope", interface, "default"]))
    try:
        ipaddress.IPv4Address(gateway)
    except ValueError:
        raise PolicyError("gateway_unreadable", _NO_ROUTER) from None
    return interface, gateway


def read_gateway_mac(console_host: str, *, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """The hardware address of the router on the interface that reaches the console, so a VPN that takes the default
    route does not hide it. The address is returned for hashing only: never print, log or store it."""
    _interface, gateway = _router(console_host, run)
    return _found(r" at ((?:[0-9A-Fa-f]{1,2}:){5}[0-9A-Fa-f]{1,2}) ", _output(run, [_ARP, "-n", gateway]))


def read_gateway_record(console_host: str, *, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """As ``read_gateway_mac``, from macOS's own record of the network: ``arp`` answers "no entry" to a program that a Mac
    app started (measured 2026-12-29, macOS 27.3). Only a record of the same interface and router address counts."""
    interface, gateway = _router(console_host, run)
    for key in _SERVICE_KEY.findall(_output(run, [_SCUTIL], "list State:/Network/Service/.*/IPv4\nquit\n")):
        shown = _output(run, [_SCUTIL], f"show {key}\nquit\n")
        fields = dict(re.findall(r"^\s*(\w+) : (\S+)\s*$", shown, re.MULTILINE))
        if fields.get("InterfaceName") == interface and fields.get("ARPResolvedIPAddress") == gateway:
            return _found(r"^((?:[0-9A-Fa-f]{1,2}:){5}[0-9A-Fa-f]{1,2})$", fields.get("ARPResolvedHardwareAddress", ""))
    raise PolicyError("gateway_unreadable", _NO_ROUTER)


def record_gateway(text: str, mac: str, salt_hex: str) -> str:
    """Return the draft ``text`` with its two empty router lines filled; refuse when one is not there."""
    if _SALT.fullmatch(salt_hex) is None:
        raise PolicyError("bad_value", "network.gateway_salt: must be 32 hex digits")
    for key, value in (("gateway_salt", salt_hex.lower()), ("gateway_hash", gateway_hash(salt_hex, mac))):
        text, count = re.subn(rf'^([ \t]*{key}[ \t]*=[ \t]*)""', rf'\g<1>"{value}"', text, flags=re.MULTILINE)
        if count != 1:
            raise PolicyError("missing_key", f"network.{key}: the draft needs exactly one empty line for it")
    return text


# ------------------------------------------------------------------------------------------------ hours and summary
def in_quiet_hours(policy: Policy, now: datetime) -> bool:
    """True from ``start`` up to, not including, ``end``; the span may cross midnight. ``now`` is local time."""
    start, end, clock = policy.quiet_hours.start, policy.quiet_hours.end, now.time()
    if start < end:
        return start <= clock < end
    return clock >= start or clock < end


_SWITCH_NAMES = {"input": "input", "screens": "screens", "files_own": "own files", "install_own": "own installs",
                 "sound": "sound", "stereo": "stereo", "debugger_own": "debugger", "wireless_off": "Wi-Fi off",
                 "room_mic": "room microphone", "stimuli": "stimuli"}


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def describe(policy: Policy) -> list[str]:
    """Plain lines saying what the policy allows: counts and switches, never a name, title id, folder or address."""
    consoles = "every paired console" if policy.consoles == EVERY_PAIRED else _count(len(policy.consoles), "listed console")
    finds = sorted({find for title in policy.titles.values() for find in title.scan_ok})
    found = f" ({', '.join(finds)})" if finds else ""
    hours = f"{policy.quiet_hours.start:%H:%M} to {policy.quiet_hours.end:%H:%M}"
    never = sorted({combo for title in policy.titles.values() for combo in title.never_keys})
    held = f" ({', '.join(never)})" if never else ""
    return [
        f"Runs until the end of {policy.expires}",
        f"Consoles: {consoles}",
        f"Projects: {len(policy.projects)}",
        f"Apps: {_count(len(policy.titles), 'app')}",
        f"Scan finds allowed: {len(finds)}{found}",
        f"Key combinations never sent: {len(never)}{held}",
        *(f"{_SWITCH_NAMES[key]}: {_yes(policy.tools[key])}" for key in _TOOL_KEYS),
        f"Quiet hours: {hours}",
        f"Latch: {policy.latch.mode}, at most {policy.latch.max_recoveries_per_day} recoveries a day",
        f"Restart with an app open: {_yes(policy.latch.reboot_open_app)}",
        f"Phone command: {_yes(bool(policy.notify_command))}",
        f"Proof rows: {len(policy.proofs.rows)}, for {_count(len(policy.proofs.consoles), 'console')}",
        *(_full_control_lines(policy) if policy.full_control else ()),
        *(["A chat may update Rosalina-MCP under full control: yes"] if policy.module_update == "auto" else ()),
    ]


def _full_control_lines(policy: Policy) -> list[str]:
    uncommitted = sum(title.install_uncommitted for title in policy.titles.values())
    saving = sum(title.chats_may_save for title in policy.titles.values())
    return ["Full control: yes",
            f"Uncommitted builds install: {_count(uncommitted, 'app')}",
            f"A chat may write in the save folder: {_count(saving, 'app')}"]
