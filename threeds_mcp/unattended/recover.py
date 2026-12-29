"""The automatic check of each latch class (UNATTENDED-PLAN revision 4, 3.7; ``maint`` runs them).

Each check returns a list of ``Check``. A class passes only when every part is True; None means a part could not run. Nothing
here clears a latch, parks or writes evidence. No value holds an address, a title id or a latch text; a path is named only for a part file a put left.
The writes of the classes ``link_write``, ``install`` and ``other`` are read from the note of the last write (``server/lastwrite``).
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threeds_mcp.config import ConfigError, validate_console_id
from threeds_mcp.files.policy import WALL_PART_SUFFIX
from threeds_mcp.gdb import catchrecord
from threeds_mcp.install.link_install import LinkTitles
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina import autoupdate, updatecmds
from threeds_mcp.rosalina.ledger import LedgerError, LedgerStore
from threeds_mcp.server import lastwrite
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, Entry, latch_lock, read_entries
from threeds_mcp.server.linkrun import default_link_factory
from threeds_mcp.unattended import freeze

HASH_BUDGET_S = 120.0  # the console reads the whole file back
LIST_BUDGET_S = 30.0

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
    open_link: Callable[[], Any] | None = None  # a new link to this console; None: the stored key and address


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


def _input_parts(run: Run, *, send: bool = True) -> list[Check]:
    before = [_neutral(run.neutral), _no_debugger(run)]
    if not send or not all(check.ok is True for check in before):
        return [*before, Check("restart", "not sent", None)]  # this run cannot pass: the console is left as it is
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


# ------------------------------------------------------------------------------------------- link_write, install, other
def _opened(run: Run) -> Any:
    """A new link to this console, or None when no key is stored."""
    if run.open_link is not None:
        return run.open_link()
    target = link.default_link_target(run.console_id)
    return None if target is None else default_link_factory(target)


def _noted(run: Run, cls: str, slot: str) -> tuple[dict[str, Any] | None, str]:
    """The slot of the note when it can speak for the latch of ``cls``, else why it cannot. It must be there, say what the
    write was (or that there was none yet) and be no younger than the earliest latch of the class."""
    try:
        noted = lastwrite.read(run.directory)[slot]
    except (OSError, ValueError):
        return None, "no note"
    if noted["what"] == lastwrite.UNKNOWN_WRITE:
        return None, "not known"
    times = [entry.time for entry in run.entries if entry.cls == cls]
    if not times or min(times) <= 0 or not noted["t"] <= min(times):
        return None, "younger than the latch"
    return noted, ""


def _says_what(slot: str, noted: dict[str, Any]) -> bool:
    """The note names a write that can be read back."""
    if slot == lastwrite.TITLE_SLOT:
        return noted["what"] in (lastwrite.INSTALL, lastwrite.DELETE) and isinstance(noted.get("title_id"), int)
    return (noted["what"] == lastwrite.PUT and isinstance(noted.get("path"), str) and isinstance(noted.get("sha256"), str)
            and isinstance(noted.get("size"), int))


def _silent_slots(run: Run, cls: str) -> dict[str, str]:
    """The slots ``cls`` needs that cannot speak for its latch, each with why. Read from this Mac alone."""
    silent = {}
    for slot in _SLOTS_OF.get(cls, ()):
        noted, why = _noted(run, cls, slot)
        if noted is not None and not (cls == "other" and noted["what"] == lastwrite.NONE_YET) and not _says_what(slot, noted):
            why = "no write noted"
        if why:
            silent[slot] = why
    return silent


def _file_read(run: Run, noted: dict[str, Any]) -> Check:
    """Hash the path again. No answer from the console is a part that could not run."""
    path, wanted = noted.get("path"), (noted.get("sha256"), noted.get("size"))
    if not isinstance(path, str) or not isinstance(wanted[0], str) or not isinstance(wanted[1], int):
        return Check("file", "no note", None)
    opened = _opened(run)
    if opened is None:
        return Check("file", "no link", None)
    with opened as lk:
        got = FsOps(lk).hash(path, HASH_BUDGET_S)
    if got.kind is link.ResultKind.OK and tuple(got.value) == wanted:  # type: ignore[arg-type]
        return Check("file", "whole", True)
    if got.kind is link.ResultKind.FAILED and got.code == "not_found":
        before = noted.get("before")  # a replace deletes the old file first: absent is good only where none stood
        if before == lastwrite.BEFORE_NO:
            return Check("file", "absent", True)
        if before == lastwrite.BEFORE_YES:
            return Check("file", "the old file is gone", False)
        return Check("file", "absent; not known whether a file stood there", None)
    if got.kind not in (link.ResultKind.OK, link.ResultKind.FAILED):
        return Check("file", "not read", None)
    return Check("file", f"not whole; part file: {path}{WALL_PART_SUFFIX}", False)


def _title_read(run: Run, noted: dict[str, Any]) -> Check:
    """The title list again. An install that is absent proves nothing: the console does not say whether one is still pending."""
    kind, title_id, old = noted["what"], noted.get("title_id"), noted.get("old")
    if kind not in (lastwrite.INSTALL, lastwrite.DELETE) or not isinstance(title_id, int):
        return Check("title", "no note", None)
    opened = _opened(run)
    if opened is None:
        return Check("title", "no link", None)
    with opened as lk:
        got = LinkTitles(lk).list(LIST_BUDGET_S)
    if got.kind is not link.ResultKind.OK:
        return Check("title", "not read", None)
    listing: Any = got.value
    entry = listing.find(title_id)
    if entry is None:
        if listing.truncated:
            return Check("title", "not in a list that is cut short", None)
        return Check("title", "absent", True if kind == lastwrite.DELETE else None)
    if not entry.owned:
        return Check("title", "not ours", False)
    if kind == lastwrite.INSTALL and entry.version == noted.get("new"):
        return Check("title", "new version", True)
    if old is not None and entry.version == old:
        return Check("title", "old version", True)
    return Check("title", "another version", False)


def check_link_write(run: Run) -> list[Check]:
    noted, why = _noted(run, "link_write", lastwrite.FILE_SLOT)
    if noted is None or noted["what"] != lastwrite.PUT:
        return [Check("file", why or "no write noted", None)]
    return [_file_read(run, noted)]


def check_install(run: Run) -> list[Check]:
    noted, why = _noted(run, "install", lastwrite.TITLE_SLOT)
    if noted is None:
        return [Check("title", why, None)]
    return [_title_read(run, noted)]


def _part(run: Run, slot: str, read: Callable[[Run, dict[str, Any]], Check]) -> Check:
    noted, why = _noted(run, "other", slot)
    if noted is None:
        return Check(slot, why, None)
    if noted["what"] == lastwrite.NONE_YET:
        return Check(slot, "none yet", True)
    return read(run, noted)


def _unread(run: Run, slot: str, silent: dict[str, str]) -> Check:
    """A slot's part when nothing is sent for it."""
    if slot in silent:
        return Check(slot, silent[slot], None)
    noted, _ = _noted(run, "other", slot)
    if noted is not None and noted["what"] == lastwrite.NONE_YET:
        return Check(slot, "none yet", True)
    return Check(slot, "not read", None)


def check_other(run: Run) -> list[Check]:
    """A write nobody classed: the input check (with its one restart), then both slots of the note. When a slot cannot speak
    for the latch the class cannot pass, and nothing is sent: no restart, no read (``run_checks`` holds the restart back)."""
    silent = _silent_slots(run, "other")
    if silent:
        if run.input_checks is None:
            run.input_checks = _input_parts(run, send=False)
        return [*check_input(run), *(_unread(run, slot, silent) for slot in _SLOTS_OF["other"])]
    return [*check_input(run), _part(run, lastwrite.TITLE_SLOT, _title_read), _part(run, lastwrite.FILE_SLOT, _file_read)]


# ------------------------------------------------------------------------------------------------------- module_update
def check_module_update(run: Run) -> list[Check]:
    """The latch a chat's module update writes before it sends anything. An open update is settled first, by the reading of
    ``--settle``; then the row must be closed, no trial open and the running digits those of the old or the new module.
    A record that cannot be read or written, and a console that does not answer, leave the latch."""
    store = LedgerStore(run.directory)
    try:
        before = store.read()
    except LedgerError:
        return [Check("update_record", "unreadable", None)]
    lk = _opened(run)
    if lk is None:
        return [Check("status", "no link key", None)]
    with lk:
        if (open_row := before.open) is not None:
            _, end = updatecmds.read_open_end(lk, open_row)
            assert end is not None
            try:
                autoupdate.write_end(store, end, open_row, time.time())
            except (LedgerError, OSError):
                return [Check("update_record", "not written", None)]
        got = FsOps(lk).status()
    try:
        after = store.read()
    except LedgerError:
        return [Check("update_record", "unreadable", None)]
    checks = [Check("update_row", "closed" if after.open is None else "open", after.open is None)]
    if got.kind is not link.ResultKind.OK:
        return [*checks, Check("status", "no answer", None)]
    status: frames.Status = got.value  # type: ignore[assignment]
    if open_row is not None:
        allowed = {open_row.old_sha4, open_row.new.sha256[:8]}
    else:
        allowed = set() if after.running is None else {after.running.sha256[:8]}
    if status.trial_state is None or status.running_sha4 is None:
        return [*checks, Check("trial_state", "not reported", None)]
    return [*checks, Check("trial_state", status.trial_state, status.trial_state == frames.TrialState.NONE),
            Check("running_build", status.build, status.running_sha4.hex() in allowed)]


# -------------------------------------------------------------------------------------------------------------- others
def check_not_built(run: Run) -> list[Check]:
    return [Check("not_built", "no check for this class yet", None)]


RESTARTING = ("input", "catch_lost", "other")
_CHECKS = {"input": check_input, "catch_lost": check_input, "wireless": check_wireless, "group": check_group,
           "link_write": check_link_write, "install": check_install, "module_update": check_module_update, "other": check_other}
_SLOTS_OF = {"link_write": (lastwrite.FILE_SLOT,), "install": (lastwrite.TITLE_SLOT,),
             "other": (lastwrite.TITLE_SLOT, lastwrite.FILE_SLOT)}


def _cannot_pass(run: Run, cls: str) -> bool:
    """Known before anything is sent: the class has no check, or a slot it needs cannot speak."""
    return cls not in _CHECKS or bool(_silent_slots(run, cls))


def run_checks(run: Run, classes: list[str]) -> list[tuple[str, list[Check]]]:
    """(class, its checks) for every waiting class. The classes that restart go last: a restart sets ``radio_end`` to 0.
    When one class cannot pass, or a check of a class that does not restart is not good, the latch stays whatever the others
    say, so nothing is restarted for them."""
    if any(_cannot_pass(run, cls) for cls in classes):
        run.input_checks = _input_parts(run, send=False)
    done = {cls: _CHECKS.get(cls, check_not_built)(run) for cls in classes if cls not in RESTARTING}
    if run.input_checks is None and any(check.ok is not True for checks in done.values() for check in checks):
        run.input_checks = _input_parts(run, send=False)
    done |= {cls: _CHECKS.get(cls, check_not_built)(run) for cls in classes if cls in RESTARTING}
    return [(cls, done[cls]) for cls in classes]
