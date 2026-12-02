"""``n3ds_sitting_consent``: Guy's yes for a Mac-side stimulus or the room microphone, once per run (KIT-PLAN section 2.K15).

The agent can only cause the question; only Guy's key at the guard window writes a flag file. A flag file sits in the state
folder and holds the base name of the run folder it was given for, so a flag left from another run, or with no run open,
is no yes. ``n3ds_run_end`` clears both flags. Nothing here touches the console or starts a process.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from threeds_mcp.config import state_dir
from threeds_mcp.server.results import Reason, ToolResult, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

ROOM_MIC_FLAG = "room-mic-yes"
STIMULI_FLAG = "stimuli-ok"
FLAGS = (ROOM_MIC_FLAG, STIMULI_FLAG)
STIMULI_MAX_SECONDS = 60.0  # the longest one picture or sound may run; the stimuli tools cap their seconds at this
KINDS = {"room_mic": ROOM_MIC_FLAG, "stimuli": STIMULI_FLAG}
QUESTIONS = {
    "room_mic": "May the Mac's room microphone record sound during this run?",
    "stimuli": f"During this run your Mac's second screen goes full screen for up to {STIMULI_MAX_SECONDS:g} s at a time "
               "and tones play through its speakers. OK?",
}  # fmt: skip
TOOL = "n3ds_sitting_consent"


def flag_yes(directory: Path | None, name: str, run_name: str | None) -> bool:
    """True while the flag file ``name`` in the state folder names the open run (its folder's base name). A flag left from
    another run, an unreadable one, or no open run is no yes."""
    try:
        body = ((directory or state_dir()) / name).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return run_name is not None and body == run_name


def write_flag(directory: Path | None, name: str, run_name: str) -> None:
    """Write the flag file ``name`` (0600) holding ``run_name``; raises OSError when it cannot."""
    folder = directory or state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(run_name)


def clear_flags(directory: Path | None = None) -> list[str]:
    """Remove every flag file (the run's end), best effort: a flag that cannot be removed is skipped. Returns the names
    that were there and are gone."""
    folder = directory or state_dir()
    gone = []
    for name in FLAGS:
        try:
            (folder / name).unlink()
        except FileNotFoundError:
            continue
        except OSError:
            continue  # a stale flag names its run, so it is no yes anyway
        gone.append(name)
    return gone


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
        if answer.yes is not True:
            return refused(Reason.ANSWERED_NO, f"the human did not say yes ({answer.reason or 'no answer'}); nothing was written")
        try:
            write_flag(directory(), KINDS[what], run_name)
        except OSError as exc:
            return refused(Reason.PATH_POLICY, f"the yes could not be saved: {exc.strerror}")
        return ok(f"yes for {what} during this run", what=what)

    return [ToolSpec(TOOL, n3ds_sitting_consent, Kind.LOCAL, n3ds_sitting_consent.__doc__ or "", read_only=False,
                     reasons=frozenset({Reason.NEEDS_CONFIRM, Reason.ANSWERED_NO, Reason.PATH_POLICY}))]


__all__ = ["FLAGS", "ROOM_MIC_FLAG", "STIMULI_FLAG", "STIMULI_MAX_SECONDS", "build_consent_tools", "clear_flags", "flag_yes"]
