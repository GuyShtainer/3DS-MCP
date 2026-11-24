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
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Literal

import anyio

from threeds_mcp.run.results import ResultsContext, write_results
from threeds_mcp.run.transcript import RecordError, RunRefused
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
    "no_run": Reason.BAD_ARGUMENT,
    "latched": Reason.LATCH_SET,
    "latched_earlier": Reason.LATCH_SET,
    "unknown_calls": Reason.BAD_ARGUMENT,
    "unknown_pending": Reason.BAD_ARGUMENT,
    "in_flight": Reason.BUSY,
    "no_calls": Reason.BAD_ARGUMENT,
    "broken": Reason.INTERNAL,
}
GUARD_DOWN = "guard unreachable at run_end"


async def _latch_state(console: Console, local_latch: Callable[[], str | None]) -> tuple[str | None, str]:
    """Return ``(latch, unreachable)``: the live latch, and why it cannot be known (else "")."""
    unreachable = ""
    latch: str | None = None
    try:
        guard = await console.guard.status()
        if not guard.reachable:
            unreachable = GUARD_DOWN
        latch = guard.latch
    except Exception:  # noqa: BLE001 - any failure to ask the guard means its latch is unknown
        unreachable = GUARD_DOWN
    try:
        local = local_latch()
    except Exception:  # noqa: BLE001 - an unreadable local latch is unknown too
        local = None
        unreachable = unreachable or "local latch unreadable at run_end"
    return latch or local, unreachable


RUN_HOOK_S = 6.0  # the longest one run-end hook may take (the tool's own budget is 10 s)


async def _run_hook(hook: Callable[[GateSession], Awaitable[str]], session: GateSession) -> str:
    """One run-end hook: its line, or why it did not finish. Never raises (but a cancellation passes)."""
    try:
        with anyio.move_on_after(RUN_HOOK_S) as scope:
            line = await hook(session)
        if scope.cancelled_caught:
            return f"a run-end clear did not finish in {RUN_HOOK_S:g} s: the app may still have overrides on"
        return line
    except Exception as exc:  # noqa: BLE001 - a hook never stops a run from ending
        LOG.warning("run-end hook failed: %r", exc)
        return f"a run-end clear failed ({type(exc).__name__}): the app may still have overrides on"


def _write_results(folder: str, provider: Callable[[], ResultsContext] | None, verdict: str | None = None) -> bool:
    """Write ``results.json`` into the finished run's folder; False (logged) on any failure, never an error to the caller."""
    try:
        ctx = provider() if provider is not None else ResultsContext()
        write_results(Path(folder), ctx, verdict)
    except Exception as exc:  # noqa: BLE001 - a summary file must never undo a run end
        LOG.warning("results.json not written for %s: %r", folder, exc)
        return False
    return True


def build_run_tools(
    console: Console,
    local_latch: Callable[[], str | None],
    results_context: Callable[[], ResultsContext] | None = None,
    run_end_hooks: Sequence[Callable[[GateSession], Awaitable[str]]] = (),
) -> list[ToolSpec]:
    """Return the two run tools bound to ``console``.

    ``local_latch`` is REQUIRED (no fail-open default): it reports the server-side latch (the gate's
    ``memory_latch`` or its on-disk records, e.g. ``lambda: gate.memory_latch or gate.peek_latch()``); the guard's
    own latch is read from ``guard.status``. PASS needs a reachable guard and a readable local latch.
    ``console.run`` must be the real ``RunStore`` (``end`` takes the ``latched`` keyword).
    ``results_context`` (optional) supplies what ``results.json`` needs beyond the run folder (K8): build id, route,
    tags, steps and the probe's counters. A run end writes ``results.json`` either way; without a context it carries
    the folder's shots and empty counters.
    ``run_end_hooks`` (K9b, review B1) run before the run ends, each best effort: an async callable taking the session and
    returning a line for the result ("" for nothing to say). The probe's is the ``override_clear`` of an app this server
    overrode. A hook that raises or runs out of time is reported, never an error: the run still ends.
    """

    async def n3ds_run_start(session: GateSession, label: str = "run") -> ToolResult:
        """Open a run folder and its transcript. Refused while another run is open (end it first)."""
        try:
            info = console.run.start(label)
        except RunRefused as exc:
            return refused(_REASONS.get(exc.code, Reason.BAD_ARGUMENT), exc.text)
        except RecordError as exc:
            return failed(Reason.INTERNAL, str(exc))
        return ok(f"run {info.label} started", **dataclasses.asdict(info))

    async def n3ds_run_end(
        session: GateSession, verdict: Literal["PASS", "FAIL", "UNPROVEN"], note: str = ""
    ) -> ToolResult:
        """Close the run with PASS, FAIL or UNPROVEN. PASS is refused while the latch is set or was set during the
        run, when the guard is unreachable, while any UNKNOWN call is unresolved (this run or an earlier one; a person
        clears them), while a call is still running, and when the run made no console call."""
        notes = [line for line in [await _run_hook(hook, session) for hook in run_end_hooks] if line]
        try:
            latched, unreachable = await _latch_state(console, local_latch)
            if verdict == "PASS" and unreachable:
                return refused(Reason.GUARD_UNREACHABLE, f"PASS refused: {unreachable}")
            info = console.run.end(verdict, note, latched=latched)  # type: ignore[call-arg]
        except RunRefused as exc:
            return refused(_REASONS.get(exc.code, Reason.BAD_ARGUMENT), exc.text)
        except RecordError as exc:
            return failed(Reason.INTERNAL, str(exc))
        wrote = _write_results(info.folder, results_context, info.verdict)
        text = f"run ended {verdict}" + ("" if wrote else "; results.json not written (the run cannot be diffed)")
        if notes:
            text += "; " + "; ".join(notes)
        return ok(text, **dataclasses.asdict(info), **({"run_end_notes": notes} if notes else {}))

    return [
        ToolSpec("n3ds_run_start", n3ds_run_start, Kind.SAFETY, n3ds_run_start.__doc__ or "", RUN_BUDGET, inert_ok=True),
        ToolSpec("n3ds_run_end", n3ds_run_end, Kind.SAFETY, n3ds_run_end.__doc__ or "", RUN_BUDGET, inert_ok=True),
    ]
