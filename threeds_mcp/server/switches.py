"""The guard app's switches as the server obeys them (docs/rosalina-mcp/TOGGLES-PLAN.md, sections 3 to 5).

``begin`` judges a call once at its start (End, the number of chats, the time, Off); ``require`` asks for what stands at
Ask me. ``unattended.positions`` and ``unattended.seats`` hold the files. Nothing here talks to a console.
"""

from __future__ import annotations

import contextvars
import hashlib
import os
import stat
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from threeds_mcp.server import askwords
from threeds_mcp.server.results import Reason
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended import seats
from threeds_mcp.unattended.policy import Policy
from threeds_mcp.unattended.toolswitch import Refusal, landing_path

# The tools that send a file of this Mac, and the argument that names it: the file's content is part of "the same call".
_SENT_FILE: Mapping[str, str] = {"n3ds_title_install": "path", "n3ds_put": "local", "n3ds_3dsx_run": "local_file",
                                  "n3ds_plugin_run": "local_3gx"}
_OWN_CARD = frozenset({"n3ds_manifest_accept"})  # in app mode it shows a card of its own: the switch does not ask twice
MAX_LISTED = 20000  # files of a folder that "the same call" can hold; more cannot be asked about
UNHELD = "What this call would send cannot be read, or is more than can be checked, so no yes could hold it. Nothing is asked."
NOT_SET = "The guard app's switches are not set yet."
AGAIN = "Guy sees a card for this now. Make the same call again after the yes."


@dataclass
class CallSwitches:
    """What the switches said of one call. ``covered``: the switches a yes of this call was given for; ``taken``: the
    yeses it used (given back when the call ends REFUSED)."""

    tool: str
    console_id: str
    args: Mapping[str, Any]
    keys: tuple[str, ...]
    unattended: bool
    policy: Policy | None
    state: str
    call: str = ""
    covered: set[str] = field(default_factory=set)
    taken: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        """True when there is a positions file that was understood: without one the call goes as it did before."""
        return self.state == pos.SET


#: The switches of the call whose body runs now, for the checks made inside a tool body (install scan, ``reset_to``).
CURRENT: contextvars.ContextVar[CallSwitches | None] = contextvars.ContextVar("threeds_mcp_call_switches", default=None)


def is_free(tool: str) -> bool:
    """True for a tool that passes every switch (a name the table does not hold is no tool of a real server)."""
    return pos.TOOL_KEY.get(tool, pos.FREE) == pos.FREE


def ended() -> bool:
    """True when Guy ended this chat."""
    return seats.chat_id() in pos.load().ended


# ------------------------------------------------------------------------------------------------ the call's switches
def save_folders(positions: pos.Positions, policy: Policy | None, manifests: Any, unattended: bool) -> list[str]:
    """The save folders that count: the rules' under the keeper; in app mode those of the accepted manifests. Both add the
    ones the positions file holds."""
    found = list(positions.saves)
    if unattended:
        found += [title.save_folder for title in (policy.titles.values() if policy else ()) if title.save_folder]
    else:
        for manifest in _manifests(manifests):
            found += [*manifest.saves, *manifest.optional_saves]
    return found


def _manifests(manifests: Any) -> Iterable[Any]:
    names = getattr(manifests, "names", None)
    return [manifests.get(name) for name in names()] if names is not None else []


def _title_number(value: object) -> int | None:
    try:
        return int(str(value), 16)
    except ValueError:
        return None


def _app_has_saves(title_id: object, policy: Policy | None, manifests: Any) -> bool:
    wanted = _title_number(title_id)
    if wanted is None:
        return False
    if any(_title_number(m.title_id) == wanted and (m.saves or m.optional_saves) for m in _manifests(manifests)):
        return True
    return any(title.save_folder and any(_title_number(i) == wanted for i in title.title_ids)
               for title in (policy.titles.values() if policy else ()))


def keys_for(tool: str, args: Mapping[str, Any], folders: Collection[str], unattended: bool, policy: Policy | None,
             manifests: Any) -> tuple[str, ...]:
    """``positions.keys_of`` with what only the server can see: a deleted title that has saves, and a folder copy from
    above a save folder with a file that lands inside it."""
    args = dict(args)
    if tool == "n3ds_title_delete":
        args["app_has_saves"] = _app_has_saves(args.get("title_id"), policy, manifests)
    if tool == "n3ds_tree_put" and (inside := landing_path(args, folders)) is not None:
        args["path"] = inside
    return pos.keys_of(tool, args, folders, unattended)


def begin(tool: str, args: Mapping[str, Any], console_id: str, *, unattended: bool, policy: Policy | None,
          manifests: Any) -> CallSwitches:
    """The switches of one call, from the positions file as it is now. Judges nothing."""
    positions = pos.load()
    keys = keys_for(tool, args, save_folders(positions, policy, manifests, unattended), unattended, policy, manifests)
    return CallSwitches(tool, console_id, args, keys, unattended, policy, positions.state)


def refuse_ended() -> Refusal | None:
    """``chat_ended`` for a chat Guy ended."""
    if not ended():
        return None
    return Refusal(Reason.CHAT_ENDED, "Guy ended this chat in the guard app. Close the chat and open it anew to use the consoles.")


async def take_place(unattended: bool) -> Refusal | None:
    """Take or keep this chat's seat. The number of chats holds under the keeper only."""
    limit = pos.load().chats if unattended else 0
    try:
        said = await seats.take(limit)
    except OSError as exc:
        return Refusal(Reason.STATE_DIR_UNUSABLE, f"the seat could not be written ({type(exc).__name__})")
    if not said:
        return None
    others = [seat for seat in seats.seats() if seat["chat"] != seats.chat_id()][: max(limit, 1)]
    when = " and ".join(f"{datetime.fromtimestamp(seat['opened']):%H:%M}" for seat in others) or "a moment ago"
    chats = "1 chat" if limit == 1 else f"{limit} chats"
    opened = f"the chat opened at {when} does" if limit == 1 else f"the chats opened at {when} do"
    return Refusal(Reason.CHAT_LIMIT, f"Only {chats} may use the consoles, and {opened}. Guy can change that in the guard app.")


def judge(state: CallSwitches, *, budget_s: float, timed: bool) -> Refusal | None:
    """The file, the time (``timed``: not for a step of a call that was judged) and Off, at the start of a call."""
    positions = pos.load()
    if positions.state == pos.BROKEN:
        return Refusal(Reason.SWITCHES_UNSET, "The guard app's switches file cannot be read; Guy sets the switches anew.")
    if positions.state == pos.MISSING:
        if state.unattended and state.policy is not None and state.policy.full_control:
            return Refusal(Reason.SWITCHES_UNSET, NOT_SET)
        return None
    if state.unattended and timed and (late := pos.time_says(positions, time.time(), budget_s)):
        return Refusal(Reason.TIME_OVER, late)
    return _off(state, positions, state.keys)


def _off(state: CallSwitches, positions: pos.Positions, keys: Iterable[str]) -> Refusal | None:
    for key in keys:
        level = pos.level(positions, state.policy, state.console_id, key, state.unattended)
        top, why = pos.ceiling(state.policy, state.console_id, key, state.unattended)
        label = pos.SWITCHES[key].label
        if level == pos.OFF:
            because = f": {why}" if top == pos.OFF and why else ""
            return Refusal(Reason.SWITCHED_OFF, f'"{label}" is switched off in the guard app{because}')
        if state.unattended and top == pos.ASK and why == "its test has not passed yet":
            return Refusal(Reason.NOT_PROVEN_YET, f'"{label}" waits for its test on this console; a yes does not replace it')
    return None


# ------------------------------------------------------------------------------------------------ Ask me
def _digest(path: str) -> str:
    """The SHA-256 of the file a tool would read for ``path``. Raises ``OSError`` when it is no readable file."""
    path = os.path.expanduser(path)
    if not stat.S_ISREG(os.stat(path).st_mode):  # also: a pipe would block
        raise OSError("not a file")
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _cannot(error: OSError) -> None:
    raise error


def _sent(tool: str, args: Mapping[str, Any]) -> object:
    """What the files sent add to the name of "the same call". Raises ``OSError`` when it cannot be held. Blocking."""
    if (name := _SENT_FILE.get(tool)) is not None:
        return _digest(str(args[name])) if args.get(name) else None
    if tool == "n3ds_mod_run" and isinstance(files := args.get("files"), Mapping):
        return sorted((str(rel), _digest(str(source))) for rel, source in files.items())
    if tool != "n3ds_tree_put":
        return None
    root = os.path.expanduser(str(args.get("local", "")))
    if not os.path.isdir(root):
        return _digest(root)
    listed: list[tuple[str, int, int, int]] = []
    for folder, _, files in os.walk(root, onerror=_cannot):
        for name in files:
            full = os.path.join(folder, name)
            info = os.lstat(full)  # the change time too: no program can set it back
            listed.append((os.path.relpath(full, root), info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        if len(listed) > MAX_LISTED:
            raise OSError("too many files")
    return sorted(listed)


def name_call(state: CallSwitches) -> None:
    """Set ``state.call``, the name of "the same call". Blocking (it reads a sent file)."""
    try:
        sent = _sent(state.tool, state.args)
    except (OSError, ValueError):
        state.call = ""  # ``require`` refuses: a yes would hold nothing
        return
    state.call = pos.call_id(seats.chat_id(), state.console_id, state.tool, state.args, sent)


def _once(state: CallSwitches) -> bool:
    """True for a call that changes a save through the kit app: each one is asked for itself, no grant of an hour covers it."""
    return state.tool == "n3ds_kit_save" and "saves" in state.keys


def waits(state: CallSwitches, keys: Iterable[str], positions: pos.Positions | None = None) -> tuple[str, ...]:
    """Those of ``keys`` that stand at Ask me and that neither a yes of this call nor a grant covers."""
    positions = positions or pos.load()
    if positions.state != pos.SET or (state.tool in _OWN_CARD and not state.unattended):
        return ()
    now = time.time()
    return tuple(
        key for key in keys
        if key not in state.covered and (_once(state) or not pos.granted(positions, seats.chat_id(), key, state.console_id, now))
        and pos.level(positions, state.policy, state.console_id, key, state.unattended) == pos.ASK)


def require(state: CallSwitches, keys: Iterable[str], *, extra: bool = False) -> Refusal | None:
    """Let the call use ``keys`` now: Off refuses, Ask me takes a yes or files the question. ``extra``: a switch found
    after the call began (the install scan, a part of ``reset_to``, a play), which has a question of its own."""
    keys = tuple(keys)
    positions = pos.load()
    if positions.state == pos.MISSING:
        return None
    if positions.state == pos.BROKEN:
        return Refusal(Reason.SWITCHES_UNSET, "The guard app's switches file cannot be read; Guy sets the switches anew.")
    if (refusal := _off(state, positions, keys)) is not None:
        return refusal
    need = waits(state, keys, positions)
    if not need:
        state.covered.update(keys)  # let in by On or by a grant: a change in the middle asks nothing of this call
        return None
    if not state.call:
        name_call(state)
    if not state.call:
        return Refusal(Reason.BAD_ARGUMENT, UNHELD)
    call = pos.call_id(state.call, state.console_id, state.tool, {"extra": sorted(need)}) if extra else state.call
    nonce = pos.take_yes(call)
    if nonce is not None:
        state.taken.append(nonce)
        state.covered.update(state.keys if not extra else need)
        return None
    try:
        said = pos.file_ask(seats.chat_id(), seats.opened(), state.console_id, state.tool, need, call, askwords.says(state.tool, state.args),
                            once=_once(state))
    except (OSError, ValueError) as exc:
        return Refusal(Reason.STATE_DIR_UNUSABLE, f"the question could not be written ({type(exc).__name__})")
    words = {"asked": AGAIN, "answered_no": "Guy said no to this. Do not ask again; go on with other work.",
             "full": "Too many questions wait already. Go on with other work."}[said]
    labels = ", ".join(f'"{pos.SWITCHES[key].label}"' for key in need)
    if pos.clock_behind(positions.written, time.time()):  # why a switch that is On asks
        words = f"{pos.CLOCK_BEHIND} {words}"
    return Refusal(Reason.ASKED, f"{labels} is on Ask me. {words}")


def require_in_call(state: CallSwitches, key: str) -> Refusal | None:
    """``require`` for what a running call comes to: Off refuses; a call that got a yes is not asked again."""
    positions = pos.load()
    if positions.state == pos.SET and key in state.covered:
        return _off(state, positions, (key,))
    return require(state, (key,), extra=True)


def require_save_write(tool: str, args: Mapping[str, Any], manifests: Any) -> Refusal | None:
    """``saves`` for a ``tool`` that a tool body runs itself (``reset_to``'s folder copy and delete)."""
    state = CURRENT.get()
    if state is None:
        return None
    folders = save_folders(pos.load(), state.policy, manifests, state.unattended)
    if "saves" not in keys_for(tool, args, folders, state.unattended, state.policy, manifests):
        return None
    return require(state, ("saves",), extra=True)


def require_current(key: str) -> Refusal | None:
    """``require`` for a switch a tool body found it needs (the install scan's ``uncommitted``)."""
    state = CURRENT.get()
    return None if state is None else require(state, (key,), extra=True)


def give_back(state: CallSwitches | None) -> None:
    """A call that ended REFUSED sent nothing: its yeses are still there."""
    if state is None:
        return
    for nonce in state.taken:
        pos.give_back(nonce)
    state.taken.clear()
