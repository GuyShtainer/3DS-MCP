"""Tool groups (Phase 2 Amendment 1, I1): ``core`` < ``default`` < ``all``, chosen once at server start.

``TOOL_GROUP`` holds, for every tool, the smallest group that shows it. The choice is ``THREEDS_MCP_TOOLS`` (when
set and not empty), else ``console.toml``'s ``tools`` key, else ``all``. A value that is not one of the three does
not stop the server and never widens it: the server starts NARROW (``NARROW_TOOLS`` only) and ``n3ds_status`` names
the key, the value, where it came from and the three values.

This module only decides what is *shown*. A hidden tool is not registered with the SDK, so a forced call gets the
SDK's unknown-tool error before the gate; nothing here touches the gate, the result kinds or the latch.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

from threeds_mcp.config import ENV_TOOLS, ToolsKeyUnreadable, env_tools, read_tools_key


class Group(str, Enum):
    """A tool group; each includes the ones before it."""

    CORE = "core"
    DEFAULT = "default"
    ALL = "all"

    @property
    def rank(self) -> int:
        """0 for core, 1 for default, 2 for all."""
        return _RANK[self]


_RANK = {Group.CORE: 0, Group.DEFAULT: 1, Group.ALL: 2}
GROUP_NAMES: tuple[str, ...] = tuple(group.value for group in Group)
DEFAULT_GROUP = Group.ALL  # Guy's answer to Q1: when nothing is set, every tool, as before

NARROW_TOOLS: frozenset[str] = frozenset({"n3ds_status", "n3ds_stop", "n3ds_neutral", "n3ds_release"})
"""What a server with a bad ``tools`` value registers (all four are in ``core``)."""

# Pinned by tests/test_tool_groups.py: the tools that must stay reachable in every group (a SAFETY tool that sends to the
# console, the run bracket, the lock release and the NSA latch exit). ``n3ds_camera_frame`` is SAFETY but never touches the
# console, so it stays in ``all``.
CORE_PINNED: frozenset[str] = frozenset({
    "n3ds_stop", "n3ds_neutral", "n3ds_run_start", "n3ds_run_end", "n3ds_status", "n3ds_release", "n3ds_nsa_cleanup",
})  # fmt: skip


def _table(core: Iterable[str], default: Iterable[str], everything: Iterable[str]) -> Mapping[str, Group]:
    table: dict[str, Group] = {}
    for group, names in ((Group.CORE, core), (Group.DEFAULT, default), (Group.ALL, everything)):
        for name in names:
            if name in table:
                raise ValueError(f"tool n3ds_{name} is listed in two groups")
            table[f"n3ds_{name}"] = group
    return MappingProxyType(table)


# Names without the ``n3ds_`` prefix. Includes the tools Phase 2 adds (install_cia, close, return_to, nsa_cleanup): an
# entry for a tool that is not built yet is harmless, and a built tool without one stops the start (``check_complete``).
TOOL_GROUP: Mapping[str, Group] = _table(
    core=("status", "stop", "neutral", "release", "now", "run_start", "run_end", "context", "screenshot",
          "wait_for_change", "press", "sequence", "touch", "home", "get", "exists", "nsa_cleanup",
          "recipe_check", "recipe_start", "recipe_next", "recipe_end"),  # K7-3
    default=("unattended_switch", "stopwatch", "swipe", "circle", "cstick", "template_save", "wait_for", "ir_health", "clock_refresh",
             "processes", "launch", "kill", "read", "put", "rm", "ls", "cia_inspect", "save_copy", "manifest_accept",
             "install_cia", "close", "return_to", "screen", "stream_start", "stream_stop", "watch", "mkdir", "rename", "hash",
             "crash_list", "crash_get", "tree_put", "tree_get", "job_status", "job_cancel", "title_list", "title_install", "title_delete",
             "3dsx_run", "run_diff",
             "sheet",  # AT6
             "find",  # HF-L2
             "home_and_back", "restart",  # AT4
             "catch_log", "catch_end",  # K1
             "hang_check",  # K3
             "peek", "wait_value",  # AT3: peek moved up from all
             "hold",  # AT1b
             "net_fixture"),  # B5 N3b1
    everything=("camera_frame", "probe_status", "probe_counters", "probe_log", "probe_hush", "probe_frame",
                "probe_mem", "probe_override", "probe_override_clear", "probe_script", "probe_record", "probe_record_get", "probe_ring", "reboot", "power_off", "clock_set", "app_front", "module_update", "soak_summary", "preflight", "keep_awake", "quiet", "net_release", "wireless_off", "record", "grant_folder", "grant_revoke",
                "grants",
                "errf_check",  # K2
                "catch_attach",  # K1
                "audio_capture",  # K14
                "sitting_consent",  # K15
                "show_picture", "play_sound",  # K15
                "regs", "threads", "backtrace", "memmap", "var",  # K6-1
                "break", "watchpoint", "continue", "step_over_break",  # K6-2
                "wait_for_global",  # K22
                "reset_to",  # K12
                "kit_status", "kit_save", "kit_locale",  # K10-3a
                "plugin_run", "mod_run",  # K11
                "stereo_depth",  # K21
                "record_video",  # K24
                "emu_vs_hw",  # K13
                "explore", "explore_emu",  # B2
                "group",  # MC-3: n3ds_group
                "together"),  # mc-together
)  # fmt: skip

SOURCES = ("env", "console.toml", "default", "error")


class GroupTableError(RuntimeError):
    """A built tool has no entry in ``TOOL_GROUP`` (a build error, not a user typo)."""


@dataclass(frozen=True)
class ToolSelection:
    """Which tools the server shows. ``group`` is None for the narrow start after a bad value (``error`` says why,
    ``fix`` is the one-line remedy). ``shadowed_error`` is set when a good environment value hides a bad ``console.toml``
    key: nothing is wrong yet, but the typo would start the server narrow once the variable is removed."""

    group: Group | None
    source: str
    error: str | None = None
    fix: str | None = None
    shadowed_error: str | None = None

    @property
    def narrow(self) -> bool:
        """True when the value was bad and only ``NARROW_TOOLS`` are shown."""
        return self.group is None

    @property
    def label(self) -> str:
        """The group name, or ``narrow`` for the bad-value start."""
        return "narrow" if self.group is None else self.group.value

    def shows(self, name: str, table: Mapping[str, Group] = TOOL_GROUP) -> bool:
        """True when the group shows tool ``name``. A tool with no table entry is shown only under ``all``
        (``check_complete`` stops a real server start before that matters)."""
        if self.group is None:
            return name in NARROW_TOOLS
        entry = table.get(name, Group.ALL)
        return entry.rank <= self.group.rank


def parse_group(value: str) -> Group | None:
    """The group named exactly ``value`` (lower case, no padding), or None."""
    for group in Group:
        if value == group.value:
            return group
    return None


def _bad_value(value: str, origin: str) -> ToolSelection:
    names = ", ".join(GROUP_NAMES)
    narrow = ", ".join(sorted(NARROW_TOOLS))
    error = (f"tools = {value!r} (from {origin}) is not one of {names}; the server started with only {narrow}. "
             f"Fix it and restart.")  # fmt: skip
    fix = f"tools = {value!r} (from {origin}) is not valid; set it to {_names_or()} there and restart"
    return ToolSelection(None, "error", error, fix)


def _unreadable(reason: str) -> ToolSelection:
    narrow = ", ".join(sorted(NARROW_TOOLS))
    error = (f"console.toml: {reason}, so its tool group is unknown; the server started with only {narrow}. "
             f"Fix the file (or set {ENV_TOOLS}) and restart.")  # fmt: skip
    fix = f"console.toml: {reason}; fix it, or set {ENV_TOOLS} to {_names_or()}, and restart"
    return ToolSelection(None, "error", error, fix)


def _names_or() -> str:
    return ", ".join(GROUP_NAMES[:-1]) + " or " + GROUP_NAMES[-1]


def _shadowed(toml_value: str | None, toml_error: str | None) -> str | None:
    """What is wrong with the ``console.toml`` key that a good environment value hides, or None."""
    if toml_error is not None:
        return f"console.toml: {toml_error}; the {ENV_TOOLS} value hides it, but removing the variable starts the server narrow"
    if toml_value is not None and parse_group(toml_value) is None:
        return (f"console.toml: tools = {toml_value!r} is not one of {', '.join(GROUP_NAMES)}; the {ENV_TOOLS} value hides it, "
                f"but removing the variable starts the server narrow")  # fmt: skip
    return None


def select_tools(env_value: str | None, toml_value: str | None, toml_error: str | None = None) -> ToolSelection:
    """Apply the precedence: ``env_value`` (None or empty = unset), then ``toml_value`` (None = key absent), then ``all``.
    ``toml_error`` says ``console.toml`` could not be read at all (``ToolsKeyUnreadable``): that is a bad source, not an
    absent key. Only the winning source decides the group; a bad key in the losing one is reported as ``shadowed_error``."""
    if env_value:
        group = parse_group(env_value)
        if group is None:
            return _bad_value(env_value, f"the environment variable {ENV_TOOLS}")
        return ToolSelection(group, "env", shadowed_error=_shadowed(toml_value, toml_error))
    if toml_error is not None:
        return _unreadable(toml_error)
    if toml_value is not None:
        group = parse_group(toml_value)
        return ToolSelection(group, "console.toml") if group is not None else _bad_value(toml_value, "console.toml")
    return ToolSelection(DEFAULT_GROUP, "default")


def resolve_tools() -> ToolSelection:
    """Read ``THREEDS_MCP_TOOLS`` and ``console.toml`` now. Called once, when the registry is built."""
    try:
        return select_tools(env_tools(), read_tools_key())
    except ToolsKeyUnreadable as exc:
        return select_tools(env_tools(), None, str(exc))


def check_complete(names: Collection[str], table: Mapping[str, Group] = TOOL_GROUP) -> None:
    """Raise ``GroupTableError`` naming every tool in ``names`` that has no group, so a new tool cannot slip in unseen."""
    missing = sorted(name for name in names if name not in table)
    if missing:
        raise GroupTableError("; ".join(f"tool {name} has no group" for name in missing))


def hint(selection: ToolSelection) -> str:
    """The one line that tells the operator how to see the hidden tools. On the narrow start it names the bad value
    (``narrow`` is not a value anyone can set)."""
    if selection.fix is not None:
        return selection.fix
    return (f"hidden by tools = {selection.label}; set `tools` in console.toml (or {ENV_TOOLS}) and restart")
