"""Which switch of the unattended policy each console tool needs (UNATTENDED-PLAN revision 4, 3.4 to 3.6 and 3.8).

The keeper judges whether a console may be used at all; the server judges what may be done, because it knows the tool. The
gate asks here, only while the guard's status says ``unattended``. Nothing is sent from here: what has to be read from the
console comes through a ``read`` callable the gate hands over.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from threeds_mcp.config import ConfigError, console_state_dir, read_console_config
from threeds_mcp.server.results import Reason
from threeds_mcp.standing.log import StandingLog, make_line
from threeds_mcp.testapp import TEST_APP_NAME
from threeds_mcp.unattended.policy import REQUIRED_ROWS, Policy, PolicyError, allows, module_update_allowed

COVERED = "covered"  # reads and bookkeeping; the debugger tools are asked at gate check 7 (``debugger_own``)
PERSON = "person"


def _table(groups: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType({f"n3ds_{name}": switch for switch, names in groups.items() for name in names.split()})


# Every registered ``Kind.CONSOLE`` tool, and nothing else (tests/test_unattended_switches.py compares both ways). A tool that
# is not here is refused ``needs_human``.
TOOL_SWITCH: Mapping[str, str] = _table({
    "input": "press sequence touch swipe circle cstick home keep_awake probe_script probe_override probe_override_clear "
             "hold home_and_back explore",
    "screens": "screenshot screen stream_start wait_for wait_for_change watch template_save ir_health record emu_vs_hw "
               "errf_check",
    "sound": "audio_capture",  # ``input="room"`` needs ``room_mic`` instead
    "files_own": "exists ls get put rm mkdir rename hash find tree_put tree_get grants grant_folder grant_revoke crash_list "
                 "crash_get save_copy probe_record probe_record_get probe_ring",  # these three write and delete on the card
    "install_own": "title_install title_delete title_list manifest_accept",
    "wireless_off": "wireless_off",
    COVERED: "context preflight group together recipe_next quiet processes "
             "probe_status probe_counters probe_log probe_hush probe_frame probe_mem "
             "launch kill restart read peek wait_value wait_for_global clock_refresh hang_check catch_attach catch_end "
             "catch_log regs threads backtrace memmap var break watchpoint continue step_over_break",
    # ``app_front`` restarts the console like ``reboot``. ``reset_to`` reboots, installs, copies and deletes by calling those tools' bodies inside its own call, where no switch
    # is asked: a person, until each part passes the gate by itself.
    PERSON: "3dsx_run net_release module_update app_front reboot power_off clock_set reset_to plugin_run mod_run kit_status kit_save kit_locale",
})  # fmt: skip

# The tools that open an app or act in a named app's probe folder: it must be a manifest the policy lists. The console does not
# report its own launch setting.
APP_TOOLS = frozenset(f"n3ds_{name}" for name in (
    "launch restart home_and_back hold catch_attach audio_capture "
    "probe_status probe_counters probe_log probe_frame probe_mem probe_hush probe_override probe_override_clear probe_script "
    "probe_record probe_record_get probe_ring").split())  # fmt: skip
FIRST_SETUP_TOOLS = frozenset({"n3ds_title_install", "n3ds_title_delete"})

# The person's tools that full control answers; freeze.py still decides whether a restart may happen.
FULL_CONTROL_TOOLS = frozenset({"n3ds_app_front", "n3ds_reboot"})
# The file tools that change the card, and the arguments that name what they change.
WRITE_TOOLS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "n3ds_put": ("path",), "n3ds_mkdir": ("path",), "n3ds_tree_put": ("path",), "n3ds_rm": ("path",),
    "n3ds_rename": ("source", "target"),
})  # fmt: skip

LUMA_CONFIG = "/luma/config.ini"
CONFIG_CAP = 64 * 1024
WALK_MAX = 20000  # files of a local tree looked through for one that lands in a save folder
KEEP_S = 600.0  # a good answer of the console is used this long (monotonic clock)
_COMBO_LINE = re.compile(r"^[ \t]*rosalina_menu_combo[ \t]*=(.*)$", re.MULTILINE)
HAND_STEP = "Rosalina menu, MCP, choose what the Mac may do: files, install, delete own"

Read = Callable[[], Awaitable["str | None"]]


@dataclass(frozen=True)
class Refusal:
    reason: Reason
    text: str


def _log_of(console_id: str) -> StandingLog:
    return StandingLog(console_state_dir(console_id) / "unattended-installs.log")  # the one the installs write


def _console_combo(console_id: str) -> str:
    return read_console_config(console_id=console_id).combo


class SwitchBoard:
    """The installed policy, asked at every use, and the two things a console is asked about before it is trusted."""

    def __init__(self, load: Callable[[], Policy], title_id_of: Callable[[str], str | None], *,
                 combo: Callable[[str], str] = _console_combo,
                 log_of: Callable[[str], StandingLog] = _log_of) -> None:  # fmt: skip
        self._load = load
        self._title_id_of = title_id_of  # the title id of the accepted app file of a name; None: no such file
        self._combo = combo
        self._log_of = log_of
        self._own_until: dict[str, float] = {}  # console id -> monotonic time the delete setting "own" is believed until
        self._combo_until: dict[str, float] = {}  # the same for an equal menu combo

    def policy(self) -> Policy | None:
        """The installed rules, or None when they cannot be loaded (``check`` says why)."""
        try:
            return self._load()
        except PolicyError:
            return None

    def check(self, console_id: str, tool: str, args: Mapping[str, Any], *, asked: bool = False) -> Refusal | None:
        """Why the policy does not let ``tool`` run with these arguments, or None. Sends nothing to the console.
        ``asked``: the guard app's Ask me stands before this call, so its yes is the person a ``PERSON`` tool needs."""
        try:
            policy = self._load()
        except PolicyError as exc:
            if tool == "n3ds_module_update":
                return Refusal(Reason.MODULE_UPDATE_OFF,
                               f"the signed rules cannot be used ({exc.code}); nothing was sent")
            return _refused_policy(exc)
        switch = TOOL_SWITCH.get(tool, PERSON)
        if tool == "n3ds_module_update":  # a line of its own: full control alone does not reach it, nor does a yes
            if not module_update_allowed(policy, console_id):
                return Refusal(Reason.MODULE_UPDATE_OFF,
                               'a chat may update only when the signed rules say module_update = "auto", latch mode '
                               '"recover" and full control for this console; nothing was sent')
            return self._answered(console_id, tool, args)
        if switch == PERSON:
            if tool in FULL_CONTROL_TOOLS and allows(policy, console_id, "full_control"):
                return self._answered(console_id, tool, args)
            if not asked:
                return Refusal(Reason.NEEDS_HUMAN, f"{tool} needs a person")
            switch = COVERED
        if tool == "n3ds_audio_capture" and args.get("input") == "room":
            switch = "room_mic"
        if switch != COVERED and (refusal := _switch(policy, console_id, switch)) is not None:
            return refusal
        if allows(policy, console_id, "full_control") and (refusal := _check_save_write(policy, tool, args)) is not None:
            return refusal
        return self._check_app(policy, tool, args)

    def _answered(self, console_id: str, tool: str, args: Mapping[str, Any]) -> Refusal | None:
        """Write the line of an answer given without the owner; a line that cannot be written refuses the call."""
        digest = hashlib.sha256(json.dumps([tool, dict(args)], sort_keys=True, default=str).encode()).hexdigest()
        try:
            self._log_of(console_id).append(make_line(time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), grant="full_control",
                                                      klass=tool.removeprefix("n3ds_"), digest=digest, tool=tool, slot=console_id))
        except (OSError, ValueError):
            return Refusal(Reason.NEEDS_HUMAN, "the log of answers could not be written; nothing was sent")
        return None

    def check_switch(self, console_id: str, switch: str) -> Refusal | None:
        """The same for one switch: ``input`` before a play, ``debugger_own`` before the debugger."""
        try:
            policy = self._load()
        except PolicyError as exc:
            return _refused_policy(exc)
        return _switch(policy, console_id, switch)

    def check_save_write(self, console_id: str, tool: str, args: Mapping[str, Any]) -> Refusal | None:
        """``check``'s save folder rule on its own, for a part of a tool that is run inside another call."""
        policy = self.policy()
        if policy is None or not allows(policy, console_id, "full_control"):
            return None
        return _check_save_write(policy, tool, args)

    def full_control_open(self, console_id: str, app: str, title_id: str) -> bool:
        """True when full control counts for this console and the policy lists ``app`` as ``title_id``. Unreadable: False."""
        try:
            policy = self._load()
        except PolicyError:
            return False
        title = policy.titles.get(app)
        return title is not None and title_id.upper() in title.title_ids and allows(policy, console_id, "full_control")

    def _check_app(self, policy: Policy, tool: str, args: Mapping[str, Any]) -> Refusal | None:
        if tool not in APP_TOOLS:
            return None
        app = args.get("app") or (TEST_APP_NAME if tool == "n3ds_launch" else "")
        if tool == "n3ds_audio_capture" and not app and args.get("input") != "link":
            return None  # a capture through the Mac's own input opens nothing
        title = policy.titles.get(app)
        if title is None:
            return Refusal(Reason.NEEDS_HUMAN, "this app is not in the policy")
        title_id = self._title_id_of(app)
        if title_id is None:  # app files are accepted per console
            return Refusal(Reason.NEEDS_HUMAN, "there is no accepted app file of this name on this console")
        if title_id.upper() not in title.title_ids:  # a name alone would open whatever app an app file of that name holds
            return Refusal(Reason.NEEDS_HUMAN, "the accepted app file of this name is not the title the policy lists")
        return None

    async def first_setup(self, console_id: str, tool: str, read: Read, now: float) -> Refusal | None:
        """An install or a title delete needs the console's delete setting to be ``own``; ``read`` gives the setting."""
        if tool not in FIRST_SETUP_TOOLS or now < self._own_until.get(console_id, 0.0):
            return None
        setting = await read()
        if setting == "own":
            self._own_until[console_id] = now + KEEP_S
            return None
        found = "cannot be read" if setting is None else f"is {setting}"
        return Refusal(Reason.FIRST_SETUP_MISSING, f"the console's delete setting {found}: {HAND_STEP}")

    async def check_combo(self, console_id: str, read: Read, now: float) -> Refusal | None:
        """Input needs the console's own menu combo to be the one in ``console.toml``, or the combo wall guards the wrong
        keys; ``read`` gives the text of Luma's settings file. A combo changed in the menu and not saved is not seen."""
        if now < self._combo_until.get(console_id, 0.0):
            return None
        from threeds_mcp.input._rules import parse_combo, to_dpad  # noqa: PLC0415 - deferred: input imports the gate

        try:
            wanted = to_dpad(parse_combo(self._combo(console_id)))
        except (ConfigError, ValueError):
            return Refusal(Reason.FIRST_SETUP_MISSING, "the menu combo in console.toml cannot be read")
        text = await read()
        found = [] if text is None else [value.strip() for value in _COMBO_LINE.findall(text)]
        if not found:
            why = f"{LUMA_CONFIG} could not be read" if text is None else f"{LUMA_CONFIG} names none"
            return _wrong_combo(f"not known ({why})")
        for value in found:
            try:
                same = to_dpad(parse_combo(value)) == wanted
            except ValueError:
                return _wrong_combo(f"not known ({LUMA_CONFIG} holds one that cannot be read)")
            if not same:
                return _wrong_combo(value)
        self._combo_until[console_id] = now + KEEP_S
        return None


def _check_save_write(policy: Policy, tool: str, args: Mapping[str, Any]) -> Refusal | None:
    """Refuse a file tool that would change the save folder of an app without ``chats_may_save``. It sees the file tools
    only: a Save pressed inside the game is not a file tool."""
    from threeds_mcp.files import paths  # noqa: PLC0415 - deferred: the files package imports the gate, which imports this
    targets = []
    closed = [t.save_folder for t in policy.titles.values() if t.save_folder and not t.chats_may_save]
    if tool == "n3ds_tree_put" and (inside := landing_path(args, closed)) is not None:
        args = {**args, "path": inside}
    for name in WRITE_TOOLS.get(tool, ()):
        try:
            targets.append(paths.key(paths.canonical(str(args.get(name, "")), allow_trailing_slash=True)))
        except paths.PathError:
            continue  # the tool itself refuses a path of this form
    for title in policy.titles.values():
        if title.chats_may_save or not title.save_folder:
            continue
        folder = paths.key(title.save_folder.rstrip("/"))
        # a delete or a rename of a folder above takes the save folder with it
        moves = tool in ("n3ds_rm", "n3ds_rename")
        if any(paths.is_under(target, folder) or (moves and paths.is_under(folder, target)) for target in targets):
            return Refusal(Reason.NEEDS_HUMAN, "this is an app's save folder and the policy does not let a chat write there")
    return None


def landing_path(args: Mapping[str, Any], save_folders: Collection[str]) -> str | None:
    """For a folder copy to a folder ABOVE a save folder: the console path of a file of the local tree that would land
    inside that save folder, or None. A tree too large to walk counts as landing there. Blocking."""
    target = str(args.get("path") or "").rstrip("/")
    below = [folder.rstrip("/") for folder in save_folders if folder.casefold().startswith(target.casefold() + "/")]
    local = args.get("local")
    if not target or not below or not isinstance(local, str) or not local:
        return None
    local = os.path.expanduser(local)  # as the tool itself reads it
    if os.path.isfile(local):  # one file goes into the folder under its own name
        landing = f"{target}/{os.path.basename(local)}"
        folded = landing.casefold()
        return landing if any(folded == s.casefold() or folded.startswith(s.casefold() + "/") for s in below) else None
    seen = 0
    for folder, _, files in os.walk(local):
        for name in files:
            relative = os.path.relpath(os.path.join(folder, name), local).replace(os.sep, "/")
            landing = f"{target}/{relative}"
            for save in below:
                if landing.casefold() == save.casefold() or landing.casefold().startswith(save.casefold() + "/"):
                    return landing
            seen += 1
            if seen > WALK_MAX:
                return below[0]
    return None


def _wrong_combo(combo: str) -> Refusal:
    return Refusal(Reason.FIRST_SETUP_MISSING, f"this console's menu combo is {combo}: put it in console.toml")


def _refused_policy(exc: PolicyError) -> Refusal:
    return Refusal(Reason.POLICY_REFUSED, f"{exc.code}: {exc}")


def _switch(policy: Policy, console_id: str, switch: str) -> Refusal | None:
    if not policy.tools[switch]:
        return Refusal(Reason.SWITCHED_OFF, f"the policy switches {switch} off")
    if not allows(policy, console_id, switch):
        rows = ", ".join(REQUIRED_ROWS[switch])
        return Refusal(Reason.NOT_PROVEN_YET, f"{switch} has no proof for this console; rows {rows}")
    return None


__all__ = ["CONFIG_CAP", "LUMA_CONFIG", "TOOL_SWITCH", "Refusal", "SwitchBoard"]
