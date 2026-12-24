"""The automatic check of each latch class (UNATTENDED-PLAN revision 4, 3.7; ``maint`` runs them).

Each check returns a list of ``Check``. A class passes only when every part is True; None means a part could not run. Nothing
here clears a latch, parks or writes evidence. No value holds an address, a title id or a latch text.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.config import ConfigError, validate_console_id
from threeds_mcp.gdb import catchrecord
from threeds_mcp.link import frames
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, Entry, latch_lock, read_entries
from threeds_mcp.unattended import freeze

# the one text ``GroupBook.mirror`` writes into the other members' records
_MIRRORED = re.compile(r"group member ([a-z0-9]+) latched in group ([a-z0-9-]+)")


@dataclass(frozen=True)
class Check:
    name: str
    value: str | int  # what was read
    ok: bool | None  # None: the part could not run


@dataclass
class Run:
    """One run's checks of one console."""

    parts: freeze.Parts
    directory: Path  # the console's folder
    console_id: str
    neutral: bool | None  # what the keeper saw of its neutral packet; None: it did not say
    entries: list[Entry]  # what waits
    folder_of: Callable[[str], Path]  # another console's folder
    park: str = ""  # a key of ``park.HAND_STEPS``, set by a check
    input_checks: list[Check] | None = None  # made once: one restart serves every class of the run


# --------------------------------------------------------------------------------------------------- input, catch_lost
def _neutral(neutral: bool | None) -> Check:
    return Check("neutral", {True: "yes", False: "no", None: "not given"}[neutral], neutral)


def _no_debugger(run: Run) -> Check:
    """The record of a catch: none is good; one that is there, or cannot be read, is not."""
    try:
        os.lstat(catchrecord.record_path(run.console_id, run.directory))
    except FileNotFoundError:
        return Check("no_debugger", "none", True)
    except OSError:
        return Check("no_debugger", "unreadable", None)
    readable = catchrecord.read(run.console_id, run.directory) is not None
    return Check("no_debugger", "present" if readable else "unreadable", False)


def _restart(run: Run) -> tuple[Check, freeze.Outcome]:
    outcome = freeze.restart_console(run.parts, needed=True)
    if outcome.kind == "park":
        run.park = outcome.park
        return Check("restart", f"park: {outcome.park}", False), outcome
    return Check("restart", outcome.kind, True if outcome.kind == "restarted" else None), outcome


def _switch(name: str, value: int | None) -> Check:
    if value is None:
        return Check(name, "not reported", None)
    return Check(name, value, value == 0)


def _after_restart(status: frames.Status | None, outcome: freeze.Outcome) -> list[Check]:
    """One STATUS after the restart: the count is one up, no app runs, input and the debugger are off."""
    if status is None:
        boot = Check("boot_count", "not reported", None)
        title = Check("running_title", "not reported", None)
    else:
        boot = Check("boot_count", status.boot_count, status.boot_count == outcome.boot_after == outcome.boot_before + 1)
        if status.running_title is None:  # not 0: not known
            title = Check("running_title", "not reported", None)
        else:
            title = Check("running_title", "none" if status.running_title == 0 else "an app", status.running_title == 0)
    return [boot, title, _switch("input_arm", None if status is None else status.input_arm),
            _switch("debugger_arm", None if status is None else status.debugger_arm)]


def _input_parts(run: Run) -> list[Check]:
    before = [_neutral(run.neutral), _no_debugger(run)]
    if not all(check.ok is True for check in before):
        return [*before, Check("restart", "not sent", None)]  # a part failed already: the console is left as it is
    restart, outcome = _restart(run)
    if restart.ok is not True:
        return [*before, restart]
    return [*before, restart, *_after_restart(run.parts.look(), outcome)]


def check_input(run: Run) -> list[Check]:
    if run.input_checks is None:
        run.input_checks = _input_parts(run)
    return run.input_checks


# ------------------------------------------------------------------------------------------------------------ wireless
def check_wireless(run: Run) -> list[Check]:
    """STATUS came, so the login works, and it says the last off ended: 0 is no off this boot, 4 is not confirmed."""
    status = run.parts.look()
    login = Check("login", "no answer", None) if status is None else Check("login", "works", True)
    ended = None if status is None else status.radio_end
    if ended is None:
        return [login, Check("radio_end", "not reported", None)]
    return [login, Check("radio_end", ended, ended not in (0, 4))]


# --------------------------------------------------------------------------------------------------------------- group
def _named_member(run: Run, entry: Entry) -> str | None:
    found = _MIRRORED.fullmatch(entry.text)
    if found is None or found[2] != entry.gid or found[1] == run.console_id:
        return None
    try:
        validate_console_id(found[1])
    except ConfigError:
        return None
    return found[1]


def _readable(path: Path) -> bool:
    try:
        return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError):
        return False


def _member_free(run: Run, entry: Entry) -> Check:
    """The named member holds no latch of its own. A mirrored record is of class ``group`` and is not its own."""
    member = _named_member(run, entry)
    if member is None:
        return Check("member_free", "no member named", None)
    folder = run.folder_of(member)
    if not folder.is_dir():
        return Check("member_free", "unreadable", None)
    with latch_lock(folder):
        paths = [folder / GUARD_LATCH_FILE, folder / PENDING_LATCH_FILE]
        if not all(_readable(path) for path in paths):
            return Check("member_free", "unreadable", None)
        own = any(other.cls != "group" for path in paths for other in read_entries(path) or [])
    return Check("member_free", "latched" if own else "free", not own)


def check_group(run: Run) -> list[Check]:
    return [_member_free(run, entry) for entry in run.entries if entry.cls == "group"]


# -------------------------------------------------------------------------------------------------------------- others
def check_not_built(run: Run) -> list[Check]:
    return [Check("not_built", "no check for this class yet", None)]


_RESTARTING = ("input", "catch_lost")
_CHECKS = {"input": check_input, "catch_lost": check_input, "wireless": check_wireless, "group": check_group}


def run_checks(run: Run, classes: list[str]) -> list[tuple[str, list[Check]]]:
    """(class, its checks) for every waiting class. The classes that restart go last: a restart sets ``radio_end`` to 0."""
    done = {cls: _CHECKS.get(cls, check_not_built)(run) for cls in sorted(classes, key=_RESTARTING.__contains__)}
    return [(cls, done[cls]) for cls in classes]
