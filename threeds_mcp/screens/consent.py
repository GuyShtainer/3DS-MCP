"""``n3ds_sitting_consent``: Guy's yes for a Mac-side stimulus or the room microphone, once per run (KIT-PLAN section 2.K15).

The agent can only cause the question; only Guy's key at the guard window writes a flag file. A flag file sits in the state
folder and holds the base name of the run folder it was given for, so a flag left from another run, or with no run open,
is no yes. ``n3ds_run_end`` clears both flags. Nothing here touches the console or starts a process.
"""

from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from threeds_mcp.config import state_dir
from threeds_mcp.run.transcript import RecordError
from threeds_mcp.server.answers import NOBODY, UNATTENDED_REASON, is_unattended
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended.policy import Policy, PolicyError, allows, in_quiet_hours, load_installed

ROOM_MIC_FLAG = "room-mic-yes"
STIMULI_FLAG = "stimuli-ok"
FLAGS = (ROOM_MIC_FLAG, STIMULI_FLAG)
STIMULI_MAX_SECONDS = 60.0  # the longest one picture or sound may run; the stimuli tools cap their seconds at this
KINDS = {"room_mic": ROOM_MIC_FLAG, "stimuli": STIMULI_FLAG}
QUESTIONS = {
    "room_mic": "May the Mac's room microphone record sound during this run?",
    "stimuli": f"During this run your Mac's second screen goes full screen for up to {STIMULI_MAX_SECONDS:g} s at a time "
               "and tones play through its speakers; there is no total cap per run. OK?",
}  # fmt: skip
TOOL = "n3ds_sitting_consent"


FLAG_MAX_BYTES = 256  # a run folder's base name is far shorter; a bigger file is no flag


def flag_yes(directory: Path | None, name: str, run_name: str | None) -> bool:
    """True while the flag file ``name`` in the state folder names the open run (its folder's base name). A flag left from
    another run, an unreadable one, a link, a FIFO or other non-regular file, one owned by someone else or writable by
    group or other, a big one, or no open run is no yes. The read never follows a link and never blocks (as
    ``install/confirm.py`` reads its record)."""
    if run_name is None:
        return False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open((directory or state_dir()) / name, flags)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > FLAG_MAX_BYTES or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return False
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(FLAG_MAX_BYTES + 1)
    except OSError:
        return False
    finally:
        os.close(fd)
    try:
        return raw.decode("utf-8").strip() == run_name
    except UnicodeDecodeError:
        return False


def write_flag(directory: Path | None, name: str, run_name: str) -> None:
    """Write the flag file ``name`` (0600) holding ``run_name``: a temp file made here (``O_EXCL``, no link followed), fsynced,
    then renamed over the flag, so a reader sees the old file or the whole new one. Raises OSError when it cannot."""
    folder = directory or state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f".{name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(run_name)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, folder / name)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def clear_flag(directory: Path | None, name: str) -> bool:
    """Remove the flag file ``name``; True when it was there and is gone (a flag that cannot be removed is skipped: a stale
    flag names its run, so it is no yes anyway)."""
    try:
        ((directory or state_dir()) / name).unlink()
    except OSError:  # FileNotFoundError included
        return False
    return True


def clear_flags(directory: Path | None = None) -> list[str]:
    """Remove every flag file (the run's end), best effort. Returns the names that were there and are gone."""
    return [name for name in FLAGS if clear_flag(directory, name)]


HUMAN_REASONS = ("", "no", "timeout", "client gone")  # the guard's own words for a person's no or a lapsed question; "key <k>" too


def guard_error(reason: str) -> bool:
    """True when ``reason`` is a failure of the guard (a socket error, an unbound client) and not a person's answer."""
    return reason not in HUMAN_REASONS and not reason.startswith("key ")


def guard_words(reason: str) -> str:
    """``reason`` for a refusal's text: a failure of the guard is named as one, so nobody reads it as a person's no. A
    person's answer and ``unattended`` (nobody was asked) come back as they are."""
    if reason == UNATTENDED_REASON or not guard_error(reason):
        return reason
    return f"the guard did not answer ({reason})"


# ---- under a keeper the policy stands in for the person's yes ----------------------------------------------------------
POLICY_REASONS = frozenset({Reason.POLICY_REFUSED, Reason.SWITCHED_OFF, Reason.QUIET_HOURS})


def installed_policy() -> Policy:
    """The installed policy as of today; raises ``PolicyError``."""
    return load_installed(today=date.today())


def policy_refusal(policy: Callable[[], Policy], now: Callable[[], datetime], console_id: str, switch: str,
                   seconds: float) -> ToolResult | None:
    """None when the policy lets ``switch`` run for ``seconds`` from ``now()`` (local time) on ``console_id``; else the
    REFUSED result: no usable policy, the switch off, or quiet hours at the start or at the end. No flag file is read."""
    try:
        rules = policy()
    except PolicyError as exc:
        return refused(Reason.POLICY_REFUSED, f"{exc.code}: {exc}")
    if not allows(rules, console_id, switch):
        return refused(Reason.SWITCHED_OFF, f"the policy switch {switch} is off for this console")
    start = now()
    if in_quiet_hours(rules, start) or in_quiet_hours(rules, start + timedelta(seconds=seconds)):
        hours = rules.quiet_hours
        return refused(Reason.QUIET_HOURS, f"the policy's quiet hours are {hours.start:%H:%M} to {hours.end:%H:%M}; nothing was played or recorded")
    return None


def run_name_of(console: Any) -> str | None:
    """The open run folder's base name, or None with no run open."""
    run = getattr(console, "run", None)
    current = run.current() if run is not None else None
    return Path(str(current.folder)).name if current is not None else None


def build_consent_tools(console: Any, *, directory: Any = state_dir) -> list[ToolSpec]:
    """The ``n3ds_sitting_consent`` spec bound to ``console``; ``directory`` returns the state folder."""

    async def n3ds_sitting_consent(what: str) -> ToolResult:
        """Ask Guy, at the guard window, for his yes for this run: what="room_mic" (the Mac's room microphone may record
        sound) or what="stimuli" (the Mac's second screen goes full screen and tones play, for up to 60 s at a time). A yes
        is kept until the run ends; a no, no answer or no guard writes nothing. Needs an open run (n3ds_run_start). Only the
        person's key at the guard window grants it: this tool only asks."""
        if what not in KINDS:
            return refused(Reason.BAD_ARGUMENT, 'what is "room_mic" or "stimuli"')
        run_name = run_name_of(console)
        if run_name is None:
            return refused(Reason.BAD_ARGUMENT, "start a run first (n3ds_run_start)")
        guard = getattr(console, "guard", None)
        if guard is None:
            return refused(Reason.NEEDS_CONFIRM, "this needs a human at the guard window, and there is no guard")
        try:
            answer = await guard.confirm(QUESTIONS[what], TOOL)
        except OSError:
            return refused(Reason.NEEDS_CONFIRM, "this needs a human at the guard window, and the guard did not answer")
        if is_unattended(answer):
            return refused(Reason.NEEDS_HUMAN, f"{NOBODY}; nothing was written")
        if answer.yes is not True and guard_error(answer.reason):  # no one answered: the guard failed, which is not a no
            return refused(Reason.NEEDS_CONFIRM, f"this needs a human at the guard window, and the guard did not answer ({answer.reason})")
        if answer.yes is not True:
            return refused(Reason.ANSWERED_NO, f"the human did not say yes ({answer.reason or 'no answer'}); nothing was written")
        if run_name_of(console) != run_name:  # the question stayed open while the run changed or ended: that yes was for another run
            return refused(Reason.BAD_ARGUMENT, "the run changed or ended while the question was open; nothing was written, start again")
        try:
            write_flag(directory(), KINDS[what], run_name)
        except OSError as exc:
            return refused(Reason.PATH_POLICY, f"the yes could not be saved: {exc.strerror}")
        try:
            console.run.record({"event": "consent", "what": what})  # signed into the run record: the yes leaves a trace after the run
        except (RecordError, OSError) as exc:
            clear_flag(directory(), KINDS[what])  # a yes with no record is no yes
            return failed(Reason.INTERNAL, f"the yes could not be recorded in the run: {exc}")
        return ok(f"yes for {what} during this run", what=what)

    return [ToolSpec(TOOL, n3ds_sitting_consent, Kind.LOCAL, n3ds_sitting_consent.__doc__ or "", read_only=False,
                     reasons=frozenset({Reason.NEEDS_CONFIRM, Reason.ANSWERED_NO, Reason.PATH_POLICY, Reason.NEEDS_HUMAN}))]


__all__ = ["FLAGS", "POLICY_REASONS", "ROOM_MIC_FLAG", "STIMULI_FLAG", "STIMULI_MAX_SECONDS", "build_consent_tools", "clear_flag", "clear_flags",
           "flag_yes", "installed_policy", "policy_refusal"]
