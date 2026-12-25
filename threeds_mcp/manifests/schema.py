"""The manifest schema and its strict loader (``tomllib``).

A manifest is a safety input: unknown keys are refused (named), every value is type- and range-checked,
and the result carries two SHA-256 digests of its canonical form: ``digest`` (everything) and
``widening_digest`` (only the fields in :data:`WIDENING_FIELDS`, which decide what the server may do).
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from threeds_mcp.files.policy import wall_allows
from threeds_mcp.gdb.policy import is_denied
from threeds_mcp.files.paths import IMAGE_EXTENSIONS, MAX_PATH_CHARS, SCHEME, PathError, canonical, is_under, key as path_key
from threeds_mcp.idents import MAX_IDENT_CHARS
from threeds_mcp.testapp import TEST_APP_NAME, TEST_APP_TITLE_ID

MAX_MANIFEST_BYTES = 64 * 1024
MAX_PATHS = 32
MAX_SYMBOLS = 64
MAX_BREAK_NAMES = 16
MAX_SYMBOL_SIZE = 16 * 1024 * 1024
MAX_SAVE_SIZE = 128 * 1024 * 1024
PROCESS_NAME_KERNEL_CHARS = 8  # osdata reports the first 8 characters
PROCESS_NAME_MAX = 32
ORDINARY_APP_TITLE_HIGH = "00040000"  # the high 32 bits of an ordinary application (3dbrew "Title IDs"); not modules/applets/DLC
# Trees a manifest may ask to write (``writable``, ``saves``): sdmc:/<root>/<name>/..., at least two segments deep.
WRITABLE_ROOTS = frozenset({"3ds-mcp", "3ds"})
# HF-AF (C1-HANDSFREE-REV3 2, Q12): top-level folders no manifest may name as its ``app_folder``, on top of the console wall's own list.
APP_FOLDER_NEVER = frozenset({"dcim", "private", "nintendo dsiware"})
PROBE_TREE = "sdmc:/3ds-mcp/probe"  # the probe folders (Phase 3 PLAN 3.7): never a writable, saved or transient path of a manifest
PROBE_PROC8 = re.compile(r"[0-9A-Za-z_-]{1,8}")  # a probe folder name = process8; the same rule the app's path builder applies

# The fields that decide what the server may do with an app. A change to any of them makes the manifest
# pending again (a guard ``confirm``); a change only to the others (``title``, comments,
# formatting, key order) does not. ``save_size`` is a widening field (the link install
# leans on it). ``symbols`` covers each symbol's NAME and SIZE, never its address (an address
# is only a cross-check; a rebuild moves it, W1-1).
WIDENING_FIELDS = (
    "title_id",
    "process_name",
    "media",
    "combo_inert",
    "writable",
    "logs",
    "saves",
    "symbols",
    "build_id_symbol",
    "frame_symbol",
    # Phase 2 (PLAN 5, 8.5): what the install, launch and close tools may do with the app.
    "save_size",
    "kill_safe",
    "backup",
    "transient",
    # Review E-2: these two decide what the server copies to the host (read scope), so editing them must re-pend.
    "optional_saves",
    "save_copy_kib",
    # Phase 3 (PLAN 5): lets the server make the app write files in its probe folder; present in the snapshot ONLY when the
    # manifest has a ``probe`` (so manifests accepted before Phase 3 keep their digest and stay accepted).
    "probe",
    # KIT-PLAN R10.1 (K4a): the project's repo folder decides which build record the C10 scan trusts. In the snapshot ONLY when
    # the manifest names one, so manifests accepted before K4a keep their digest and stay accepted.
    "repo",
    # KIT-PLAN 2.K4b: the kind of manifest ("" an app; "hbldr_host" the title the loader starts a .3dsx in). In the snapshot ONLY when set.
    "kind",
    # HF-AF: the app's own top-level folder (saves, optional_saves, backup and transient may lie below it: reads only, never ``writable``).
    # In the snapshot ONLY when set, so manifests accepted before HF-AF keep their digest and stay accepted.
    "app_folder",
    # AT1a: the longest the assistant may HOLD a button, the circle pad or the touch screen in this app (n3ds_hold). In the
    # snapshot ONLY when not 0, so manifests accepted before AT1a keep their digest and stay accepted.
    "max_hold_ms",
    # B5: ``net`` lets the server start a stub network service on this computer and write its address into the app's own
    # folder. In the snapshot ONLY when set, so manifests accepted before B5 keep their digest and stay accepted.
    "net",
)

# B5 (legal gate L0): ``net`` is for our own builds only, by title id; a declared ``repo`` does not count. Pinned by test to
# tools/own_title_ids.txt.
OWN_TITLE_IDS = frozenset(
    {"000400000F3DE700", "000400000F3DBA00", "000400000F3DE800", "000400000F3DE900", "000400000F3DEA00"}
)
NET_ADDRESS_MAX_CHARS = 96

MIN_MAX_HOLD_MS = 200  # a hold key below the short cap's own 200 ms is never useful: 1..199 is refused
MAX_MAX_HOLD_MS = 9800

HOST_KIND = "hbldr_host"
_KINDS = frozenset({"", HOST_KIND})
_HOST_KEYS = frozenset({"kind", "title", "title_id", "process_name", "media"})  # a host has no ELF, regions, saves or symbols

_TOP_KEYS = frozenset(
    {"title", "title_id", "process_name", "media", "combo_inert", "writable", "save_size", "saves", "logs",
     "symbols", "symbol", "build_id_symbol", "frame_symbol",
     "kill_safe", "save_copy_kib", "optional_saves", "backup", "transient", "install_proof", "boot_ms", "quiet_ms", "probe", "repo", "break_at", "kind", "app_folder", "max_hold_ms", "net"}  # fmt: skip
)
# build_id: the app's boot.txt build id proves the install (apps that write one, the test app).
# title_list: after a link install, TITLE_LIST shows the title id with the TMD's version (request X7).
# fbi_notify: FBI's own "Install finished." notify is the proof (any app; the default). Code reads were dropped (Guy).
_INSTALL_PROOF = frozenset({"build_id", "fbi_notify", "title_list"})  # title_list: the link's TITLE_LIST shows the id and TMD version (request X7)
MAX_SAVE_COPY_KIB = 64 * 1024  # 64 MiB of save copy at most
MAX_BOOT_MS = 120_000
MAX_QUIET_MS = 60_000
# Entries of these lists are read or checked by the server; a game image or install file is never one of them.
_IMAGE_EXTENSIONS = IMAGE_EXTENSIONS
_NO_IMAGE_LISTS = ("saves", "optional_saves", "logs", "backup", "transient")
_SYMBOL_KEYS = frozenset({"size", "address", "type"})
_PROBE_KEYS = frozenset({"boot"})
# A symbol's ``type`` (n3ds_peek): how allowed bytes are SHOWN; not widening. char[n] is capped so one name stays one read.
SYMBOL_TYPE = re.compile(r"(u8|u16|u32|u64|i8|i16|i32|i64|f32|bytes|char\[([1-9][0-9]{0,3})\])")
MAX_CHAR_TYPE = 4096
_TYPE_BYTES = {"u8": 1, "u16": 2, "u32": 4, "u64": 8, "i8": 1, "i16": 2, "i32": 4, "i64": 8, "f32": 4}
_MEDIA = frozenset({"sdmc", "gamecard"})
_TITLE_ID = re.compile(r"[0-9A-Fa-f]{16}")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{1,8}")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ELF_STEM = re.compile(r"[A-Za-z0-9_-]{1,32}")  # a title that may name an ELF file (W1-2)


class ManifestError(ValueError):
    """The manifest is refused; the text is the reason the status tool shows."""


@dataclass(frozen=True)
class SymbolSpec:
    """A declared global: its manifest ``address`` (a cross-check only) and optional ``size``."""

    name: str
    address: int
    size: int | None = None
    type: str = ""  # u8..u64, i8..i64, f32, char[n], bytes; "" = shown as bytes (not widening)


@dataclass(frozen=True)
class ManifestModel:
    """A validated manifest. ``name`` is the folder (recipes) or file stem (state dir)."""

    name: str
    title: str
    title_id: str
    process_name: str
    media: str
    combo_inert: bool
    save_size: int
    writable: tuple[str, ...]
    saves: tuple[str, ...]
    logs: tuple[str, ...]
    symbols: tuple[SymbolSpec, ...]
    build_id_symbol: str
    frame_symbol: str
    kill_safe: bool = False
    save_copy_kib: int = 0
    optional_saves: tuple[str, ...] = ()
    backup: tuple[str, ...] = ()
    transient: tuple[str, ...] = ()
    install_proof: str = "fbi_notify"
    boot_ms: int = 6000
    quiet_ms: int = 0
    probe: bool = False  # Phase 3: the app links the debug probe; its folder is sdmc:/3ds-mcp/probe/<process8>/
    probe_boot: str = ""  # ``probe.boot``: the boot file when it is not the logs entry ending in /boot.txt
    repo: str = ""  # K4a: the project's repo folder on this computer (absolute, or relative to the config folder); "" = none
    break_names: tuple[str, ...] = ()  # K7-4 break: the code functions a recipe's ``break.at`` may name (``[break_at] names``); never a data symbol
    kind: str = ""  # K4b: "" an app, "hbldr_host" the title the loader runs a .3dsx in (no ELF, no regions)
    app_folder: str = ""  # HF-AF: "sdmc:/<Name>", the app's own top-level folder (reads only); "" = none
    max_hold_ms: int = 0  # AT1a: the longest n3ds_hold may hold in this app; 0 = no hold, else 200..9800
    net_address_file: str = ""  # B5: ``net.address_file``, the file a net fixture's address is written to; "" = no network
    digest: str = ""
    widening_digest: str = ""
    widening: dict[str, Any] = field(default_factory=dict)

    @property
    def process8(self) -> str:
        """The name as the kernel's process list reports it (first 8 characters)."""
        return self.process_name[:PROCESS_NAME_KERNEL_CHARS]

    def symbol(self, name: str) -> SymbolSpec | None:
        """The declared symbol called ``name``."""
        return next((s for s in self.symbols if s.name == name), None)


def valid_name(name: str) -> bool:
    """True for a manifest name the registry accepts (lower-case slug)."""
    return _NAME.fullmatch(name) is not None


def _shown(value: object) -> str:
    text = "".join(c if 0x20 <= ord(c) < 0x7F else "?" for c in str(value)[:40])
    return repr(text)


def _expect(table: dict[str, Any], key: str, kind: type, *, required: bool = False, default: Any = None) -> Any:
    if key not in table:
        if required:
            raise ManifestError(f"missing required key {key!r}")
        return default
    value = table[key]
    if type(value) is not kind:  # exact: bool is not int, dates are not text
        raise ManifestError(f"key {key!r} must be {kind.__name__}")
    return value


def _printable(text: str, low: int, high: int, what: str) -> str:
    if not low <= len(text) <= high or any(not 0x20 <= ord(c) < 0x7F for c in text):
        raise ManifestError(f"{what} must be {low} to {high} printable ASCII characters")
    return text


def _manifest_path(item: object) -> str:
    """Lane F's ``canonical`` (one path rule for the whole server), keeping a directory's trailing ``/``; the
    slash counts toward the length limit (the stricter of the two lanes' rules)."""
    path = canonical(item, allow_trailing_slash=True)  # type: ignore[arg-type]  # canonical refuses non-text itself
    if isinstance(item, str) and item.endswith("/"):
        path += "/"
    if len(path) > MAX_PATH_CHARS:
        raise PathError(f"path is longer than {MAX_PATH_CHARS} characters")
    return path


def _paths(
    table: dict[str, Any], key: str, *, allow_list: bool, granted: tuple[tuple[str, ...], ...] = (), app: str = "", app_equal: bool = False
) -> tuple[str, ...]:
    """The canonical paths of list ``key``. ``app`` is the manifest's ``app_folder`` (``sdmc:/<Name>``, "" = none): a path
    strictly below it is allowed too, and ``app_equal`` also lets a path equal it (``transient`` only). Only the lists that
    pass ``app`` take the branch: ``writable`` never does (HF-AF, B1)."""
    raw = _expect(table, key, list, default=[])
    if len(raw) > MAX_PATHS:
        raise ManifestError(f"key {key!r} has more than {MAX_PATHS} paths")
    app_part = path_key(app)[len(SCHEME) :] if app else ""
    result: list[str] = []
    seen: set[tuple[str, ...]] = set()
    for item in raw:
        try:
            path = _manifest_path(item)
        except PathError as exc:
            raise ManifestError(f"key {key!r}: {exc}") from exc
        parts = tuple(path_key(path)[len(SCHEME) :].rstrip("/").split("/"))
        under_grant = any(len(parts) > len(g) and parts[: len(g)] == g for g in granted)
        under_app = bool(app_part) and parts[0] == app_part and (len(parts) > 1 or app_equal)
        if allow_list and (len(parts) < 2 or parts[0] not in WRITABLE_ROOTS) and not under_grant and not under_app:
            raise ManifestError(f"key {key!r}: {_shown(path)} {_path_rule(key, bool(granted))}")
        if parts in seen:
            raise ManifestError(f"key {key!r} lists {_shown(path)} twice")
        seen.add(parts)
        result.append(path)
    return tuple(result)


def _path_rule(key: str, has_grants: bool) -> str:
    """The refusal text of a list path outside ``/3ds-mcp`` and ``/3ds`` (the grant clause only when grants were passed)."""
    text = "must be sdmc:/3ds-mcp/<name>/... or sdmc:/3ds/<name>/..."
    if key == "writable":
        text += " (writable never takes app_folder: writes outside /3ds go over the console grant)"
    else:
        text += " (saves, optional_saves, backup, transient: also below the manifest's app_folder)"
    return text + (" (or below a granted folder)" if has_grants else "")


def _app_folder(table: dict[str, Any]) -> str:
    """``app_folder = "sdmc:/<Name>"``: the app's own top-level folder, whose saves may be read (HF-AF). Exactly one segment;
    never a writable root, a folder the console wall refuses to grant, or one of :data:`APP_FOLDER_NEVER`."""
    value = _expect(table, "app_folder", str, default="")
    if not value:
        if "app_folder" in table:
            raise ManifestError("app_folder must name a folder: sdmc:/<Name>")
        return ""
    try:
        path = canonical(value)
    except PathError as exc:
        raise ManifestError(f"app_folder: {exc}") from exc
    name = path[len(SCHEME) :]
    if "/" in name:
        raise ManifestError(f"app_folder: {_shown(path)} must be one folder directly under sdmc:/")
    if name.casefold() in WRITABLE_ROOTS:
        raise ManifestError(f"app_folder: {_shown(path)} is a writable root, not an app's own folder")
    if name.casefold() in APP_FOLDER_NEVER:
        raise ManifestError(f"app_folder: {_shown(path)} is never an app's own folder")
    if not wall_allows("grant", f"/{name}"):
        raise ManifestError(f"app_folder: {_shown(path)} is a system folder the console wall refuses")
    return path


def _refuse_images(lists: dict[str, tuple[str, ...]]) -> None:
    """A game image or install file is never read or checked: refuse it in every list the server touches."""
    for key in _NO_IMAGE_LISTS:
        for path in lists[key]:
            if path.rstrip("/").casefold().endswith(_IMAGE_EXTENSIONS):
                raise ManifestError(f"key {key!r}: {_shown(path)} is a game image or install file; those are never read")


def _bounded_int(table: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = _expect(table, key, int, default=default)
    if not low <= value <= high:
        raise ManifestError(f"{key} must be {low} to {high}")
    return value


def _max_hold_ms(table: dict[str, Any]) -> int:
    """``max_hold_ms``: 0 (the default, no hold) or ``MIN_MAX_HOLD_MS`` to ``MAX_MAX_HOLD_MS``; 1 to 199 is refused."""
    value = _bounded_int(table, "max_hold_ms", 0, 0, MAX_MAX_HOLD_MS)
    if 0 < value < MIN_MAX_HOLD_MS:
        raise ManifestError(f"max_hold_ms must be 0 or {MIN_MAX_HOLD_MS} to {MAX_MAX_HOLD_MS}")
    return value


def _symbols(table: dict[str, Any]) -> tuple[SymbolSpec, ...]:
    names = _expect(table, "symbols", list, default=[])
    tables = _expect(table, "symbol", dict, default={})
    if len(names) > MAX_SYMBOLS:
        raise ManifestError(f"more than {MAX_SYMBOLS} symbols")
    seen: set[str] = set()
    for name in names:
        if type(name) is not str or not _IDENT.fullmatch(name):
            raise ManifestError("symbols must be C identifiers")
        if name in seen:
            raise ManifestError(f"symbol {name!r} is listed twice")
        seen.add(name)
    for extra in tables:
        if extra not in seen:
            raise ManifestError(f"[symbol.{extra}] table for a symbol not listed in 'symbols'")
    result = []
    for name in names:
        entry = tables.get(name)
        if type(entry) is not dict:
            raise ManifestError(f"symbol {name!r} has no [symbol.{name}] table")
        for key in entry:
            if key not in _SYMBOL_KEYS:
                raise ManifestError(f"unknown key {_shown(key)} in [symbol.{name}]")
        address = entry.get("address")
        if type(address) is not str or not _ADDRESS.fullmatch(address):
            raise ManifestError(f"[symbol.{name}] address must be a hex string like \"0x00121000\"")
        size = entry.get("size")
        if size is not None and (type(size) is not int or not 0 <= size <= MAX_SYMBOL_SIZE):
            raise ManifestError(f"[symbol.{name}] size must be an integer from 0 to {MAX_SYMBOL_SIZE}")
        kind = entry.get("type", "")
        if type(kind) is not str or (kind and not SYMBOL_TYPE.fullmatch(kind)):
            raise ManifestError(f"[symbol.{name}] type must be u8 u16 u32 u64 i8 i16 i32 i64 f32 bytes or char[1..{MAX_CHAR_TYPE}]")
        wanted = _TYPE_BYTES.get(kind, int(kind[5:-1]) if kind.startswith("char[") else 0)
        if kind.startswith("char[") and wanted > MAX_CHAR_TYPE:
            raise ManifestError(f"[symbol.{name}] type {kind} is longer than {MAX_CHAR_TYPE} bytes")
        if wanted and size is not None and wanted > size:
            raise ManifestError(f"[symbol.{name}] type {kind} needs {wanted} bytes, the symbol is declared with {size}")
        result.append(SymbolSpec(name, int(address, 16), size, kind))
    return tuple(result)


def _symbol_ref(table: dict[str, Any], key: str, default: str, declared: set[str]) -> str:
    value = _expect(table, key, str, default=None)
    if value is None:
        return default if default in declared else ""
    if value not in declared:
        raise ManifestError(f"key {key!r} names a symbol that is not in 'symbols'")
    return value


def _widening_snapshot(model: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for key in WIDENING_FIELDS:
        if key == "probe":
            if model["probe"]:
                snapshot["probe"] = {"boot": model["probe_boot"]}
            continue
        if key == "repo":
            if model["repo"]:
                snapshot["repo"] = model["repo"]
            continue
        if key == "kind":
            if model["kind"]:
                snapshot["kind"] = model["kind"]
            continue
        if key == "app_folder":
            if model["app_folder"]:
                snapshot["app_folder"] = model["app_folder"]
            continue
        if key == "max_hold_ms":
            if model["max_hold_ms"]:
                snapshot["max_hold_ms"] = model["max_hold_ms"]
            continue
        if key == "net":
            if model["net_address_file"]:
                snapshot["net"] = {"address_file": model["net_address_file"]}
            continue
        value = model[key]
        if key in ("writable", "logs", "saves", "backup", "transient", "optional_saves"):
            value = sorted(value, key=lambda p: p.casefold())
        elif key == "symbols":
            value = {s.name: {"size": s.size} for s in sorted(value, key=lambda s: s.name)}
        snapshot[key] = value
    return snapshot


def _refuse_probe_tree(lists: dict[str, tuple[str, ...]]) -> None:
    """No manifest may name a path under ``sdmc:/3ds-mcp/probe/`` as something the server writes, copies or expects to be
    gone: the probe folder always exists while a probe build runs, and only ``appprobe`` may touch it (PLAN 3.7, M4)."""
    for key in ("transient", "backup", "saves", "writable", "optional_saves"):
        for path in lists[key]:
            if is_under(path_key(path).rstrip("/"), path_key(PROBE_TREE)):
                raise ManifestError(f"key {key!r}: {_shown(path)} is in the probe folder tree ({PROBE_TREE}/), which only the probe may use")


def _probe(table: dict[str, Any], process_name: str, logs: tuple[str, ...]) -> tuple[bool, str]:
    """(has a probe, its ``boot`` path or ""). ``probe = { boot = "<path>" }``: ``boot`` is optional. Inside the probe tree
    the only boot file is ``<own folder>/boot.txt``; outside it the file must also be a ``logs`` entry (the generic
    ``get`` reads only those)."""
    if "probe" not in table:
        return False, ""
    entry = _expect(table, "probe", dict, required=True)
    for key in entry:
        if key not in _PROBE_KEYS:
            raise ManifestError(f"unknown key {_shown(key)} in [probe]")
    proc8 = process_name[:PROCESS_NAME_KERNEL_CHARS]
    if not PROBE_PROC8.fullmatch(proc8):
        raise ManifestError(f"probe: the first 8 characters of process_name ({_shown(proc8)}) are not a legal probe folder name [0-9A-Za-z_-]{{1,8}}")
    boot = _expect(entry, "boot", str, default="")
    if not boot:
        return True, ""
    try:
        path = _manifest_path(boot)
    except PathError as exc:
        raise ManifestError(f"probe.boot: {exc}") from exc
    if path.endswith("/"):
        raise ManifestError("probe.boot must name a file")
    if is_under(path_key(path), path_key(PROBE_TREE)):
        if path_key(path) != path_key(f"{PROBE_TREE}/{proc8}/boot.txt"):
            raise ManifestError(f"probe.boot inside {PROBE_TREE}/ must be {PROBE_TREE}/{proc8}/boot.txt")
    elif path_key(path) not in {path_key(item) for item in logs}:
        raise ManifestError("probe.boot outside the probe folder must also be listed in 'logs'")
    return True, path


MAX_REPO_CHARS = 256


def _break_names(table: dict[str, Any], symbols: tuple[SymbolSpec, ...]) -> tuple[str, ...]:
    """``[break_at] names``: code functions of the app a recipe may break on (K7-4 break). The ``[symbol.*]`` entries are data
    (n3ds_break refuses a data address), so a name here may not also be a symbol; the ELF check is ``resolve`` (FUNC in .text)."""
    entry = _expect(table, "break_at", dict, default={})
    for key in entry:
        if key != "names":
            raise ManifestError(f"unknown key {_shown(key)} in [break_at]")
    names = entry.get("names", [])
    if type(names) is not list:
        raise ManifestError("[break_at] names must be a list")
    if len(names) > MAX_BREAK_NAMES:
        raise ManifestError(f"more than {MAX_BREAK_NAMES} break names")
    data = {s.name for s in symbols}
    seen: list[str] = []
    for name in names:
        if type(name) is not str or not _IDENT.fullmatch(name):
            raise ManifestError("[break_at] names must be C identifiers")
        if len(name) > MAX_IDENT_CHARS:  # a recipe's break.at cannot name a longer one, so it would be dead
            raise ManifestError(f"[break_at] name {name[:12]!r}... is over {MAX_IDENT_CHARS} characters")
        if name in data:
            raise ManifestError(f"[break_at] name {name!r} is a data symbol; a break names a function")
        if name in seen:
            raise ManifestError(f"[break_at] name {name!r} is listed twice")
        seen.append(name)
    return tuple(seen)


def _repo(table: dict[str, Any]) -> str:
    """``repo``: where the project's ``build-record.json`` lives (K4a, R10.1). Printable ASCII, no ``..`` segment; a relative
    path is read against the config folder, where the manifests live. Never written into a tracked file of this repo."""
    value = _expect(table, "repo", str, default="")
    if not value:
        return ""
    if len(value) > MAX_REPO_CHARS or any(not 0x20 <= ord(c) < 0x7F for c in value):
        raise ManifestError(f"repo must be 1 to {MAX_REPO_CHARS} printable ASCII characters")
    if ".." in value.replace("\\", "/").split("/"):
        raise ManifestError("repo must not contain a .. segment")
    return value


def _net(table: dict[str, Any], title_id: str, writable: tuple[str, ...]) -> str:
    """``net = { address_file = "<path>" }`` (B5): a .txt file below one of this manifest's ``writable`` folders, outside the
    probe tree. Only for our own builds (:data:`OWN_TITLE_IDS`). "" when the key is absent."""
    if "net" not in table:
        return ""
    entry = _expect(table, "net", dict, required=True)
    if set(entry) != {"address_file"}:
        raise ManifestError("net takes exactly one key, address_file")
    if title_id.upper() not in OWN_TITLE_IDS:
        raise ManifestError("net_not_own_build: the net key is only for our own builds (tools/own_title_ids.txt)")
    try:
        path = _manifest_path(_expect(entry, "address_file", str, required=True))
    except PathError as exc:
        raise ManifestError(f"net.address_file: {exc}") from exc
    if len(path) > NET_ADDRESS_MAX_CHARS or not path.endswith(".txt"):
        raise ManifestError(f"net.address_file must be a .txt file path of at most {NET_ADDRESS_MAX_CHARS} characters")
    folders = [path_key(folder).rstrip("/") for folder in writable]
    if not any(is_under(path_key(path), folder) and path_key(path) != folder for folder in folders):
        raise ManifestError("net.address_file must be below one of the manifest's writable folders")
    if is_under(path_key(path), path_key(PROBE_TREE)):
        raise ManifestError(f"net.address_file is in the probe folder tree ({PROBE_TREE}/), which only the probe may use")
    return path


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def parse_manifest(name: str, raw: bytes | str, *, may_claim_test_app: bool = False, granted: Sequence[str] = ()) -> ManifestModel:
    """Validate manifest ``raw`` (TOML text) called ``name``; raise :class:`ManifestError` with the reason.

    ``may_claim_test_app`` is True only for a manifest from the repo's ``recipes/``: any other source that names
    the test app's title ID or process name is refused (W1-9). ``granted`` are the console's granted folders
    (``/folder`` form, PLAN 6.3a): a manifest path may also lie below one of them.
    """
    folders = tuple(tuple(g.lower().strip("/").split("/")) for g in granted if g.strip("/"))
    if not valid_name(name):
        raise ManifestError("manifest name must be 1 to 32 characters of a-z 0-9 _ -")
    data = raw.encode() if isinstance(raw, str) else raw
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        table = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, RecursionError, ValueError) as exc:
        raise ManifestError(f"not valid TOML ({type(exc).__name__})") from exc
    for key in table:
        if key not in _TOP_KEYS:
            raise ManifestError(f"unknown key {_shown(key)}")

    kind = _expect(table, "kind", str, default="")
    if kind not in _KINDS:
        raise ManifestError(f"kind must be {HOST_KIND!r} or absent")
    if kind == HOST_KIND:
        extra = sorted(key for key in table if key not in _HOST_KEYS)
        if extra:
            raise ManifestError(f"a {HOST_KIND} manifest has no ELF and no regions: {_shown(extra[0])} is not allowed")
    title_id = _expect(table, "title_id", str, required=True)
    if not _TITLE_ID.fullmatch(title_id):
        raise ManifestError("title_id must be 16 hex digits")
    if not title_id.upper().startswith(ORDINARY_APP_TITLE_HIGH):
        raise ManifestError("title_id must be an ordinary application (high half 00040000), not a system module, applet or DLC")
    process_name = _printable(_expect(table, "process_name", str, required=True), 1, PROCESS_NAME_MAX, "process_name")
    if is_denied(process_name) or is_denied(process_name[:PROCESS_NAME_KERNEL_CHARS]):
        raise ManifestError("process_name is on the never-attach list of system processes")
    title = _printable(_expect(table, "title", str, default=name), 1, 64, "title")
    media = _expect(table, "media", str, default="sdmc")
    if media not in _MEDIA:
        raise ManifestError("media must be 'sdmc' or 'gamecard'")
    combo_inert = _expect(table, "combo_inert", bool, default=False)
    save_size = _expect(table, "save_size", int, default=0)
    if not 0 <= save_size <= MAX_SAVE_SIZE:
        raise ManifestError(f"save_size must be 0 to {MAX_SAVE_SIZE}")
    kill_safe = _expect(table, "kill_safe", bool, default=False)
    install_proof = _expect(table, "install_proof", str, default="fbi_notify")
    if install_proof == "code_match":
        raise ManifestError("install_proof 'code_match' no longer exists (code reads were dropped); use 'fbi_notify' or 'build_id'")
    if install_proof not in _INSTALL_PROOF:
        raise ManifestError("install_proof must be 'build_id', 'fbi_notify' or 'title_list'")
    boot_ms = _bounded_int(table, "boot_ms", 6000, 100, MAX_BOOT_MS)
    quiet_ms = _bounded_int(table, "quiet_ms", 0, 0, MAX_QUIET_MS)
    app_folder = _app_folder(table)
    lists = {
        "saves": _paths(table, "saves", allow_list=True, granted=folders, app=app_folder),
        "optional_saves": _paths(table, "optional_saves", allow_list=True, granted=folders, app=app_folder),
        "backup": _paths(table, "backup", allow_list=True, granted=folders, app=app_folder),
        "transient": _paths(table, "transient", allow_list=True, granted=folders, app=app_folder, app_equal=True),
        "logs": _paths(table, "logs", allow_list=False),
    }
    _refuse_images(lists)
    writable = _paths(table, "writable", allow_list=True, granted=folders)
    _refuse_probe_tree({**lists, "writable": writable})
    probe, probe_boot = _probe(table, process_name, lists["logs"])
    copied = [path for key in ("saves", "optional_saves", "backup") for path in lists[key]]
    if len({path.casefold() for path in copied}) != len(copied):
        raise ManifestError("saves, optional_saves and backup list the same path twice")
    if "save_copy_kib" in table or copied:
        save_copy_kib = _bounded_int(table, "save_copy_kib", 0, 1, MAX_SAVE_COPY_KIB) if "save_copy_kib" in table else 0
        if copied and save_copy_kib == 0:
            raise ManifestError("save_copy_kib is required when saves, optional_saves or backup is non-empty")
    else:
        save_copy_kib = 0
    symbols = _symbols(table)
    declared = {s.name for s in symbols}
    fields: dict[str, Any] = {
        "title_id": title_id.upper(),
        "process_name": process_name,
        "media": media,
        "combo_inert": combo_inert,
        "writable": writable,
        "logs": lists["logs"],
        "saves": lists["saves"],
        "symbols": symbols,
        "build_id_symbol": _symbol_ref(table, "build_id_symbol", "g_build_id", declared),
        "frame_symbol": _symbol_ref(table, "frame_symbol", "g_frame", declared),
        "save_size": save_size,
        "kill_safe": kill_safe,
        "backup": lists["backup"],
        "transient": lists["transient"],
        "optional_saves": lists["optional_saves"],
        "save_copy_kib": save_copy_kib,
        "probe": probe,
        "probe_boot": probe_boot,
        "repo": _repo(table),
        "break_names": _break_names(table, symbols),
        "kind": kind,
        "app_folder": app_folder,
        "max_hold_ms": _max_hold_ms(table),
        "net_address_file": _net(table, title_id, writable),
    }
    is_id = fields["title_id"] == TEST_APP_TITLE_ID
    is_name = process_name == TEST_APP_NAME
    near_name = process_name[:PROCESS_NAME_KERNEL_CHARS] == TEST_APP_NAME  # the kernel cannot tell these apart
    if near_name and not is_name:
        raise ManifestError("process_name shares the test app's first 8 characters without being the test app")
    if is_id != is_name:
        raise ManifestError("claims only one of the test app's title ID and process name (both or neither)")
    if is_id and not may_claim_test_app:
        raise ManifestError("only a manifest in the repo's recipes/ may claim the test app's identity")
    snapshot = _widening_snapshot(fields)
    full = {
        **snapshot, "title": title, "install_proof": install_proof, "boot_ms": boot_ms, "quiet_ms": quiet_ms,
    }
    types = {s.name: s.type for s in symbols if s.type}
    if types:  # a symbol's type is shown, not allowed: it is in ``digest`` only, never in the widening snapshot
        full["symbol_types"] = types
    if fields["break_names"]:  # in ``digest`` only (not widening: n3ds_break itself checks the ELF), and only when named, so old digests stay
        full["break_names"] = sorted(fields["break_names"])
    return ManifestModel(
        name=name, title=title,
        install_proof=install_proof, boot_ms=boot_ms, quiet_ms=quiet_ms, digest=_digest(full),
        widening_digest=_digest(snapshot), widening=snapshot, **fields,
    )  # fmt: skip


def to_facade(model: ManifestModel, regions: tuple[tuple[int, int], ...] = ()) -> dict[str, Any]:
    """The facade ``Manifest`` fields of ``model`` (plus ``regions``: (start, length) pairs the debugger may read).

    The wiring builds ``facade.Manifest(**to_facade(model, regions))`` once lane G's ``regions`` field has landed.
    """
    return {
        "name": model.name,
        "title_id": model.title_id,
        "process_name": model.process8,
        "logs": model.logs,
        "saves": model.saves,
        "writable": model.writable,
        "build_id_symbol": model.build_id_symbol,
        "frame_symbol": model.frame_symbol,
        "regions": regions,
        "kill_safe": model.kill_safe,
        "transient": model.transient,
        "install_proof": model.install_proof,
        "boot_ms": model.boot_ms,
        "quiet_ms": model.quiet_ms,
        "save_size": model.save_size,
        "optional_saves": model.optional_saves,
        "backup": model.backup,
        "save_copy_kib": model.save_copy_kib,
        "probe": model.probe,
        "probe_boot": model.probe_boot,
        "repo": model.repo,
        "break_names": model.break_names,
        "kind": model.kind,
        "max_hold_ms": model.max_hold_ms,
        "net_address_file": model.net_address_file,
        "symbols": model.symbols,  # SymbolSpec: name, address, size, type (the probe and n3ds_peek read name, size, type)
    }
