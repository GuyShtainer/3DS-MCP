"""The one path of the unattended switch for the menu, the terminal and the agents, and its setting
(UNATTENDED-SWITCH-PLAN 1.5 to 1.7).

Who asks, may they, ``controlcmd.on`` or ``off`` as they are, then keep who switched. The order of the refusals of
``on`` and ``off`` exists there and only there. Three small files in the state folder, all 0600:
``switch-agents.json`` (the setting) and ``switch-last.json`` (the last switch and the last refused click), both
replaced whole, and ``switch.lock``. A fourth, ``switch-last.lock``, only keeps two writers of ``switch-last.json`` apart.

A person's ``off`` never waits for that lock and is never refused because of it. So that a running ``on`` hears of it,
every person's ``off`` also replaces ``switch-off.json``, which ``on`` compares with what it read before it began.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO

from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import clean_text
from threeds_mcp.unattended import controlcmd, windowlock
from threeds_mcp.unattended.caller import Caller

AGENTS_FILE = "switch-agents.json"
LAST_FILE = "switch-last.json"
OFF_FILE = "switch-off.json"
SWITCH_LOCK = "switch.lock"  # held for the whole of one switch, but never waited for by a person's `off`
KEEP_LOCK = "switch-last.lock"  # held only while LAST_FILE is read and written again
KEEP_TAKE_S = 0.5
PERSON_OFF_TAKE_S = 0.1  # enough to get past another's look at the lock
MAX_BYTES = 4096
MAX_KEPT_LINES = 6  # of a refused click
FORBIDDEN = (
    "agents may not use this switch; a person allows it in the menu bar or with 3ds-mcp unattended agents allow"
)
BUSY = "a switch is already running"
NOT_ANSWERING_PLAY = "the keeper does not answer, so it is not known whether something plays; an agent may not switch it off"


@dataclass(frozen=True)
class Result:
    """How a switch ended: the exit code, the lines for the caller, and ``why`` it did not work (``""``, ``forbidden``,
    ``playing``, ``busy`` or ``refused``: ``on`` or ``off`` itself said no)."""

    code: int
    lines: tuple[str, ...]
    why: str


# --- the small files -------------------------------------------------------------


def _read_object(name: str) -> dict[str, Any] | None:
    """The JSON object in file ``name`` of the state folder; None when there is no file. Raises ``OSError`` or
    ``ValueError`` (with the reason) for a link, another owner, too much text or anything that is not an object."""
    try:
        fd = os.open(state_dir() / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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


def _encode(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode()


def _replace_file(name: str, value: dict[str, Any]) -> None:
    """Put ``value`` in file ``name``: written to a temporary file (0600), then renamed over whatever is there."""
    folder = state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f"{name}.", dir=folder)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(_encode(value))
        os.replace(temporary, folder / name)
    finally:
        Path(temporary).unlink(missing_ok=True)  # left only when something above failed


# --- the setting -----------------------------------------------------------------


def agents_setting() -> tuple[bool, str]:
    """(agents may use the switch, what is wrong with the setting file or ""). No file: allowed. A file that cannot be
    read as it should be: forbidden."""
    try:
        value = _read_object(AGENTS_FILE)
    except (OSError, ValueError) as exc:
        reason = "it is a link or cannot be opened" if isinstance(exc, OSError) else clean_text(str(exc))
        return False, f"{AGENTS_FILE} cannot be used: {reason}"
    if value is None:
        return True, ""
    if value.get("v") != 1 or value.get("agents") not in ("allowed", "forbidden"):
        return False, f"{AGENTS_FILE} cannot be used: it holds a value that is not understood"
    return value["agents"] == "allowed", ""


def set_agents(allowed: bool) -> None:
    """Replace the setting file, also a broken one or a link (the link, not its target). Raises ``OSError``."""
    _replace_file(AGENTS_FILE, {"v": 1, "agents": "allowed" if allowed else "forbidden"})


# --- a person's off --------------------------------------------------------------


def _note_off() -> None:
    with contextlib.suppress(OSError):  # without the folder no `on` can be running
        _replace_file(OFF_FILE, {"v": 1, "at": time.time_ns()})


def _off_note() -> dict[str, Any] | None:
    try:
        return _read_object(OFF_FILE)
    except (OSError, ValueError):
        return None


# --- who switched last -----------------------------------------------------------


def _is_time(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def last_switch() -> dict[str, Any]:
    """``{"last": {"on","by","at","folder"} | None, "refused": {"on","at","lines"} | None}``; ``at`` is in seconds since
    the epoch. Never raises: what cannot be read is None."""
    try:
        value = _read_object(LAST_FILE) or {}
    except (OSError, ValueError):
        value = {}
    last, refused = value.get("last"), value.get("refused")
    if not (isinstance(last, dict) and isinstance(last.get("on"), bool) and isinstance(last.get("by"), str)
            and _is_time(last.get("at")) and isinstance(last.get("folder"), str)):  # fmt: skip
        last = None
    if not (isinstance(refused, dict) and isinstance(refused.get("on"), bool) and _is_time(refused.get("at"))
            and isinstance(refused.get("lines"), list)
            and all(isinstance(line, str) for line in refused["lines"])):  # fmt: skip
        refused = None
    return {"last": last, "refused": refused}


def folder_here() -> str:
    """The name of the folder this process works in; "" when it cannot be had (it may have been removed)."""
    try:
        return Path.cwd().name
    except OSError:
        return ""


def keep_refused(on: bool, line: str) -> None:
    """Keep ``line`` as the menu's refused click, for a click that reached no switch. Never raises ``OSError``."""
    with contextlib.suppress(OSError):
        _keep(on, Caller.MENU, "", False, 1, (line,), time.time())


def _keep(on: bool, caller: Caller, folder: str, changed: bool, code: int, lines: tuple[str, ...],
          began: float) -> None:  # fmt: skip
    """Keep who switched when the state changed, and a menu's refused click; any switch clears a refusal that is older
    than its own start at ``began``.

    ``KEEP_LOCK`` keeps two writers apart: a person's `off` runs beside an `on`. When it cannot be taken the click is
    written anyway."""
    fd = None
    with contextlib.suppress(OSError):
        state_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = windowlock.take(state_dir() / KEEP_LOCK, KEEP_TAKE_S)
    try:
        _write_last(on, caller, folder, changed, code, lines, began)
    finally:
        if fd is not None:
            windowlock.release(fd)


def _write_last(on: bool, caller: Caller, folder: str, changed: bool, code: int, lines: tuple[str, ...],
                began: float) -> None:  # fmt: skip
    """Read ``LAST_FILE`` and replace it with what this click adds."""
    before = last_switch()
    newer = before["refused"] if before["refused"] and before["refused"]["at"] > began else None
    value: dict[str, Any] = {"last": before["last"], "refused": newer}
    if changed:
        name = Path(folder).name if caller is Caller.AGENT else ""
        value["last"] = {"on": on, "by": caller.value, "at": time.time(), "folder": clean_text(name)}
    if caller in (Caller.MENU, Caller.APP) and code != 0:  # a click: the clicker reads no terminal
        kept = [clean_text(line) for line in lines[:MAX_KEPT_LINES]]
        value["refused"] = {"on": on, "at": time.time(), "lines": kept}
        while kept and len(_encode(value)) > MAX_BYTES:  # it must be read back
            kept.pop()
    if value != before:
        _replace_file(LAST_FILE, value)


def status_fields(parts: controlcmd.Parts | None = None) -> dict[str, Any]:
    """``{"agents","wanted","switching","last"}``, and ``agents_problem`` when the setting file is broken. Local files only."""
    parts = controlcmd.Parts() if parts is None else parts
    allowed, problem = agents_setting()
    fields = {"agents": "allowed" if allowed else "forbidden", "wanted": parts.wanted(),
              "switching": windowlock.taken(state_dir() / SWITCH_LOCK), "last": last_switch()["last"]}  # fmt: skip
    if problem:
        fields["agents_problem"] = problem
    return fields


# --- the switch ------------------------------------------------------------------


class _Out(io.StringIO):
    """Keeps what is printed and passes it on to ``tee`` as it comes."""

    def __init__(self, tee: TextIO | None) -> None:
        super().__init__()
        self.tee = tee

    def write(self, text: str) -> int:
        if self.tee is not None:
            self.tee.write(text)
        return super().write(text)

    def flush(self) -> None:
        if self.tee is not None:
            self.tee.flush()


def _agent_may_not_stop(answer: controlcmd.Answer | None) -> str:
    """Why an agent may not stop the keeper that gave ``answer`` (None: none): which consoles it plays on and what each
    did last, or that this is not known. "" when it may."""
    if answer is None or not answer.is_keeper:
        window = answer is not None and answer.is_window  # the keeper steps aside for a window: it plays nothing
        silent = not window and windowlock.held(controlcmd.keeper_lock(Path(guard_socket_path())))
        return NOT_ANSWERING_PLAY if silent else ""
    ids = answer.reply.get("ids", {})
    actions = answer.reply.get("last_actions", [])  # of all consoles together, "<id>: " in front when there are several
    notes = []
    for ident, entry in ids.items():
        if not entry.get("playing"):
            continue
        own = actions
        if len(ids) > 1:
            own = [a.removeprefix(f"{ident}: ") for a in actions if a.startswith(f"{ident}: ")]
        notes.append(f"{clean_text(ident)} (last: {clean_text(own[-1]) if own else 'not known'})")
    return f"something is playing, so an agent may not switch it off: {', '.join(notes)}" if notes else ""


def _early(out: _Out, why: str, line: str) -> Result:
    print(line, file=out, flush=True)
    return Result(1, (line,), why)


def switch(on: bool, caller: Caller, parts: controlcmd.Parts | None = None, *, folder: str = "",
           tee: TextIO | None = None) -> Result:  # fmt: skip
    """Switch the keeper on or off for ``caller``. Every line is kept in the result and, as it comes, printed to ``tee``
    (never pass stdout where it belongs to a protocol). ``folder`` is where an agent works."""
    parts = controlcmd.Parts() if parts is None else parts
    out = _Out(tee)
    began = time.time()
    if caller is Caller.AGENT and not agents_setting()[0]:
        return _early(out, "forbidden", FORBIDDEN)
    if caller is Caller.AGENT and not on:
        line = _agent_may_not_stop(parts.ask(Path(guard_socket_path())))
        if line:
            return _early(out, "playing", line)
    person_off = not on and caller is not Caller.AGENT
    off_before = _off_note()  # before the lock: an `off` that then finds it held writes after this
    fd, refusal = None, None
    try:
        state_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = windowlock.take(state_dir() / SWITCH_LOCK, PERSON_OFF_TAKE_S if person_off else windowlock.TAKE_S)
    except BlockingIOError:
        refusal = ("busy", BUSY)
    except OSError as exc:
        refusal = ("refused", f"{SWITCH_LOCK} cannot be taken (error {exc.errno}); nothing was switched")
    if person_off:
        _note_off()  # after the try for the lock, whatever came of it
    elif refusal is not None:
        if caller is Caller.MENU and refusal[0] != "busy":
            keep_refused(on, refusal[1])
        return _early(out, *refusal)
    held: list[str] = []

    def may_stop(answer: controlcmd.Answer | None) -> str:
        line = _agent_may_not_stop(answer)
        if line:
            held.append(line)
        return line

    def may_start() -> str:
        return FORBIDDEN if caller is Caller.AGENT and not agents_setting()[0] else ""

    parts = replace(parts, out=out, may_start=may_start, called_off=lambda: _off_note() != off_before)
    if caller is Caller.AGENT:
        parts = replace(parts, may_stop=may_stop)
    try:
        code, changed = _run(on, parts)
        try:
            _keep(on, caller, folder, changed, code, tuple(out.getvalue().splitlines()), began)
        except OSError as exc:  # the switch itself is done: say so, do not undo its result
            parts.say(f"who switched could not be kept (error {exc.errno})")
    finally:
        if fd is not None:
            windowlock.release(fd)
    lines = tuple(out.getvalue().splitlines())
    why = "" if code == 0 else "playing" if held else "forbidden" if FORBIDDEN in lines else "refused"
    return Result(code, lines, why)


def _run(on: bool, parts: controlcmd.Parts) -> tuple[int, bool]:
    """``on`` or ``off``: its exit code, and whether it changed what there is."""
    sock = Path(guard_socket_path())
    answer = parts.ask(sock)  # before: what there is to change
    ran = answer is not None and answer.is_keeper
    if not on:
        ran = ran or windowlock.held(controlcmd.keeper_lock(sock)) or parts.wanted()
    wanted = parts.wanted()
    code = controlcmd.on(parts) if on else controlcmd.off(parts)
    if on:  # also an `on` that gave up leaves the keeper wanted
        return code, (code == 0 and not ran) or (not wanted and parts.wanted())
    return code, (code == 0 and ran) or (wanted and not parts.wanted())  # also an `off` that got as far as `unwant`
