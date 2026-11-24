"""Tools that exist only on the Rosalina-MCP link: ``n3ds_reboot`` (PLAN 4.8) and the M9 extras ``n3ds_preflight``,
``n3ds_keep_awake``, ``n3ds_quiet`` and ``n3ds_net_release`` (PLAN 9.4).

Gate order is unchanged (PLAN 9.2), so the tool is a CONSOLE tool: it needs the guard's lease like every console tool, and an
UNKNOWN it returns is latched by the gate until a human clears it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

import anyio

from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_HELLO, CAP_PAIRING_OPS, CAP_REBOOT
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.linkrun import default_link_factory
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, ok, refused
from threeds_mcp.server.routing import RouteTable, settled_result
from threeds_mcp.server.spec import Kind, ToolSpec

# Kept back from the gate's time when it is handed to the link as ``budget_s``: one slow connect (connect timeout plus two
# handshake reads), one reply read after the last deadline check, and one poll (review M9 re-check R-S5).
SETTLE_MARGIN_S = link.CONNECT_TIMEOUT_S + 3 * link.IO_TIMEOUT_S + link.POLL_S
# silence before the loss, the reconnect, the resend's silence, a margin, and the settle margin above
TIMER_BUDGET = ToolBudget.of(2 * link.LOST_S + link.RECONNECT_S + 15.0 + SETTLE_MARGIN_S)
# the command, up to 120 s for the link to return, STATUS reads, and the settle margin (a slow first connect must not cut the window)
REBOOT_BUDGET = ToolBudget.of(link.RECONNECT_REBOOT_S + 45.0 + SETTLE_MARGIN_S)
NET_RELEASE_BUDGET_CAP_S = 1800.0  # the guard lease must cover the budget; the link stops settling at the budget (UNKNOWN no_reconnect_in_budget), because the gate cannot cut a worker thread
PREFLIGHT_BUDGET = ToolBudget.of(30.0)
PREFLIGHT_MIN_BATTERY_PCT = 30
PREFLIGHT_MIN_SD_FREE = 256 * 1024 * 1024
STATE_INERT = 1 << 1  # STATUS state flags (PROTOCOL.md, HELLO_R): bit 1 inert, bit 2 paused after a failed start
STATE_PAUSED = 1 << 2
LinkFactory = Callable[[link.LinkTarget], link.Link]


_default_factory = default_link_factory  # the neutral step is wired in (PLAN 4.3: before NET_RELEASE and REBOOT)


def _net_release_budget(arguments: Mapping[str, Any]) -> ToolBudget:
    """The console is away for the minutes asked, and a lost reply is settled up to a minute after that."""
    try:
        minutes = min(max(int(arguments.get("minutes", 0)), 0), 60)
    except (TypeError, ValueError):
        minutes = 0
    return ToolBudget.of(min(minutes * 60.0 + 60.0 + 45.0, NET_RELEASE_BUDGET_CAP_S))


def preflight_problems(status: frames.Status) -> list[str]:
    """The reasons a long run should not start, from one STATUS (PLAN 9.4): an empty list is a go. A reading the console did
    not send or could not read counts as a problem: a go needs the evidence."""
    problems: list[str] = []
    if status.state_flags & STATE_INERT:
        problems.append("link_inert: the fork reports that it is inert")
    if status.state_flags & STATE_PAUSED:
        problems.append("link_paused: the fork paused after a failed start")
    if "battery_pct" not in status.carried:
        problems.append("battery_not_reported: this fork build does not report battery yet")
    elif "battery_pct" in status.unread:
        problems.append("battery_unreadable: battery not read (this build may not read it yet)")
    elif status.battery_pct is not None and status.battery_pct < PREFLIGHT_MIN_BATTERY_PCT:
        if "charging" not in status.carried:
            problems.append(f"charging_not_reported: battery {status.battery_pct} % and this fork build does not report charging yet")
        elif "charging" in status.unread:
            problems.append(f"battery_unreadable: battery {status.battery_pct} % and the charging state not read (this build may not read it yet)")
        elif status.charging is False:
            problems.append(f"battery_low: {status.battery_pct} % and not charging (needs {PREFLIGHT_MIN_BATTERY_PCT} % or charging)")
    if "sd_free" not in status.carried:
        problems.append("sd_not_reported: this fork build does not report the SD card's free space yet")
    elif "sd_free" in status.unread:
        problems.append("sd_unreadable: the SD card's free space could not be read")
    elif status.sd_free is not None and status.sd_free < PREFLIGHT_MIN_SD_FREE:
        problems.append(f"sd_low: {status.sd_free // (1024 * 1024)} MB free (needs {PREFLIGHT_MIN_SD_FREE // (1024 * 1024)} MB)")
    if status.free_system < status.floor:
        problems.append(f"system_low: {status.free_system} bytes of system memory free, under the floor of {status.floor}")
    if status.call_seconds > link.STALL_S:
        problems.append(f"call_stalled: one SD or AM call has run for {status.call_seconds} s")
    for name in status.anomalies:  # R-S4: a value outside its range is a no-go that names the field, never a dropped link
        problems.append(f"{name}: the console sent a value outside the protocol's range")
    return problems


def build_link_tools(
    routes: RouteTable,
    *,
    link_target: Callable[[], Any] | None = None,
    link_factory: LinkFactory | None = None,
    catch_client: Callable[[], Any] = lambda: None,
) -> list[ToolSpec]:
    """The link-only tool specs. ``link_target`` returns a ``LinkTarget`` or None (default: the config folder's);
    ``link_factory`` builds the ``Link`` (a test passes one with a fast clock)."""
    factory = link_factory or _default_factory

    async def n3ds_reboot(session: GateSession, force: bool = False) -> ToolResult:
        """Restart the console through the Rosalina-MCP link (link only). OK only after the console is back and its boot
        count is one higher; no return within 120 s is UNKNOWN and latches. While an application runs the console refuses
        (FAILED, code running_title) because the application loses its unsaved state: set force=true only when the user
        has said that is fine. Refused with BUSY during a file or install job, always.
        The link's budget is the gate's time left in REAL seconds (less the margin and the thread-start delay), but the link
        counts it in its own clock's seconds; the two agree at scale 1. Tests run a fast clock (budget 165 clock seconds is
        about 0.83 s real, the gate allows 199 s), so no test makes the gate cut a link tool.
        """
        if (held := catch_guard(catch_client())) is not None:  # R1.7: a live catch holds the debugger
            return held
        decision = await routes.resolve("auto", bit=CAP_REBOOT, link_only=True, tool="n3ds_reboot")
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")

        t0 = time.monotonic()
        budget_s = max(session.time_left_s() - SETTLE_MARGIN_S, 0.0)  # read here: the worker thread cannot be cut

        def run() -> link.Settled:
            with factory(target) as lk:
                settled = lk.reboot(force, max(budget_s - (time.monotonic() - t0), 0.0))
                routes.note_status(lk.last_status)
                return settled

        settled = await anyio.to_thread.run_sync(run)
        result = settled_result(settled, "reboot", route="link")
        if settled.kind in (link.ResultKind.OK, link.ResultKind.UNKNOWN) or settled.code in _LOST_CODES:
            routes.mark_lost("the console was told to restart")  # the next call looks for the fork again
        if result.cls is ResultClass.FAILED and settled.code == "running_title":
            result = ToolResult(result.cls, result.reason,
                                f"{result.text}; an application is running and would lose its unsaved state. Call again with "
                                "force=true only if the user agrees.", result.data, result.latch)
        return result

    _LOST_CODES = {"link_lost", "unreachable", "not_paired", "inert", "bad_key"}  # FAILED codes of a connection that never opened, went silent, or was closed by the console (N1)

    async def _link_command(session: GateSession, tool: str, bit: int, what: str, call: Callable[[link.Link, float], link.Settled], *,
                            lost_after: bool = False) -> ToolResult:
        """Route, open the link, run ``call`` and class the result by PLAN 9.3. ``lost_after``: the console is unreachable
        afterwards on purpose, so the next call detects again.
        The link's budget is the gate's time left in REAL seconds (less the margin and the thread-start delay), but the link
        counts it in its own clock's seconds; the two agree at scale 1. Tests run a fast clock (budget 165 clock seconds is
        about 0.83 s real, the gate allows 199 s), so no test makes the gate cut a link tool.
        """
        decision = await routes.resolve("auto", bit=bit, link_only=True, tool=tool)
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")

        t0 = time.monotonic()
        budget_s = max(session.time_left_s() - SETTLE_MARGIN_S, 0.0)  # read here: the worker thread cannot be cut

        def run() -> link.Settled:
            with factory(target) as lk:
                settled = call(lk, max(budget_s - (time.monotonic() - t0), 0.0))
                routes.note_status(lk.last_status)
                return settled

        settled = await anyio.to_thread.run_sync(run)
        if lost_after and settled.kind is not link.ResultKind.REFUSED:
            routes.mark_lost(f"{what}: the console may be unreachable")
        elif settled.kind is link.ResultKind.UNKNOWN or settled.code in _LOST_CODES:
            routes.mark_lost(f"{what}: the connection was lost")  # PLAN 9.2: detect again after every lost connection
        return settled_result(settled, what, route="link")

    async def n3ds_preflight(session: GateSession) -> ToolResult:
        """Say go or no-go for a long run (link only, read-only on the console): battery at least 30 % or charging, SD
        free at least 256 MB, the link healthy (not inert or paused, system memory over the floor, no stalled call), and no latched UNKNOWN (a latch makes the gate refuse every console tool
        before this one runs, so reaching here proves it is clear). OK means go. REFUSED no_go lists what failed; a reading
        the console cannot give counts as a failure, since a go needs evidence."""
        decision = await routes.resolve("auto", bit=CAP_HELLO, link_only=True, tool="n3ds_preflight")
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")

        def run() -> link.Settled:
            with factory(target) as lk:
                settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
                routes.note_status(lk.last_status)
                return settled

        settled = await anyio.to_thread.run_sync(run)
        if settled.kind is not link.ResultKind.OK:
            return settled_result(settled, "preflight", route="link")
        status = settled.value
        problems = preflight_problems(status)
        # "latched" is a constant False: the gate refuses every console tool while a latch is set (gate.py _check_status), so
        # this body never runs under one.
        readings = {"battery_pct": status.battery_pct, "charging": status.charging, "sd_free": status.sd_free,
                    "latched": False, "route": "link"}  # fmt: skip
        if problems:
            return ToolResult(ResultClass.REFUSED, Reason.NO_GO, "preflight: no-go: " + "; ".join(problems), readings)
        return ok("preflight: go", **readings)

    async def n3ds_keep_awake(session: GateSession, on: bool = True, minutes: int = 30) -> ToolResult:
        """Keep the console from sleeping for ``minutes`` (1 to 30 per call; call again to renew), or end it with on=false
        (link only). A lost reply is answered once more; if that is lost too the result is UNKNOWN and latches."""
        if not on:
            minutes = 0
        elif not 1 <= minutes <= frames.KEEP_AWAKE_MAX_MIN:
            return refused(Reason.BAD_ARGUMENT, "minutes are 1 to 30 (on=false ends it)")
        what = "keep awake off" if minutes == 0 else f"keep awake {minutes} min"
        return await _link_command(session, "n3ds_keep_awake", CAP_PAIRING_OPS, what, lambda lk, b: lk.keep_awake(minutes, b))

    async def n3ds_quiet(session: GateSession, seconds: int = 60) -> ToolResult:
        """Put the link in quiet mode for ``seconds`` (0 ends it, at most 3600): the stream stops and bulk jobs pause, so a
        timing-sensitive test is not disturbed (link only). A lost reply is answered once more; if that is lost too the
        result is UNKNOWN and latches."""
        if not 0 <= seconds <= frames.QUIET_MAX_MS // 1000:
            return refused(Reason.BAD_ARGUMENT, "seconds are 0 to 3600 (0 ends quiet mode)")
        if seconds > 0 and (held := catch_guard(catch_client())) is not None:  # R1.7: a live catch holds the debugger; ending quiet is always allowed
            return held
        what = "quiet off" if seconds == 0 else f"quiet {seconds} s"
        return await _link_command(session, "n3ds_quiet", CAP_PAIRING_OPS, what, lambda lk, b: lk.quiet(seconds * 1000, b))

    async def n3ds_net_release(session: GateSession, minutes: int) -> ToolResult:
        """Let go of the network for ``minutes`` (1 to 60) so local wireless (Download Play, StreetPass, a UDS app) can run;
        the link starts again by itself afterwards (link only). The console cannot be reached meanwhile: OK means the
        console agreed, and every later link call finds the fork again when the time is up. A lost reply is settled only if
        the console answers after the time; no answer within the minutes plus 60 s is UNKNOWN and latches."""
        if (held := catch_guard(catch_client())) is not None:  # R1.7: a live catch holds the debugger
            return held
        if not 1 <= minutes <= 60:
            return refused(Reason.BAD_ARGUMENT, "minutes are 1 to 60")
        return await _link_command(session, "n3ds_net_release", CAP_PAIRING_OPS, f"net release {minutes} min",
                                   lambda lk, b: lk.net_release(minutes, b), lost_after=True)

    return [
        ToolSpec("n3ds_reboot", n3ds_reboot, Kind.CONSOLE, n3ds_reboot.__doc__ or "", REBOOT_BUDGET),
        ToolSpec("n3ds_preflight", n3ds_preflight, Kind.CONSOLE, n3ds_preflight.__doc__ or "", PREFLIGHT_BUDGET),
        ToolSpec("n3ds_keep_awake", n3ds_keep_awake, Kind.CONSOLE, n3ds_keep_awake.__doc__ or "", TIMER_BUDGET),
        ToolSpec("n3ds_quiet", n3ds_quiet, Kind.CONSOLE, n3ds_quiet.__doc__ or "", TIMER_BUDGET),
        ToolSpec("n3ds_net_release", n3ds_net_release, Kind.CONSOLE, n3ds_net_release.__doc__ or "", _net_release_budget),
    ]
