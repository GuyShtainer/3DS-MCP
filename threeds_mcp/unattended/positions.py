"""The guard app's switches: which tool needs which, where each one stands, and the questions that wait for Guy
(docs/rosalina-mcp/TOGGLES-PLAN.md, sections 1 to 4).

All files are in ``config.state_dir()``, 0600. ``positions.json`` is written only by the app's host; a server writes
``asks/<nonce>.json``; the host touches ``asks/seen``. Only the standard library, ``config`` and ``policy`` are imported
(no ``mcp``): the keeper, the host and the server all read this.

Times are seconds since the epoch; hours of the day (``daily``) are local time.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import stat
import tempfile
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

from threeds_mcp.config import state_dir
from threeds_mcp.unattended.policy import Policy, allows, clock_behind, module_update_allowed

POSITIONS_FILE = "positions.json"
SAID_FILE = "said.json"  # End and No while positions.json is damaged or not there: they must not write it
ASKS_DIR = "asks"
SEEN_FILE = "seen"  # in ASKS_DIR; the host touches it when Guy opened or clicked the app
MAX_BYTES = 64 * 1024
MAX_TEXT = 2000  # characters of a question's text that are kept
GRACE_S = 600  # a call that began in time may run this long past the end
YES_S = 3600  # how long a yes waits for its call
NO_S = 600  # how long a no answers the same call
MAX_ASKS_CHAT = 5
MAX_ASKS = 20
ASK_LIFE_S = 24 * 3600

OFF, ASK, ON = "off", "ask", "on"
_ORDER = {OFF: 0, ASK: 1, ON: 2}
FREE = "free"
SET, MISSING, BROKEN = "set", "missing", "broken"
CLOCK_BEHIND = ("The Mac's clock is more than 10 minutes behind the last write of the switches file. "
                "Set the clock right.")


@dataclass(frozen=True)
class Switch:
    """One switch: Guy's words, its group on the page, its start level, and whether "Yes for 1 hour" is offered."""

    label: str
    group: str
    start: str
    hour: bool


# In the order of the page.
SWITCHES: Mapping[str, Switch] = MappingProxyType({
    "press": Switch("Press buttons and touch", "Play", ON, True),
    "look": Switch("See the screens and hear the sound", "Play", ON, True),
    "room": Switch("Use the Mac's microphone, camera, screen and speaker", "Play", ASK, True),
    "open": Switch("Open and close apps", "Apps", ON, True),
    "install": Switch("Install and delete our own apps", "Apps", ON, False),
    "uncommitted": Switch("Install test builds that are not saved in git yet", "Apps", ASK, False),
    "saves": Switch("Change a game's save files, or delete a game that has saves", "Apps", ASK, False),
    "read": Switch("Read files and app reports", "Files", ON, True),
    "change": Switch("Change files on the SD card", "Files", ON, True),
    "restart": Switch("Restart a console", "Console", ON, True),
    "restart_open": Switch("Restart it while a game is open (unsaved play is lost)", "Console", ASK, False),
    "power_off": Switch("Switch a console fully off", "Console", ASK, False),  # never above Ask me
    "clock": Switch("Set a console's date and time", "Console", ASK, False),  # its own: a restart's yes never sets it
    "wifi": Switch("Switch the console's Wi-Fi off for a while", "Console", ASK, True),
    "debugger": Switch("Look inside a running app (memory)", "Expert", ASK, True),
    "kit": Switch("Test helpers and mods", "Expert", ASK, True),
    "update": Switch("Update Rosalina-MCP", "Expert", OFF, False),
})


def _tools(groups: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType({f"n3ds_{name}": key for key, names in groups.items() for name in names.split()})


# Every registered tool and nothing else (tests/test_positions.py compares both ways): its main switch, or "free".
# ``keys_of`` adds the further switches a call needs.
TOOL_KEY: Mapping[str, str] = _tools({
    "press": "press sequence touch swipe circle cstick hold home home_and_back keep_awake explore probe_script "
             "probe_override",
    "look": "screenshot screen stream_start watch wait_for wait_for_change record emu_vs_hw template_save ir_health "
            "errf_check audio_capture",
    "room": "camera_frame show_picture play_sound",
    "open": "launch kill restart",
    "install": "title_install title_delete manifest_accept",
    "read": "exists ls get hash find tree_get save_copy crash_list crash_get grants title_list processes clock_refresh "
            "probe_status probe_counters probe_log probe_frame probe_hush",
    "change": "put mkdir rm rename tree_put grant_folder grant_revoke probe_record probe_record_get probe_ring",
    "restart": "reboot app_front",
    "power_off": "power_off",
    "clock": "clock_set",
    "wifi": "wireless_off net_release",
    "debugger": "read peek var regs threads backtrace memmap break watchpoint continue step_over_break wait_value "
                "wait_for_global catch_attach catch_log hang_check probe_mem",
    "kit": "kit_status kit_save kit_locale plugin_run mod_run 3dsx_run reset_to net_fixture",
    "update": "module_update",
    FREE: "status now stopwatch release run_diff soak_summary job_status job_cancel cia_inspect stereo_depth "
          "sitting_consent record_video recipe_check sheet explore_emu "
          "neutral stop unattended_switch run_start run_end stream_stop recipe_start recipe_end "
          "context preflight quiet group together recipe_next catch_end probe_override_clear",
})

# The file tools that can change a save, and the arguments that name what they change.
_WRITE_ARGS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "n3ds_put": ("path",), "n3ds_mkdir": ("path",), "n3ds_tree_put": ("path",), "n3ds_rm": ("path",),
    "n3ds_rename": ("source", "target"),
})
_MOVES = frozenset({"n3ds_rm", "n3ds_rename"})  # these take a save folder with a folder above it


def _path_key(path: str) -> str:
    """``files.paths.key`` of a path the tool will accept; importing that package here would import ``mcp``."""
    return path.casefold().rstrip("/")


def _is_under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def _touches_save(tool: str, args: Mapping[str, Any], save_folders: Collection[str]) -> bool:
    targets = [_path_key(value) for name in _WRITE_ARGS.get(tool, ()) if isinstance(value := args.get(name), str)]
    folders = [_path_key(folder) for folder in save_folders if folder]
    return any(_is_under(target, folder) or (tool in _MOVES and _is_under(folder, target))
               for target in targets for folder in folders)


_KIT_COPIES = ("out", "ext_out")  # the n3ds_kit_save ops that only read


def keys_of(tool: str, args: Mapping[str, Any], save_folders: Collection[str], unattended: bool) -> tuple[str, ...]:
    """The switches one call of ``tool`` needs, the main one first; () for a free tool. A tool name not in ``TOOL_KEY``
    is a ``KeyError``.

    ``save_folders`` are the ``sdmc:/`` save folders (or files) that count: the rules' under the keeper; in app mode
    ``saves`` and ``optional_saves`` of the accepted manifests plus ``Positions.saves``. ``unattended`` is True under the
    keeper. A title id says nothing about saves here, so for ``n3ds_title_delete`` the caller adds
    ``args["app_has_saves"] = True`` when the app it deletes has a save folder. ``uncommitted`` is never returned: only
    the scan of an install finds it.
    """
    main = TOOL_KEY[tool]
    if main == FREE:
        return ()
    keys = [main]
    if tool == "n3ds_audio_capture" and args.get("input") == "room":
        keys.append("room")
    elif tool == "n3ds_kill":
        keys.append("press")  # it can press HOME
    elif tool == "n3ds_reset_to":
        keys += ["restart", "open", "change", "install"]
    elif tool == "n3ds_errf_check" and not unattended:
        keys.append("restart")
    elif tool == "n3ds_reboot" and args.get("force"):
        keys.append("restart_open")
    elif tool == "n3ds_title_delete" and args.get("app_has_saves"):
        keys.append("saves")
    elif tool == "n3ds_kit_save" and args.get("op") not in _KIT_COPIES:
        keys.append("saves")  # in, wipe and ext_in change a save
    elif tool == "n3ds_kit_status" and args.get("undo_all"):
        keys += ["open", "press"]  # it closes running apps first, as n3ds_kill does
    if _touches_save(tool, args, save_folders):
        keys.append("saves")
    return tuple(keys)


# ------------------------------------------------------------------------------------------------ the small files
def read_object(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path``; None when there is no file. Raises ``OSError`` or ``ValueError`` for a link, another
    owner, more than ``MAX_BYTES`` or anything that is not an object."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("it is not a plain file")
        if info.st_uid != os.getuid():
            raise ValueError("it belongs to another user")
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("it is too large")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("it does not hold an object")
    return value


def replace_file(path: Path, value: Mapping[str, Any]) -> None:
    """Put ``value`` in ``path``: written to a temporary file (0600), then renamed over whatever is there. Raises
    ``ValueError`` when it would be too large to read back, ``OSError`` when it cannot be written."""
    data = json.dumps(value).encode()
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path.name} would be too large")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)  # left only when something above failed


def pid_alive(pid: int) -> bool:
    """True when a process ``pid`` exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # EPERM: it exists
        return True
    return True


# ------------------------------------------------------------------------------------------------ positions.json
def _start_levels() -> dict[str, str]:
    return {key: switch.start for key, switch in SWITCHES.items()}


@dataclass(frozen=True)
class Positions:
    """``positions.json``. The defaults are the start values; ``state`` says how it was read and is not written.

    ``until``: end time, None = the end of the rules. ``daily``: ``("08:00", "23:00")``, None = all day; may cross
    midnight; equal ends = all day. ``chats``: 0 = no limit. ``ended``: chats Guy ended. ``saves``: the rules' save
    folders, copied at each On. ``yes``: ask nonce -> time the yes ends. ``no``: call id -> time the no was said.
    ``grants``: ``{"chat", "key", "console", "until"}``. ``written``: when the file was last written (not held in it).
    """

    levels: Mapping[str, str] = field(default_factory=_start_levels)
    until: float | None = None
    daily: tuple[str, str] | None = None
    chats: int = 0
    ended: tuple[str, ...] = ()
    saves: tuple[str, ...] = ()
    yes: Mapping[str, float] = field(default_factory=dict)
    no: Mapping[str, float] = field(default_factory=dict)
    grants: tuple[Mapping[str, Any], ...] = ()
    state: str = SET
    written: float | None = field(default=None, compare=False)


_HOUR = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _need(ok: bool) -> None:
    if not ok:
        raise ValueError(f"{POSITIONS_FILE} holds a value that is not understood")


def _texts(value: object) -> tuple[str, ...]:
    _need(isinstance(value, list) and all(isinstance(item, str) for item in value))
    return tuple(value)


def _times(value: object) -> dict[str, float]:
    _need(isinstance(value, dict) and all(_number(item) for item in value.values()))
    return dict(value)


def _parse(data: Mapping[str, Any]) -> Positions:
    _need(data.get("v") == 1)
    _need({"levels", "until", "daily", "chats", "ended", "saves", "yes", "no", "grants"} <= set(data))
    levels, until, daily, chats, grants = (data[k] for k in ("levels", "until", "daily", "chats", "grants"))
    _need(isinstance(levels, dict) and all(isinstance(v, str) and v in _ORDER for v in levels.values()))
    _need(until is None or _number(until))
    _need(daily is None or (isinstance(daily, list) and len(daily) == 2
                            and all(isinstance(h, str) and _HOUR.fullmatch(h) for h in daily)))
    _need(type(chats) is int and chats >= 0)
    _need(isinstance(grants, list) and all(
        isinstance(g, dict) and all(isinstance(g.get(k), str) for k in ("chat", "key", "console")) and _number(g.get("until"))
        for g in grants))
    return Positions(
        levels={key: value for key, value in levels.items() if key in SWITCHES},
        until=until, daily=None if daily is None else (daily[0], daily[1]), chats=chats,
        ended=_texts(data["ended"]), saves=_texts(data["saves"]), yes=_times(data["yes"]), no=_times(data["no"]),
        grants=tuple(dict(g) for g in grants))


def load() -> Positions:
    """With what ``said.json`` adds (a damaged one is a damaged switches file). ``positions.json``. Never raises: ``state`` is ``set``, ``missing`` (the start values) or ``broken`` (a link, another
    owner, too large or not understood; the other fields are the start values and a caller refuses)."""
    found = _load_positions()
    try:
        ended, no = _said()
    except (OSError, ValueError, RecursionError):
        return Positions(state=BROKEN)
    if not ended and not no:
        return found
    return replace(found, ended=(*found.ended, *(c for c in ended if c not in found.ended)), no={**found.no, **no})


def _said() -> tuple[tuple[str, ...], dict[str, float]]:
    data = read_object(state_dir() / SAID_FILE)
    if data is None:
        return (), {}
    return _texts(data.get("ended")), _times(data.get("no"))


def say(ended: Sequence[str], no: Mapping[str, float]) -> None:
    """Keep ``ended`` and ``no`` beside a positions file that is not to be written (the app's host only). Raises ``OSError``
    or ``ValueError``."""
    try:
        old_ended, old_no = _said()
    except (OSError, ValueError, RecursionError):
        old_ended, old_no = (), {}
    replace_file(state_dir() / SAID_FILE, {"ended": list(dict.fromkeys((*old_ended, *ended))), "no": {**old_no, **no}})


def _load_positions() -> Positions:
    try:
        path = state_dir() / POSITIONS_FILE
        data = read_object(path)
        return Positions(state=MISSING) if data is None else replace(_parse(data), written=os.lstat(path).st_mtime)
    except (OSError, ValueError, RecursionError):
        return Positions(state=BROKEN)


def save(positions: Positions) -> None:
    """Replace ``positions.json`` (the app's host only). Raises ``OSError`` or ``ValueError``."""
    replace_file(state_dir() / POSITIONS_FILE, {
        "v": 1, "levels": dict(positions.levels), "until": positions.until,
        "daily": None if positions.daily is None else list(positions.daily), "chats": positions.chats,
        "ended": list(positions.ended), "saves": list(positions.saves), "yes": dict(positions.yes),
        "no": dict(positions.no), "grants": [dict(g) for g in positions.grants]})
    (state_dir() / SAID_FILE).unlink(missing_ok=True)  # the caller built ``positions`` from ``load``, which holds it


# ------------------------------------------------------------------------------------------------ ceiling and level
# The rules' tool switch behind each switch whose "no" means Off.
_RULE_TOOL = MappingProxyType({"press": "input", "look": "screens", "room": "room_mic", "install": "install_own",
                               "read": "files_own", "change": "files_own", "restart": "full_control",
                               "clock": "full_control"})
# A switch that stays at Ask me until the rules have it with its proof rows.
_PROVEN = MappingProxyType({"restart_open": "reboot_open_app", "wifi": "wireless_off", "debugger": "debugger_own"})
_NOT_BY_RULES = "the signed rules do not allow it"
_NOT_FOR_UPDATE = 'the signed rules need module_update = "auto", latch mode "recover" and full control for this console'


def ceiling(policy: Policy | None, console: str, key: str, unattended: bool) -> tuple[str, str]:
    """``(level, why)``: the highest level ``key`` can have on ``console``, and a few words when that is not On ("" else).

    App mode (``unattended`` False): On for all but ``update``; ``policy`` is not looked at. Keeper: what ``policy``
    allows; None is Off. An unknown ``key`` is a ``KeyError``.
    """
    SWITCHES[key]  # noqa: B018 - an unknown key fails here
    if key == "update" and not unattended:
        return OFF, "a chat can update only under full control"
    if key == "update" and policy is not None:
        return (ON, "") if module_update_allowed(policy, console) else (OFF, _NOT_FOR_UPDATE)
    if key == "power_off":  # POWER-OFF-PLAN 7: only a person switches it on again, so it never goes above Ask me
        if unattended and policy is None:
            return OFF, "the signed rules are not loaded"
        return ASK, "each use needs your yes"
    if not unattended:
        return ON, ""
    if policy is None:
        return OFF, "the signed rules are not loaded"
    if key == "open":
        return ON, ""
    if key == "kit":
        return ASK, "each use needs your yes"
    if key in _PROVEN:
        return (ON, "") if allows(policy, console, _PROVEN[key]) else (ASK, "its test has not passed yet")
    if key == "uncommitted":
        allowed = any(title.install_uncommitted for title in policy.titles.values())
    elif key == "saves":
        allowed = any(title.chats_may_save for title in policy.titles.values())
    else:
        allowed = allows(policy, console, _RULE_TOOL[key])
    return (ON, "") if allowed else (OFF, _NOT_BY_RULES)


def level(positions: Positions, policy: Policy | None, console: str, key: str, unattended: bool) -> str:
    """``off``, ``ask`` or ``on``: the lower of ``ceiling`` and Guy's click. A key missing in the file counts as at most Ask
    me; a broken file is Off. In app mode ``debugger`` on Ask me is On: Guy's minutes are the yes. With the clock set back nothing
    is On."""
    top = ceiling(policy, console, key, unattended)[0]
    if positions.state == BROKEN:
        return OFF
    click = positions.levels.get(key)
    if click is None:
        click = min(SWITCHES[key].start, ASK, key=_ORDER.__getitem__)
    lower = min(top, click, key=_ORDER.__getitem__)
    if clock_behind(positions.written, time.time()):
        return min(lower, ASK, key=_ORDER.__getitem__)
    return ON if key == "debugger" and not unattended and lower == ASK else lower


# ------------------------------------------------------------------------------------------------ time
def _minute(hour: str) -> int:
    return int(hour[:2]) * 60 + int(hour[3:])


def _window(daily: tuple[str, str] | None) -> tuple[int, int] | None:
    """The daily hours as minutes of the day; None when the whole day is open."""
    if daily is None or daily[0] == daily[1]:
        return None
    return _minute(daily[0]), _minute(daily[1])


def time_says(positions: Positions, now: float, budget_s: float) -> str:
    """"" when a call starting at ``now`` that may take ``budget_s`` seconds is in time, else the sentence that refuses
    it: the clock is behind the file's last write, the end has passed, the daily hours are closed, or its deadline lies
    more than ``GRACE_S`` after the end.

    Neither the mode nor ``state`` is looked at: app mode has no time. A keeper that wants "over by more than GRACE_S"
    refuses only when this refuses both ``now`` and ``now - GRACE_S`` with a budget of 0.
    """
    if clock_behind(positions.written, now):
        return CLOCK_BEHIND
    moment = datetime.fromtimestamp(now)
    until = positions.until
    if until is not None and now >= until:
        return f"The time ended at {datetime.fromtimestamp(until):%H:%M}."
    ends = [] if until is None else [until]
    window = _window(positions.daily)
    if window is not None:
        start, end = window
        minute = moment.hour * 60 + moment.minute
        if not (start <= minute < end if start < end else minute >= start or minute < end):
            return f"Closed until {positions.daily[0]}."
        closing = moment.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
        if closing <= moment:
            closing += timedelta(days=1)
        ends.append(closing.timestamp())
    if ends and now + budget_s > min(ends) + GRACE_S:
        return (f"This can take {math.ceil(budget_s / 60)} minutes and the time ends at "
                f"{datetime.fromtimestamp(min(ends)):%H:%M}.")
    return ""


# ------------------------------------------------------------------------------------------------ asks
def call_id(chat: str, console: str, tool: str, args: Mapping[str, Any], files: object = None) -> str:
    """The name of "the same call": 16 hex digits over chat, console, tool and arguments. ``files`` is what a sent file adds:
    its SHA-256 (title_install, put, 3dsx_run) or each name, size and time (tree_put)."""
    parts: list[object] = [chat, console, tool, dict(args)]
    if files is not None:
        parts.append(files)
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def granted(positions: Positions, chat: str, key: str, console: str, now: float) -> bool:
    """True when a "Yes for 1 hour" of this chat, switch and console still runs and the switch offers one. None runs while
    the clock is set back."""
    return SWITCHES[key].hour and not clock_behind(positions.written, now) and any(
        g["chat"] == chat and g["key"] == key and g["console"] == console and now < g["until"] for g in positions.grants)


def _asks_dir() -> Path:
    return state_dir() / ASKS_DIR


def _ask_files(suffix: str = ".json") -> list[tuple[Path, dict[str, Any]]]:
    """The readable ask files ending in ``suffix``, oldest first."""
    found = []
    for path in _asks_dir().glob(f"*{suffix}"):
        try:
            data = read_object(path)
        except (OSError, ValueError, RecursionError):
            continue
        if data is not None and isinstance(data.get("call"), str) and _number(data.get("filed")) \
                and data.get("nonce") == path.stem:
            found.append((path, data))
    return sorted(found, key=lambda item: (item[1]["filed"], item[0].name))


def _answered(positions: Positions, ask: Mapping[str, Any], now: float) -> bool:
    """True when Guy said yes (also one that ran out) or no to this file."""
    return ask["nonce"] in positions.yes or positions.no.get(ask["call"], -math.inf) >= ask["filed"]


def file_ask(chat: str, opened: float, console: str, tool: str, keys: Sequence[str], call: str, text: str,
             *, once: bool = False, proof: bool = False) -> str:
    """``once``: the question offers no "Yes for 1 hour". Put a question for Guy. Returns ``asked`` (a card waits, new or already there), ``answered_no`` (he said no to this
    call less than ``NO_S`` ago) or ``full`` (this chat has ``MAX_ASKS_CHAT`` waiting, or all have ``MAX_ASKS``).
    Raises ``OSError`` when it cannot be written."""
    positions, now = load(), time.time()
    said_no = positions.no.get(call)
    if said_no is not None and now - said_no < NO_S:
        return "answered_no"
    waiting = []
    for path, ask in _ask_files():
        stale = ask["call"] == call and _answered(positions, ask, now) and not now < positions.yes.get(ask["nonce"], 0)
        if stale:
            path.unlink(missing_ok=True)  # its answer is used up: ask anew
        elif ask["call"] == call:
            return "asked"
        elif not _answered(positions, ask, now):
            waiting.append(ask)
    if len(waiting) >= MAX_ASKS or sum(ask.get("chat") == chat for ask in waiting) >= MAX_ASKS_CHAT:
        return "full"
    nonce = secrets.token_hex(8)
    replace_file(_asks_dir() / f"{nonce}.json", {
        "v": 1, "nonce": nonce, "call": call, "chat": chat, "opened": opened, "pid": os.getpid(), "console": console,
        "tool": tool, "keys": list(keys), "text": text[:MAX_TEXT], "filed": now, **({"once": True} if once else {}), **({"proof": True} if proof else {})})
    return "asked"


def take_yes(call: str) -> str | None:
    """Use the yes of ``call``: its nonce, or None. Only the process whose rename of the ask file works gets it, once."""
    positions, now = load(), time.time()
    if positions.state != SET:
        return None
    for path, ask in _ask_files():
        if ask["call"] == call and now < positions.yes.get(ask["nonce"], 0):
            try:
                os.rename(path, path.with_suffix(".taken"))
            except FileNotFoundError:
                continue
            return ask["nonce"]
    return None


def drop_ask(call: str) -> None:
    """Remove the question of ``call``, answered or not: a later answer to it means nothing."""
    for suffix in (".json", ".taken"):
        for path, ask in _ask_files(suffix):
            if ask["call"] == call:
                path.unlink(missing_ok=True)


def give_back(nonce: str) -> None:
    """Return a taken yes of a call that sent nothing: the same nonce, the same end. Nothing when there is none."""
    taken = _asks_dir() / f"{nonce}.taken"
    try:
        os.rename(taken, taken.with_suffix(".json"))
    except FileNotFoundError:
        return


def asks() -> list[dict[str, Any]]:
    """The questions Guy has not answered, oldest first, each as its file holds it."""
    positions, now = load(), time.time()
    return [ask for _, ask in _ask_files() if not _answered(positions, ask, now)]


def drop_dead_asks(now: float) -> None:
    """Remove questions (taken ones too) whose process is gone or that are older than ``ASK_LIFE_S``."""
    for suffix in (".json", ".taken"):
        for path, ask in _ask_files(suffix):
            pid = ask.get("pid")
            if type(pid) is not int or not pid_alive(pid) or now - ask["filed"] > ASK_LIFE_S:
                path.unlink(missing_ok=True)
