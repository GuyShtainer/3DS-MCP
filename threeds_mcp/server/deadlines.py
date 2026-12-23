"""Deadlines and lease requirements in ONE table (PLAN 3.8).

The server deadline is how long a tool may run once it holds the console mutex. The guard's
lease must cover ``deadline + 2 s`` before the tool sends its first packet (gate step 6).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

LEASE_MARGIN_S = 2.0
INPUT_MARGIN_S = 2.0
SHOT_GFRAME_DEADLINE_S = 15.0
SHOT_CONFIRM_BASE_S = 15.0
TRANSFER_DEADLINE_S = 30.0
HALT_MARGIN_S = 2.0
WAIT_FOR_MAX_SHOTS = 10
WAIT_FOR_MAX_S = WAIT_FOR_MAX_SHOTS * SHOT_GFRAME_DEADLINE_S
LOCAL_DEADLINE_S = 5.0  # tools that never touch the console
SAVE_COPY_MAX_DEADLINE_S = 1800.0  # a copy that would run longer is REFUSED up front (= the machine lock's idle release)
SAVE_COPY_PER_FILE_S = 10.0  # stat, open and close round trips of one file
LOCK_IDLE_RELEASE_S = 30 * 60.0  # the machine-wide lock auto-releases after this idle time

# The gate's three bounds live here since K7-1 (gate.py imports them back under the same names).
CLEANUP_TIMEOUT_S = 3.0
ABORT_ACK_S = 0.5  # an abort the guard does not acknowledge within this is treated as not delivered (SR-2)
RECORD_BOUND_S = 1.0  # the transcript line of an interrupted call must be written within this, else the server latches

# Recipe pricing (PLAN 10 v4-v6): a step's worst case is its calls' deadlines + the step's overrun + this overhead.
RECIPE_RECORD_BOUND_S = 1.0
RECIPE_HOST_S = 1.0
RECIPE_STEP_OVERHEAD_S = ABORT_ACK_S + 2 * CLEANUP_TIMEOUT_S + RECORD_BOUND_S + RECIPE_HOST_S + 1.0  # 9.5
RECIPE_STEP_MAX_S = 1800.0
RECIPE_FINALLY_MAX_S = 300.0  # Guy, mcp-307 Lessons; lease math phase4 5.4 v6
RECIPE_BOUNDARY_MARGIN_S = 10.0  # v5: one segment is one step (or one timed window); the margin is per boundary
RECIPE_RUN_MAX_S = 3600.0  # the default max_run_s
RECIPE_RUN_MAX_CAP_S = 10800.0
ASK_HUMAN_TIMEOUT_MAX_S = 120.0
ASK_HUMAN_TIMEOUT_DEFAULT_S = 120.0
ASK_HUMAN_REPLY_MARGIN_S = 10.0
CLOSE_ASK_TIMEOUT_S = 60.0  # LF-CLOSE FIX1: the question a refused recipe `close` puts to the person; shorter than ask_human's so a finally close and pull still fit RECIPE_FINALLY_MAX_S
DROPS_LINK_WAIT_S = 120.0
DROPS_LINK_TRY_EVERY_S = 5.0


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


def wait_for_change_budget(timeout_s: float, settle: bool = False, image: str = "none") -> ToolBudget:
    """``wait_for_change`` (Amendment 1, I3): the 150-s cap (``WAIT_FOR_MAX_S``) applies to ``timeout`` and not to the sum.

    The budget is ``timeout``, plus one shot's deadline (15 s) when ``settle`` is on or ``image`` is ``"screen"`` (a change
    or settle shot that starts just before ``timeout`` still ends inside the deadline), plus another 15 s when ``image`` is
    ``"screen"`` (the extra whole-screen capture). With ``settle`` off and ``image`` ``"none"`` or ``"region"`` it is today's
    ``wait_for_budget(timeout)``. So ``timeout = 150`` with ``image="screen"`` is a 180-s budget (a 182-s lease)."""
    if image not in ("none", "region", "screen"):
        raise ValueError(f"unknown wait_for_change image {image!r}")
    base = wait_for_budget(timeout_s)  # the cap is checked on timeout alone
    extra = (SHOT_GFRAME_DEADLINE_S if settle or image == "screen" else 0.0) + (
        SHOT_GFRAME_DEADLINE_S if image == "screen" else 0.0
    )
    return ToolBudget.of(base.deadline_s + extra)


def save_copy_deadline_s(total_bytes: int, cap_bytes: int, file_count: int) -> float:
    """``n3ds_save_copy``: ``floor(total / cap) + 1`` transfers of 30 s each, plus 10 s per file (PLAN 5.6, m11).

    ``floor + 1`` is exact for both shapes: ``ceil(total / cap)`` transfers read the bytes, and a file that is an exact
    multiple of the cap costs one more (empty) transfer to prove its end; it is also the one transfer of an empty copy
    (the process-list reads need time too)."""
    return (max(0, total_bytes) // max(1, cap_bytes) + 1) * TRANSFER_DEADLINE_S + SAVE_COPY_PER_FILE_S * file_count


def save_copy_budget(total_bytes: int, cap_bytes: int, file_count: int) -> ToolBudget:
    """The ``n3ds_save_copy`` row: the deadline above, the lease that plus 2 s."""
    return ToolBudget.of(save_copy_deadline_s(total_bytes, cap_bytes, file_count))


# ---- Phase 3 (PLAN 5, "Deadlines - one formula"): the probe tools. The arithmetic lives next to the protocol it prices
# (``appprobe.service.files_deadline_s`` over ``Timing``; ``appprobe.tools.memory_deadline_s``); these rows are the ONE place the
# tools take their budget from, and ``PROBE_FRAME_TOO_SLOW`` compares the very same number with ``probe_frame_max_s``.
# The imports are deferred: ``appprobe`` imports this module.
def probe_state_budget(cal: Any, service: Any, app: Any, *, reset: bool = False) -> ToolBudget:
    """``n3ds_probe_status`` / ``_counters`` / ``_log``: the ``hello``, a ``state`` of the app's cached log size, and with
    ``reset`` the extra ``reset`` request. An unknown app gets the default log size (the body then REFUSES)."""
    from threeds_mcp.appprobe.request import CMD_STATE  # noqa: PLC0415
    from threeds_mcp.appprobe.service import files_deadline_s  # noqa: PLC0415
    from threeds_mcp.appprobe.transport_files import Timing  # noqa: PLC0415

    log_bytes = service.cached_log_bytes(str(app))
    return ToolBudget.of(files_deadline_s(Timing.of(cal), CMD_STATE, log_bytes=log_bytes, reset=reset))


def probe_frame_budget(cal: Any, service: Any, app: Any) -> ToolBudget:
    """``n3ds_probe_frame``: the ``hello`` and a ``frame`` of the app's capacity (a bottom RGB565 frame is 118 s at the defaults)."""
    from threeds_mcp.appprobe.request import CMD_FRAME  # noqa: PLC0415
    from threeds_mcp.appprobe.service import files_deadline_s, frame_estimate_bytes  # noqa: PLC0415
    from threeds_mcp.appprobe.transport_files import Timing  # noqa: PLC0415

    frame_bytes = frame_estimate_bytes(service.frame_capacity(str(app)))
    return ToolBudget.of(files_deadline_s(Timing.of(cal), CMD_FRAME, frame_bytes=frame_bytes))


def probe_hush_budget(cal: Any) -> ToolBudget:
    """``n3ds_probe_hush``: the ``hello`` and a ``hush`` request."""
    from threeds_mcp.appprobe.request import CMD_HUSH  # noqa: PLC0415
    from threeds_mcp.appprobe.service import files_deadline_s  # noqa: PLC0415
    from threeds_mcp.appprobe.transport_files import Timing  # noqa: PLC0415

    return ToolBudget.of(files_deadline_s(Timing.of(cal), CMD_HUSH))


def probe_command_budget(cal: Any, cmd: int, *, upload_bytes: int = 0, answer_bytes: int = 0) -> ToolBudget:
    """``n3ds_probe_override`` / ``_override_clear`` / ``_script`` / ``_record`` (and the idle sender): the ``hello`` and one
    small request; a ``script`` adds its ``scr-`` file's upload (put and read-back, in whole 30 s transfers)."""
    from threeds_mcp.appprobe.service import files_deadline_s  # noqa: PLC0415
    from threeds_mcp.appprobe.transport_files import Timing  # noqa: PLC0415

    return ToolBudget.of(files_deadline_s(Timing.of(cal), cmd, upload_bytes=upload_bytes, answer_bytes=answer_bytes))


def probe_memory_budget(cal: Any, service: Any, what: str, app: Any) -> ToolBudget:
    """``n3ds_probe_mem``: 10 s + the GDB reads + one boot get (``memory_deadline_s``)."""
    from threeds_mcp.appprobe.tools import memory_deadline_s  # noqa: PLC0415

    return ToolBudget.of(memory_deadline_s(cal, what, service.cached_log_bytes(str(app))))


LOCAL_BUDGET = ToolBudget(LOCAL_DEADLINE_S, 0.0)
CIA_INSPECT_BUDGET = ToolBudget(LOCAL_DEADLINE_S, 0.0)  # n3ds_cia_inspect: LOCAL, 5 s, no lease (PLAN 5.1)
