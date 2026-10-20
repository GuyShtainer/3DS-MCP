"""Deadlines and lease requirements in ONE table (PLAN 3.8).

The server deadline is how long a tool may run once it holds the console mutex. The guard's
lease must cover ``deadline + 2 s`` before the tool sends its first packet (gate step 6).
"""

from __future__ import annotations

from dataclasses import dataclass

LEASE_MARGIN_S = 2.0
INPUT_MARGIN_S = 2.0
SHOT_GFRAME_DEADLINE_S = 15.0
SHOT_CONFIRM_BASE_S = 15.0
TRANSFER_DEADLINE_S = 30.0
HALT_MARGIN_S = 2.0
WAIT_FOR_MAX_SHOTS = 10
WAIT_FOR_MAX_S = WAIT_FOR_MAX_SHOTS * SHOT_GFRAME_DEADLINE_S
LOCAL_DEADLINE_S = 5.0  # tools that never touch the console
LOCK_IDLE_RELEASE_S = 30 * 60.0  # the machine-wide lock auto-releases after this idle time


@dataclass(frozen=True)
class ToolBudget:
    """A tool's server deadline and the lease the guard must report before it starts."""

    deadline_s: float
    lease_required_s: float

    @classmethod
    def of(cls, deadline_s: float) -> ToolBudget:
        """Build a budget whose lease requirement is ``deadline_s + 2 s``."""
        return cls(deadline_s, deadline_s + LEASE_MARGIN_S)


def input_budget(script_ms: float) -> ToolBudget:
    """Input tools: script length + 2 s; lease the same + 2 s."""
    return ToolBudget.of(script_ms / 1000.0 + INPUT_MARGIN_S)


def screenshot_budget(check: str, confirm_bound_s: float) -> ToolBudget:
    """Screenshot: 15 s with a ``g_frame`` check; 15 s + the confirm bound with a ``confirm`` check."""
    if check == "g_frame":
        return ToolBudget.of(SHOT_GFRAME_DEADLINE_S)
    if check == "confirm":
        return ToolBudget.of(SHOT_CONFIRM_BASE_S + confirm_bound_s)
    if check == "deferred":
        return ToolBudget.of(SHOT_GFRAME_DEADLINE_S)  # Phase 2: no human is asked after an FBI shot
    raise ValueError(f"unknown closed-check provider {check!r}")


def transfer_budget() -> ToolBudget:
    """``get`` / ``put``: 30 s (the size cap is 30 s x the calibrated throughput)."""
    return ToolBudget.of(TRANSFER_DEADLINE_S)


def read_budget(halt_budget_s: float) -> ToolBudget:
    """``read``: halt budget + 2 s."""
    return ToolBudget.of(halt_budget_s + HALT_MARGIN_S)


def wait_for_budget(timeout_s: float) -> ToolBudget:
    """``wait_for``: its own timeout, at most 10 shots x 15 s."""
    if not 0 < timeout_s <= WAIT_FOR_MAX_S:
        raise ValueError(f"wait_for timeout must be in (0, {WAIT_FOR_MAX_S}] s")
    return ToolBudget.of(timeout_s)


LOCAL_BUDGET = ToolBudget(LOCAL_DEADLINE_S, 0.0)
