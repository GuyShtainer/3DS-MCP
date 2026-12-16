"""The exit code of ``3ds-mcp run`` (B4 plan section 2.4), one pure function, and the batch's stop rule."""

from __future__ import annotations

from collections.abc import Sequence

from threeds_mcp.runcli.codes import Outcome, Verdict


def exit_code(
    outcomes: Sequence[Outcome],
    *,
    allow_unproven: bool,
    fail_on_diff: bool,
    refused_before_run: bool,
    runner_error: bool,
    interrupted: bool,
) -> int:
    """Order when several apply: 3 (UNKNOWN), 6 (runner error), 1 (FAIL, or a difference with ``fail_on_diff``),
    4 (NOT_RUN, or interrupted), 5 (UNPROVEN without ``allow_unproven``), 0. Code 2 (refused before any recipe ran) comes
    after 3 and 6 and only when no outcome was judged; the flag is ignored once something ran. An empty batch is 0."""
    verdicts = {o.verdict for o in outcomes}
    if Verdict.UNKNOWN in verdicts:
        return 3
    if runner_error:
        return 6
    if refused_before_run and not verdicts - {Verdict.NOT_RUN}:
        return 2
    if Verdict.FAIL in verdicts or (fail_on_diff and any(_differs(o) for o in outcomes)):
        return 1
    if Verdict.NOT_RUN in verdicts or interrupted:
        return 4
    if Verdict.UNPROVEN in verdicts and not allow_unproven:
        return 5
    return 0


def stop_after(verdict: Verdict, *, stop_on_fail: bool) -> bool:
    """Whether the batch stops after a recipe ended with ``verdict``: always on UNKNOWN or NOT_RUN (a latch, a lost lease,
    an emulator that is gone), on FAIL only with ``--stop-on-fail``."""
    if verdict in (Verdict.UNKNOWN, Verdict.NOT_RUN):
        return True
    return verdict is Verdict.FAIL and stop_on_fail


def _differs(outcome: Outcome) -> bool:
    """Whether the outcome's diff counts a difference: the sum of its whole-number entries is above 0 (m9)."""
    return sum(v for v in (outcome.diff or {}).values() if isinstance(v, int) and not isinstance(v, bool)) > 0
