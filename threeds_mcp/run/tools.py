"""``n3ds_run_start`` and ``n3ds_run_end`` (PLAN 3.9).

KIND: ``Kind.SAFETY`` (gate steps 1 and 2 only: registered + fence; no machine lock, no console mutex, no
latch check). Why: they never send to the console, so they must work while the latch is set or the console
is gone (a latched run must still be ended FAIL or UNPROVEN); but they decide what the evidence says, so
a sub-agent must not call them, which is exactly what the fence (step 2) blocks. ``Kind.LOCAL`` would skip
the fence; ``Kind.CONSOLE`` would refuse them at the very moment they are needed.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from threeds_mcp.netfix.api import NetStop
from threeds_mcp.run.results import ResultsContext, write_results
from threeds_mcp.run.transcript import RecordError, RunRefused
from threeds_mcp.screens.consent import clear_flags
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

LOG = logging.getLogger(__name__)
RUN_BUDGET = ToolBudget(10.0, 0.0)  # local disk work only; no lease needed

_REASONS = {
    "bad_label": Reason.BAD_ARGUMENT,
    "bad_verdict": Reason.BAD_ARGUMENT,
    "run_open": Reason.BUSY,
    "run_owned": Reason.LOCK_HELD,
    "recipe_owned": Reason.BUSY,  # n3ds_run_end on a recipe's run: "use n3ds_recipe_end" (PLAN 5.8, review 2 m6)
    "no_run": Reason.BAD_ARGUMENT,
    "latched": Reason.LATCH_SET,
    "latched_earlier": Reason.LATCH_SET,
    "unknown_calls": Reason.BAD_ARGUMENT,
    "unknown_pending": Reason.BAD_ARGUMENT,
    "in_flight": Reason.BUSY,
    "no_calls": Reason.BAD_ARGUMENT,
    "job_failed": Reason.BAD_ARGUMENT,
    "broken": Reason.INTERNAL,
}
GUARD_DOWN = "guard unreachable at run_end"


async def _latch_state(console: Console, local_latch: Callable[[], str | None],
                       status_latch: Callable[[Any], str | None] | None = None) -> tuple[str | None, str]:
    """Return ``(latch, unreachable)``: the live latch, and why it cannot be known (else "")."""
    unreachable = ""
    latch: str | None = None
    try:
        guard = await console.guard.status()
        if not guard.reachable:
            unreachable = GUARD_DOWN
        latch = guard.latch if status_latch is None else status_latch(guard)  # R2-S1: the guard's latch of this console
    except Exception:  # noqa: BLE001 - any failure to ask the guard means its latch is unknown
        unreachable = GUARD_DOWN
    try:
        local = local_latch()
    except Exception:  # noqa: BLE001 - an unreadable local latch is unknown too
        local = None
        unreachable = unreachable or "local latch unreadable at run_end"
    return latch or local, unreachable


def _overrides_left(source: Callable[[], list[str]] | None) -> list[str]:
    """The apps still overridden, or [] (never raises: a run end never fails on a note)."""
    if source is None:
        return []
    try:
        return list(source())
    except Exception as exc:  # noqa: BLE001
        LOG.warning("overrides_left failed: %r", exc)
        return []


def _write_results(folder: str, provider: Callable[[], ResultsContext] | None, verdict: str | None = None) -> bool:
    """Write ``results.json`` into the finished run's folder; False (logged) on any failure, never an error to the caller."""
    try:
        ctx = provider() if provider is not None else ResultsContext()
        write_results(Path(folder), ctx, verdict)
    except Exception as exc:  # noqa: BLE001 - a summary file must never undo a run end
        LOG.warning("results.json not written for %s: %r", folder, exc)
        return False
    return True


def _left(provider: Callable[[], list[str]] | None) -> list[str]:
    """The effects still on, from local state; a failing provider never undoes a run end."""
    try:
        return provider() if provider is not None else []
    except Exception as exc:  # noqa: BLE001 - a note must never undo a run end
        LOG.warning("effects_left not read: %r", exc)
        return []


def build_run_tools(
    console: Console,
    local_latch: Callable[[], str | None],
    results_context: Callable[[], ResultsContext] | None = None,
    overrides_left: Callable[[], list[str]] | None = None,
    effects_left: Callable[[], list[str]] | None = None,
    status_latch: Callable[[Any], str | None] | None = None,
    net_stop: Callable[[str], NetStop | None] | None = None,
) -> list[ToolSpec]:
    """Return the two run tools bound to ``console``.

    ``local_latch`` is REQUIRED (no fail-open default): it reports the server-side latch (the gate's
    ``memory_latch`` or its on-disk records, e.g. ``lambda: gate.memory_latch or gate.peek_latch()``); the guard's
    own latch is read from ``guard.status``. PASS needs a reachable guard and a readable local latch.
    ``console.run`` must be the real ``RunStore`` (``end`` takes the ``latched`` keyword).
    ``results_context`` (optional) supplies what ``results.json`` needs beyond the run folder (K8): build id, route,
    tags, steps and the probe's counters. A run end writes ``results.json`` either way; without a context it carries
    the folder's shots and empty counters.
    ``overrides_left`` (K9b, B-R1) is a sync callable, local state only, naming the apps with an override still on. It sends
    nothing. ``n3ds_run_end`` reports them in its text and data; PASS is not refused for them (the run is already tagged).
    ``effects_left`` (optional, K18) names the effects still on in a caught title, from local state only: the run end
    reports them and sends nothing (a catch's end clears them, K9b B-R1).
    ``net_stop`` (optional, B5) returns the stop of this console's network fixture, or None when none may be up. A run
    opened by hand is ended with it, before the latch is read, so an unconfirmed stop refuses PASS.
    """

    async def n3ds_run_start(session: GateSession, label: str = "run", consoles: list[str] | None = None) -> ToolResult:
        """Open a run folder and its transcript. Refused while another run is open (end it first). With ``consoles`` (two or more
        console ids) it opens one run in each, as a group: every member is checked first (a latched, away or unknown one refuses the
        whole call), the group file is written, the members' locks are taken all or nothing, and the group stays open (and pins
        the locks) until n3ds_run_end closes it."""
        if consoles is not None:  # the dispatcher handles a group before any one console's tool runs; reaching here means it did not
            return refused(Reason.CONSOLE_REQUIRED, "a group run opens through the server's dispatcher, which this server does not have")
        try:
            info = console.run.start(label)
        except RunRefused as exc:
            return refused(_REASONS.get(exc.code, Reason.BAD_ARGUMENT), exc.text)
        except RecordError as exc:
            return failed(Reason.INTERNAL, str(exc))
        return ok(f"run {info.label} started", **dataclasses.asdict(info))

    async def n3ds_run_end(
        session: GateSession, verdict: Literal["PASS", "FAIL", "UNPROVEN"], note: str = "", gid: str | None = None
    ) -> ToolResult:
        """Close the run with PASS, FAIL or UNPROVEN. PASS is refused while the latch is set or was set during the
        run, when the guard is unreachable, while any UNKNOWN call is unresolved (this run or an earlier one; a person
        clears them), while a call is still running, and when the run made no console call. A recipe's run is refused
        (BUSY): only n3ds_recipe_end may close it. ``gid`` names a group run (the one open group when it is omitted): every
        member is closed, refused (member_away) while one is away on a release, and the group's file goes last."""
        if gid is not None:  # the dispatcher closes a group; reaching here means this server has none
            return refused(Reason.BAD_ARGUMENT, "no group run is open")
        left = _overrides_left(overrides_left)
        current = console.run.current() if net_stop is not None else None
        if current is not None and current.owner == "":  # a recipe's run is refused below and ended by its own tool
            stop = net_stop("run end")
            if stop is not None:
                await stop()  # before the latch is read: a stop that is not confirmed latches
        try:
            latched, unreachable = await _latch_state(console, local_latch, status_latch)
            if verdict == "PASS" and unreachable:
                return refused(Reason.GUARD_UNREACHABLE, f"PASS refused: {unreachable}")
            info = console.run.end(verdict, note, latched=latched)  # type: ignore[call-arg]
        except RunRefused as exc:
            return refused(_REASONS.get(exc.code, Reason.BAD_ARGUMENT), exc.text)
        except RecordError as exc:
            return failed(Reason.INTERNAL, str(exc))
        late = net_stop("run end") if net_stop is not None else None
        if late is not None:
            await late()  # a start that overlapped this end may have brought the fixture up after the stop above
        clear_flags()  # K15: the run's yes marks end with it (best effort, a flag names its run)
        wrote = _write_results(info.folder, results_context, info.verdict)
        text = f"run ended {verdict}" + ("" if wrote else "; results.json not written (the run cannot be diffed)")
        notes = [f"{app}: overrides set in this run are still on; n3ds_probe_override_clear clears them" for app in left]
        if notes:
            text += "; " + "; ".join(notes)
        effects = _left(effects_left)
        if effects:
            text += f"; still set: {', '.join(effects)}; n3ds_catch_end clears them"
        extra = {**({"overrides_left": left} if left else {}), **({"effects_left": effects} if effects else {})}
        return ok(text, **dataclasses.asdict(info), **extra)

    return [
        ToolSpec("n3ds_run_start", n3ds_run_start, Kind.SAFETY, n3ds_run_start.__doc__ or "", RUN_BUDGET, inert_ok=True),
        ToolSpec("n3ds_run_end", n3ds_run_end, Kind.SAFETY, n3ds_run_end.__doc__ or "", RUN_BUDGET, inert_ok=True),
    ]
