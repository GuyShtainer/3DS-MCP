"""Tools that exist only on the Rosalina-MCP link: ``n3ds_reboot`` (PLAN 4.8) and the M9 extras ``n3ds_preflight``,
``n3ds_keep_awake``, ``n3ds_quiet`` and ``n3ds_net_release`` (PLAN 9.4).

Gate order is unchanged (PLAN 9.2), so the tool is a CONSOLE tool: it needs the guard's lease like every console tool, and an
UNKNOWN it returns is latched by the gate until a human clears it.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import time
from datetime import datetime, timedelta
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_APP_FRONT, CAP_CLOCK_SET, CAP_HELLO, CAP_PAIRING_OPS, CAP_POWER_OFF, CAP_RADIO_OFF, CAP_REBOOT
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server import groupfiles, moduleupdate, poweroff, radiorecord, radioreport
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.linkarm import ARM_STEP_S
from threeds_mcp.server.linkrun import default_link_factory
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.routing import RouteTable, settled_result
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.config import ONE_CONSOLE_ID, state_dir
from threeds_mcp.unattended import freeze
from threeds_mcp.unattended import positions as pos

# Kept back from the gate's time when it is handed to the link as ``budget_s``: one slow connect (connect timeout plus two
# handshake reads), one reply read after the last deadline check, and one poll (review M9 re-check R-S5).
SETTLE_MARGIN_S = link.CONNECT_TIMEOUT_S + 3 * link.IO_TIMEOUT_S + link.POLL_S
# silence before the loss, the reconnect, the resend's silence, a margin, and the settle margin above
TIMER_BUDGET = ToolBudget.of(2 * link.LOST_S + link.RECONNECT_S + 15.0 + SETTLE_MARGIN_S)
# the command, up to 120 s for the link to return, STATUS reads, and the settle margin (a slow first connect must not cut the window)
REBOOT_BUDGET = ToolBudget.of(link.RECONNECT_REBOOT_S + 45.0 + SETTLE_MARGIN_S)
# 20 s of checks, the first question, the listening, the second question, and a margin (POWER-OFF-PLAN 4)
POWER_BUDGET = ToolBudget.of(345.0)
# the restart as for REBOOT, then the wait for HOME to open the title
APP_FRONT_BUDGET = ToolBudget.of(link.RECONNECT_REBOOT_S + link.FRONT_WAIT_S + 45.0 + SETTLE_MARGIN_S)
NET_RELEASE_BUDGET_CAP_S = 1800.0  # the guard lease must cover the budget; the link stops settling at the budget (UNKNOWN no_reconnect_in_budget), because the gate cannot cut a worker thread
# RADIO_OFF (WIRELESS-OFF.md 26.4). The re-arm is one ``Link.arm`` per bit, each given at most ``ARM_STEP_S`` (the time the gate's own
# arming step gives one link call, and ``Link.arm`` never runs past the ``budget_s`` it is handed), so two bits need up to twice that
# (one ``Link.arm`` can take ``LOST_S`` plus the settle, so a re-arm may report ``no_budget`` sooner than these words suggest, N8).
RETURN_WINDOW_S = link.RADIO_RETURN_WINDOW_S
REARM_ALLOWANCE_S = 2 * ARM_STEP_S
WIRELESS_OFF_BUDGET_CAP_S = NET_RELEASE_BUDGET_CAP_S
WAIT_MAX_S = 1500  # the longest wait=true off the description promises; the cap allows more (1,560), so this is the one in force
WAIT_LONGEST_S = min(WAIT_MAX_S, int((WIRELESS_OFF_BUDGET_CAP_S - RETURN_WINDOW_S - REARM_ALLOWANCE_S - SETTLE_MARGIN_S) // 10 * 10))
PREFLIGHT_BUDGET = ToolBudget.of(30.0)
PREFLIGHT_MIN_BATTERY_PCT = 30
PREFLIGHT_MIN_SD_FREE = 256 * 1024 * 1024
STATE_INERT = 1 << 1  # STATUS state flags (PROTOCOL.md, HELLO_R): bit 1 inert, bit 2 paused after a failed start
STATE_PAUSED = 1 << 2
LinkFactory = Callable[[link.LinkTarget], link.Link]


class _NoRecord(Exception):
    """The power off record could not be written: nothing is sent."""


_default_factory = default_link_factory  # the neutral step is wired in (PLAN 4.3: before NET_RELEASE and REBOOT)


#: ``n3ds_group release`` (MULTI-CONSOLE 3.1, R2-B2) runs this tool body with a send bound B and its group id set here: the link then waits at most B
#: for the reply (never the reconnect settle), the budget is B plus the link's margin, and the release record carries the gid. Unset: as always.
RELEASE_GROUP: contextvars.ContextVar[tuple[float, str] | None] = contextvars.ContextVar("threeds_mcp_release_group", default=None)

_EPOCH_2000_S = 946_684_800  # 2000-01-01 00:00 UTC in Unix seconds


#: console ERR codes CLOCK_SET gives before it touches the clock (``io`` is not one: a set may be half done)
_CLOCK_UNTOUCHED = frozenset({"running_title", "perm_off", "busy", "too_big", "unsupported", "bad_frame"})


def mac_local_ms() -> int:
    """Now as this Mac's local time in ms since 2000-01-01, the console's way of counting. The zone (summer time included) is
    the Mac's own at this moment. Unix time has no leap seconds, so neither has this."""
    now = time.time()
    offset = datetime.fromtimestamp(now).astimezone().utcoffset() or timedelta()
    return int((now - _EPOCH_2000_S + offset.total_seconds()) * 1000)


def _clock_text(ms: int | None) -> str:
    return "not read" if ms is None else (datetime(2000, 1, 1) + timedelta(milliseconds=ms)).strftime("%Y-%m-%d %H:%M:%S")


def _clock_facts(value: object) -> str:
    sent, old, new, rtc = value  # type: ignore[misc]
    return f"old {_clock_text(old)}, sent {_clock_text(sent)}, read back {_clock_text(new)}, hardware clock {_clock_text(rtc)}"


def _net_release_budget(arguments: Mapping[str, Any]) -> ToolBudget:
    """The console is away for the minutes asked, and a lost reply is settled up to a minute after that. Inside a group release: B plus the margin."""
    if (bound := RELEASE_GROUP.get()) is not None:
        return ToolBudget.of(bound[0] + SETTLE_MARGIN_S + 5.0)
    try:
        minutes = min(max(int(arguments.get("minutes", 0)), 0), 60)
    except (TypeError, ValueError):
        minutes = 0
    return ToolBudget.of(min(minutes * 60.0 + 60.0 + 45.0, NET_RELEASE_BUDGET_CAP_S))


def _wireless_off_budget(arguments: Mapping[str, Any]) -> ToolBudget:
    """wait=true: the off, the return window, the re-arm and the settle margin, at most 30 minutes; wait=false: a timer command's."""
    try:
        seconds = min(max(int(arguments.get("seconds", 60)), 0), frames.RADIO_OFF_MAX_S)
    except (TypeError, ValueError):
        seconds = 0
    if arguments.get("wait", True) is False:
        return TIMER_BUDGET
    return ToolBudget.of(min(seconds + RETURN_WINDOW_S + REARM_ALLOWANCE_S + SETTLE_MARGIN_S, WIRELESS_OFF_BUDGET_CAP_S))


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
    if status.free_system == frames.MEMORY_UNREAD:
        problems.append("system_unread: free system memory not read yet (the module reads it some seconds after its start, never during a job)")
    elif status.free_system < status.floor:
        problems.append(f"system_low: {status.free_system} bytes of system memory free, under the floor of {status.floor}")
    if status.call_seconds > link.STALL_S:
        problems.append(f"call_stalled: one SD or AM call has run for {status.call_seconds} s")
    for name in status.anomalies:  # R-S4: a value outside its range is a no-go that names the field, never a dropped link
        problems.append(f"{name}: the console sent a value outside the protocol's range")
    return problems


def arm_word(value: int | None) -> str:
    """One arm byte of a STATUS in words; None (not carried, not read or out of range) is never "off"."""
    return {0: "off", 1: "on (by hand)", 2: "on (by the link)"}.get(value, "not reported")


def caught_refusal(held: ToolResult, ending: str) -> ToolResult:
    """The refusal a tool that would reboot gives while a catch run is open (``held`` is ``catch_guard``'s answer, never None).
    A stopped app only ever gets the exits (the fix line of its reason) and the power-button warning: a reboot or HOME close under a stopped debugger froze the
    console (sitting 8u). A running one is told how to end the catch first (``ending``: what the caller can do)."""
    if held.reason is Reason.CATCH_STOPPED:
        return refused(Reason.CATCH_STOPPED, "the caught app is stopped. Never use Rosalina's Reboot or HOME close while the app is stopped; "
                       "if all else fails, hold the power button, then clear the latch.")  # the fix line adds the per-kind exits
    return refused(held.reason or Reason.CATCH_LIVE, f"{held.text}, or {ending}")


# The reason of each refusal of an update's checks; any other code is ``NO_GO``.
_UPDATE_REASONS = {"battery": Reason.BATTERY_LOW, "latched": Reason.LATCH_SET, "bad_digits": Reason.BAD_ARGUMENT,
                   "not_paired": Reason.LINK_NOT_PAIRED, "unreachable": Reason.LINK_UNREACHABLE}


def build_link_tools(
    routes: RouteTable,
    *,
    link_target: Callable[[], Any] | None = None,
    link_factory: LinkFactory | None = None,
    catch_client: Callable[[], Any] = lambda: None,
    radio_directory: Callable[[], Path] | None = None,
    end_catch: Callable[[GateSession], Awaitable[ToolResult]] | None = None,
    end_catch_budget_s: Callable[[], float] = lambda: 0.0,
    release: Any = None,
    jobs: TreeJobs | None = None,
    rules: Callable[[], Any] = lambda: None,
    console_id: str = ONE_CONSOLE_ID,
    power: poweroff.PowerWatch | None = None,
) -> list[ToolSpec]:
    """The link-only tool specs. ``link_target`` returns a ``LinkTarget`` or None (default: the config folder's);
    ``link_factory`` builds the ``Link`` (a test passes one with a fast clock). ``end_catch`` is the checked catch end
    (``gdb.tools.end_catch_forced``) that ``n3ds_reboot force=true`` runs on a running catch before the reboot, and
    ``end_catch_budget_s`` the time it needs; without ``end_catch`` a live catch always refuses. ``jobs`` holds the job of a
    module update; without it none starts. ``rules`` returns the installed signed rules (or None) of the console ``console_id``."""
    factory = link_factory or _default_factory
    watch = power or poweroff.build_power_watch(console_id, radio_directory or state_dir, routes, target=link_target, factory=factory)

    def settle_restart_note(status: frames.Status) -> None:
        with contextlib.suppress(OSError):  # a note is never worth a failed call
            freeze.settle_note((radio_directory or state_dir)(), getattr(status, "boot_count", None), time.time())

    routes.add_status_hook(settle_restart_note)

    async def n3ds_reboot(session: GateSession, force: bool = False) -> ToolResult:
        """Restart the console through the Rosalina-MCP link (link only). OK only after the console is back and its boot
        count is one higher; no return within 120 s is UNKNOWN and latches. While an application runs the console refuses
        (FAILED, code running_title) because the application loses its unsaved state: set force=true only when the user
        has said that is fine. force=true is two consents: the running application may lose its unsaved state, and a running catch
        run is ended first (a checked detach; the reboot is sent only when it is confirmed, else UNKNOWN and no reboot). A catch
        whose app is stopped is always refused: use its exits, never the reboot. A hung app is not rebooted: n3ds_catch_end, then hold the power button (force=true reaches a caught app that only looks running). Refused with BUSY during a file or install job, always.
        The link's budget is the gate's time left in REAL seconds (less the margin and the thread-start delay), but the link
        counts it in its own clock's seconds; the two agree at scale 1. Tests run a fast clock (budget 165 clock seconds is
        about 0.83 s real, the gate allows 199 s), so no test makes the gate cut a link tool.
        """
        held = catch_guard(catch_client())
        if held is not None and (not force or held.reason is not Reason.CATCH_LIVE or end_catch is None):  # R1.7: a live catch holds the debugger
            return caught_refusal(held, "pass force=true to end the running catch first")
        decision = await routes.resolve("auto", bit=CAP_REBOOT, link_only=True, tool="n3ds_reboot")  # C1-E 2: the checks that send nothing run
        if decision.refusal is not None:  # before the catch end, so a refusal never follows a D that went out
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
        caught_note = ""
        if held is not None:
            assert end_catch is not None
            ended = await end_catch(session)  # Q2: force covers the catch end; an unconfirmed D raises Unknown (latched), no reboot follows
            if ended.cls is not ResultClass.OK:
                return ended
            if (still := catch_guard(catch_client())) is not None:  # the end state is checked, never assumed
                return caught_refusal(still, "end it with n3ds_catch_end")
            caught_note = f"{ended.text}; "

        t0 = time.monotonic()
        budget_s = max(session.time_left_s() - SETTLE_MARGIN_S, 0.0)  # read here: the worker thread cannot be cut

        directory = (radio_directory or state_dir)()

        def run() -> link.Settled:
            with factory(target) as lk:
                with contextlib.suppress(OSError):  # no note: the restart still goes, the caller here sees its result
                    freeze.write_note(directory, freeze.RestartNote(time.time(), routes.last_boot_count))
                settled = lk.reboot(force, max(budget_s - (time.monotonic() - t0), 0.0))
                if settled.kind is not link.ResultKind.UNKNOWN:  # it restarted, or nothing did
                    with contextlib.suppress(OSError):
                        freeze.drop_note(directory)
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
        if caught_note:  # every class of result says the catch was ended first
            result = ToolResult(result.cls, result.reason, caught_note + result.text, result.data, result.latch)
        return result

    async def power_local() -> ToolResult | None:
        """What refuses a power off without asking the console: run before the question and again after it (POWER-OFF-PLAN 4)."""
        held = catch_guard(catch_client())  # no force road: the tool never ends a catch
        if held is not None:
            return caught_refusal(held, "end it with n3ds_catch_end first")
        if groupfiles.groups_of(console_id):
            return refused(Reason.GROUP_OPEN, "end the group with n3ds_run_end first")
        if jobs is not None and jobs.running() is not None:
            return refused(Reason.BUSY, "a file or install job of this server is running")
        decision = await routes.resolve("auto", bit=CAP_POWER_OFF, link_only=True, tool="n3ds_power_off")
        if decision.refusal is not None:
            if decision.refusal.reason is Reason.LINK_UNSUPPORTED:
                return refused(Reason.LINK_UNSUPPORTED, link.NO_POWER_OFF)
            return decision.refusal
        if (link_target or link.default_link_target)() is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
        return None

    async def power_before_ask(session: GateSession) -> ToolResult | None:
        if (no := await power_local()) is not None:
            return no
        state = session.call_switches
        if (state is None or not state.active) and await session.is_unattended():
            return refused(Reason.NEEDS_HUMAN, "nobody can be asked: there is no switches file")
        target = (link_target or link.default_link_target)()

        def look() -> link.Settled:
            with factory(target) as lk:
                lk.set_limit(lk.clock.now() + poweroff.PROBE_BUDGET_S)
                settled = lk.read_only(frames.ROLE_CONTROL, lambda client: (client.status_info(), client.hello))
                routes.note_status(lk.last_status)
                return settled

        settled = await anyio.to_thread.run_sync(look)
        if settled.kind is not link.ResultKind.OK:
            return settled_result(settled, "power off", route="link")
        status, hello = settled.value
        if not link.can_power_off(hello):  # the live HELLO, not the cached look: no card for a module that lacks it
            return refused(Reason.LINK_UNSUPPORTED, link.NO_POWER_OFF)
        return poweroff.cannot(status)

    async def n3ds_power_off(session: GateSession) -> ToolResult:
        """Switch the console fully off (Rosalina-MCP link only). Only a person at the console can switch it on again, so the user is asked first,
        each time, unless they approved it beforehand (its switch is On), and asked again afterwards whether it is really off. Refused while an app is open, during a file or install job, a stream, a
        running catch, an open group or a module update on trial; it never closes an app. OK only when a person saw it off. No answer is
        UNKNOWN and latches: from the Mac, off, asleep and out of Wi-Fi look the same. To restart a console use n3ds_reboot.
        """
        if (no := await power_local()) is not None:
            return no
        state = session.call_switches
        if state is not None and state.active:
            # a yes of this call, or the switch still On now: the owner's yes given beforehand
            if not state.taken and pos.level(pos.load(), state.policy, console_id, "power_off", state.unattended) != pos.ON \
                    or "power_off" not in state.covered:
                return refused(Reason.NEEDS_HUMAN, "no yes was given for this power off")
        elif await session.is_unattended():
            return refused(Reason.NEEDS_HUMAN, "nobody can be asked: there is no switches file")
        else:
            answer = await session.console.guard.confirm(
                f"Switch console {console_id} fully off? Only you can switch it on again. After your yes it can go off at any time "
                "in the next hour.", "n3ds_power_off", timeout_s=poweroff.ASK_OFF_S)  # fmt: skip
            if answer.yes is not True:
                no_one = answer.reason in ("", "no") or answer.reason.startswith("key ")
                return refused(Reason.NEEDS_HUMAN, "the person said no" if no_one else f"no yes from a person ({answer.reason})")
        target = (link_target or link.default_link_target)()
        sent_at: list[float] = []  # set once the frame may go out
        written: list[str] = []  # the op id of the record this call wrote

        def prepare(op_id: bytes, boot_count: int) -> None:
            try:
                watch.write(op_id.hex(), boot_count, poweroff.SENDING, time.time())
            except OSError as exc:
                raise _NoRecord(type(exc).__name__) from exc
            written.append(op_id.hex())

        def before_send() -> None:
            now = time.time()
            session.mark_effect_pending(poweroff.sent_line(console_id, now), Reason.LINK_UNSETTLED)
            sent_at.append(now)

        budget_s = max(session.time_left_s() - SETTLE_MARGIN_S - poweroff.ASK_OFF_S, 0.0)
        t0 = time.monotonic()

        def run() -> tuple[object, link.PowerHeard | None]:
            with factory(target) as lk:
                out = lk.power_off(poweroff.cannot, prepare, before_send, max(budget_s - (time.monotonic() - t0), 0.0))
                heard = None
                if isinstance(out, link.PowerSent):
                    heard = lk.power_listen(out, min(link.POWER_LISTEN_S, max(budget_s - (time.monotonic() - t0), 0.0)))
                routes.note_status(lk.last_status)
                return out, heard

        try:
            out, heard = await anyio.to_thread.run_sync(run)
            if heard is None:  # nothing was done: not sent, or the module said no
                session.clear_effect_pending()
                if written:
                    watch.end()
                if isinstance(out, ToolResult):
                    return out
                assert isinstance(out, link.Settled)
                return _power_result(settled_result(out, "power off", route="link"), out.code)
            assert isinstance(out, link.PowerSent)
            routes.mark_lost("the console was told to switch off")
            line = poweroff.sent_line(console_id, sent_at[0])
            if heard.heard:  # it answers: nobody is asked
                session.clear_effect_pending()
                watch.end()
                if heard.status is not None and heard.status.boot_count != out.boot_count:
                    return unknown(Reason.LINK_UNSETTLED, f"{line}; it answers with a newer boot count: it restarted, or its link did", code="came_back")
                if heard.op_state in (frames.OpState.NOT_SEEN, frames.OpState.CANCELLED, frames.OpState.DONE_ERROR):
                    code = "not_received" if heard.op_state is frames.OpState.NOT_SEEN else "cancelled"
                    if heard.op_state is frames.OpState.DONE_ERROR:
                        code = frames.error_name(heard.op_code).lower()
                    return _power_result(failed(Reason.LINK_ERROR, f"Not switched off: the console did not do it ({code}). The console is still on.",
                                                code=code), code, listened=True)  # fmt: skip
                return unknown(Reason.LINK_UNSETTLED, f"{line}; {console_id} still answers", code="still_on")
            said = await poweroff.ask_off(session, console_id, out.op_id.hex())  # the effect stays pending until the answer is in
            session.clear_effect_pending()
            if said == "yes":
                watch.mark(poweroff.SEEN)
                return ok(f"{console_id} is off: a person saw it. A person must switch it on again.", code="person_saw_off")
            watch.mark(poweroff.SENT)
            if said == "no":
                return unknown(Reason.LINK_UNSETTLED, f"{line}; the person says it is still on, or cannot tell", code="person_says_on")
            return unknown(Reason.LINK_UNSETTLED, f"{line}; nobody answered the second question", code="off_unproven")
        except _NoRecord as exc:
            return refused(Reason.STATE_DIR_UNUSABLE, f"the power off record could not be written ({exc}); nothing was sent")
        except BaseException:  # a cancel or a fault: a record of a sent frame says ``sent``, one of an unsent frame goes
            if written and sent_at:
                watch.mark(poweroff.SENT)
            elif written:
                watch.end()
            raise

    def _power_result(result: ToolResult, code: str, *, listened: bool = False) -> ToolResult:
        """The module's refusals in their own words (POWER-OFF-PLAN 3). ``listened``: the module said OK first and ended the op with
        an error, where ``io`` means it could not stop its link (PROTOCOL, REBOOT)."""
        words = {
            "running_title": f"an app is open on {console_id} and may hold unsaved data. Save and close it, then call again.",
            "busy": f"a file or install job is running on {console_id}.",
            "io": (f"{console_id} could not stop its link before switching off." if listened
                   else f"{console_id} could not tell whether an app is open."),
        }.get(code)
        if words is None or result.cls is not ResultClass.FAILED:
            return result
        return ToolResult(result.cls, result.reason, f"Not switched off: {words} The console is still on.", result.data, result.latch)

    async def n3ds_app_front(session: GateSession, title_id: str) -> ToolResult:
        """Open an installed SD application so it comes to the front: the console leaves HOME's own note and restarts once
        (Rosalina-MCP link only). title_id is 16 hex digits. This restarts the console: tell the user first. Refused while an
        application runs (it is never closed for this), while a catch run is live, during a file or install job, when the title
        is not installed, and when the console's allow_launch setting is off. OK means the console came back and reports the
        title as running; look at it with n3ds_screenshot before saying it is on the screen. FAILED not_in_front: it restarted
        and the title is not running. No answer, or no return in time, is UNKNOWN and latches. The console's reason is in the
        text; nothing is restarted when the note cannot be stored and read back.
        """
        if len(title_id) != 16 or any(c not in "0123456789abcdefABCDEF" for c in title_id):
            return refused(Reason.BAD_ARGUMENT, "title_id is 16 hex digits")
        number = int(title_id, 16)
        if not frames.is_application_title(number):
            return refused(Reason.BAD_ARGUMENT, "only an SD application (id starting 00040000) can be opened this way")
        held = catch_guard(catch_client())
        if held is not None:
            return caught_refusal(held, "end it with n3ds_catch_end first")
        decision = await routes.resolve("auto", bit=CAP_APP_FRONT, link_only=True, tool="n3ds_app_front")
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
        t0 = time.monotonic()
        budget_s = max(session.time_left_s() - SETTLE_MARGIN_S, 0.0)  # read here: the worker thread cannot be cut
        directory = (radio_directory or state_dir)()

        def run() -> link.Settled:
            with factory(target) as lk:
                with contextlib.suppress(OSError):  # as for n3ds_reboot: a restart that never comes back gets the right hand step
                    freeze.write_note(directory, freeze.RestartNote(time.time(), routes.last_boot_count))
                settled = lk.app_front(number, max(budget_s - (time.monotonic() - t0), 0.0))
                if settled.kind is not link.ResultKind.UNKNOWN:
                    with contextlib.suppress(OSError):
                        freeze.drop_note(directory)
                routes.note_status(lk.last_status)
                return settled

        settled = await anyio.to_thread.run_sync(run)
        if settled.kind in (link.ResultKind.OK, link.ResultKind.UNKNOWN) or settled.code in (*_LOST_CODES, "not_in_front"):
            routes.mark_lost("the console was told to restart")  # the next call looks for the fork again
        result = settled_result(settled, "app front", route="link")
        if settled.kind is link.ResultKind.OK:
            return ok("app front: the console restarted and reports the title as running; check the screen with n3ds_screenshot",
                      proof=settled.proof, route="link")  # fmt: skip
        return result

    async def n3ds_module_update(session: GateSession, build: int, digits: str) -> ToolResult:
        """Update the Rosalina module on the console (link only) to one build of the approved list, named by its build number
        and the first 8 digits of its SHA-256. Only with nobody at the Mac, under signed rules with their own line for it and
        full control, and the guard app's switch for it; else REFUSED and nothing is sent. One console in 12 hours. It starts a
        background job: follow it with n3ds_job_status; n3ds_job_cancel works only while the file is still being sent. The
        console restarts twice, and the server stays locked afterwards until the keeper or a person has checked the console."""
        if jobs is None or moduleupdate.module_update_policy(rules(), console_id, await session.is_unattended()) != "auto":
            # before the route is looked up: nothing reaches the console
            return refused(Reason.MODULE_UPDATE_OFF, "module updates by the agent are switched off; nothing was sent")
        if (held := catch_guard(catch_client())) is not None:
            return caught_refusal(held, "end it with n3ds_catch_end")
        decision = await routes.resolve("auto", bit=CAP_REBOOT, link_only=True, tool="n3ds_module_update")
        if decision.refusal is not None:
            return decision.refusal
        target = link_target() if link_target is not None else link.default_link_target(console_id)
        check = partial(moduleupdate.prepare, console_id, build, digits, target=target, link_factory=link_factory)
        try:
            prepared = await anyio.to_thread.run_sync(check)
        except moduleupdate.Refused as exc:
            return refused(_UPDATE_REASONS.get(exc.code, Reason.NO_GO), f"{exc.text.rstrip('.')} ({exc.code}); nothing was sent")

        def over() -> None:
            routes.mark_lost("the module was updated or the update broke off")  # the next call detects again

        job = moduleupdate.UpdateJob(prepared, on_end=over)
        jobs.start(job)
        return ok(f"module update {job.job_id} started: build {build}; follow it with n3ds_job_status. Leave the console alone",
                  job_id=job.job_id, build=build, route="link")

    def reboot_budget(args: Mapping[str, Any]) -> ToolBudget:
        """The reboot's time, plus the checked catch end when force=true meets a running catch."""
        held = catch_guard(catch_client())
        if args.get("force") and end_catch is not None and held is not None and held.reason is Reason.CATCH_LIVE:
            return ToolBudget.of(REBOOT_BUDGET.deadline_s + end_catch_budget_s())
        return REBOOT_BUDGET

    _LOST_CODES = {"link_lost", "unreachable", "not_paired", "inert", "bad_key"}  # FAILED codes of a connection that never opened, went silent, or was closed by the console (N1)

    async def _link_command(session: GateSession, tool: str, bit: int, what: str, call: Callable[[link.Link, float], link.Settled], *,
                            lost_after: bool = False, on_settled: Callable[[link.Settled], None] | None = None,
                            facts: Callable[[object], str] | None = None) -> ToolResult:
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
        if on_settled is not None:
            on_settled(settled)
        if lost_after and settled.kind is not link.ResultKind.REFUSED:
            routes.mark_lost(f"{what}: the console may be unreachable")
        elif settled.kind is link.ResultKind.UNKNOWN or settled.code in _LOST_CODES:
            routes.mark_lost(f"{what}: the connection was lost")  # PLAN 9.2: detect again after every lost connection
        if facts is not None and settled.value is not None:
            what = f"{what} ({facts(settled.value)})"  # in the first line of OK, FAILED and UNKNOWN alike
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
                    "latched": False, "route": "link", "boot_count": status.boot_count, "ticks": status.ticks,  # X9: read-only, from STATUS; a recipe's drops_link compares it
                    "input": arm_word(status.input_arm), "debugger": arm_word(status.debugger_arm)}  # fmt: skip
        read_now = f"; read now: input {readings['input']}, debugger {readings['debugger']}"
        if problems:
            return ToolResult(ResultClass.REFUSED, Reason.NO_GO, "preflight: no-go: " + "; ".join(problems) + read_now, readings)
        return ok("preflight: go" + read_now, **readings)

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

    async def n3ds_clock_set(session: GateSession) -> ToolResult:
        """Set the console's date and time to this Mac's local time, in the Mac's own time zone (link only). It does what the
        Rosalina menu's NTP item does: the time HOME shows changes, the hardware clock does not. Refused while any app runs,
        so close the game first. Closing it is not the end of it: a game with timed events can notice the jump at its next
        start and hold back or skip those events, so ask the owner first if such a game is on this console. A change under
        10 s cannot be proven: OK means the time read back is within 10 s of the Mac's. Only the time HOME shows is read
        back; the system time is taken on the console's word. A failed set may still have changed the clock: the result says
        what it reads now. The Mac's stored clock samples are dropped after a set: call n3ds_clock_refresh three times, with
        the test app open, before anything that needs the console clock. No restart is sent."""
        def call(lk: link.Link, b: float) -> link.Settled:
            settled = lk.clock_set(mac_local_ms, b)
            if settled.proof != "nothing_sent" and settled.code not in _CLOCK_UNTOUCHED:
                session.console.clock.forget()  # the stored samples describe the clock as it was
            return settled

        return await _link_command(session, "n3ds_clock_set", CAP_CLOCK_SET, "set the clock", call, facts=_clock_facts)

    async def n3ds_net_release(session: GateSession, minutes: int) -> ToolResult:
        """Let go of the network for ``minutes`` (1 to 60) so local wireless (Download Play, StreetPass, a UDS app) can run;
        the link starts again by itself afterwards (link only). The console cannot be reached meanwhile: OK means the
        console agreed, and every later link call finds the fork again when the time is up. A lost reply is settled only if
        the console answers after the time; no answer within the minutes plus 60 s is UNKNOWN and latches."""
        if (held := catch_guard(catch_client())) is not None:  # R1.7: a live catch holds the debugger
            return held
        if not 1 <= minutes <= 60:
            return refused(Reason.BAD_ARGUMENT, "minutes are 1 to 60")
        grouped = RELEASE_GROUP.get()  # read here: the link call runs in a worker thread

        def call(lk: link.Link, b: float) -> link.Settled:
            return lk.net_release(minutes, reply_bound_s=grouped[0]) if grouped is not None else lk.net_release(minutes, b)

        if release is None:
            return await _link_command(session, "n3ds_net_release", CAP_PAIRING_OPS, f"net release {minutes} min", call, lost_after=True)
        try:  # L5 (B3): the record is down, fsynced, before the frame goes out; if it cannot be written nothing is sent
            release.before_send(minutes, grouped[1]) if grouped is not None else release.before_send(minutes)
        except OSError as exc:
            return refused(Reason.STATE_DIR_UNUSABLE, f"the release record could not be written ({type(exc).__name__}); nothing was sent")
        seen: list[link.Settled] = []

        def note(settled: link.Settled) -> None:
            seen.append(settled)
            if settled.kind is link.ResultKind.OK:
                release.after_reply("ok")
            elif settled.kind is link.ResultKind.REFUSED:
                release.after_reply("refused")
            elif settled.kind is link.ResultKind.FAILED and settled.code not in _LOST_CODES:
                release.after_reply("failed")  # an explicit answer: the link stayed up, nothing is away

        result = await _link_command(session, "n3ds_net_release", CAP_PAIRING_OPS, f"net release {minutes} min",
                                     call, lost_after=True, on_settled=note)
        if not seen:  # the route or the key refused before any frame: nothing was sent
            release.after_reply("refused")
        return result

    async def n3ds_wireless_off(session: GateSession, seconds: int = 60, wait: bool = True, rearm: bool = True) -> ToolResult:
        """Turn the console's Wi-Fi (and NFC) off for `seconds` (10 to 1209600, that is 14 days; pick what your test needs) and on
        again by itself. The AI cannot reach the console meanwhile. With wait=true (at most 1500 s) the call returns when the
        console is back: OK with the measured off time, or UNKNOWN (latched) if it does not come back. With wait=false it returns
        at once; a lost reply then almost always ends UNKNOWN, because the radio goes off seconds after the console answers, so
        prefer wait=true for short offs. Refused while a file or install job runs, while input or the debugger was started by hand
        at the console, or while a forced wireless connection is set; the refusal says how to clear each. The stream and anything
        the link armed are stopped; with rearm=true the tool re-arms input and the debugger on return. Anyone at the console can
        turn Wi-Fi on early (HOME Menu settings, or the Rosalina menu's System configuration, Toggle Wireless), and then the AI can
        reach it again at once; if they then turn it off, it stays off until they turn it on. An app that uses the network or NFC
        loses it as if the user had flipped HOME's switch (what each app does then is the app's)."""
        if not isinstance(seconds, int) or isinstance(seconds, bool) or not frames.RADIO_OFF_MIN_S <= seconds <= frames.RADIO_OFF_MAX_S:
            return refused(Reason.BAD_ARGUMENT, f"seconds are {frames.RADIO_OFF_MIN_S} to {frames.RADIO_OFF_MAX_S}")
        if wait and seconds > WAIT_LONGEST_S:
            return refused(Reason.BAD_ARGUMENT, f"use wait=false above {WAIT_LONGEST_S} s (the call can wait for the console at most that long)")
        if (held := catch_guard(catch_client())) is not None:  # R1.7: a Wi-Fi off drops the debugger link a live catch holds
            return held
        decision = await routes.resolve("auto", bit=CAP_RADIO_OFF, link_only=True, tool="n3ds_wireless_off")
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
        directory = (radio_directory or state_dir)()

        t0 = time.monotonic()
        budget_s = max(session.time_left_s() - SETTLE_MARGIN_S, 0.0)  # read here: the worker thread cannot be cut

        def left() -> float:
            return max(budget_s - (time.monotonic() - t0), 0.0)

        notes: list[str] = []  # words about what could not be saved (the off-until record)

        def run() -> ToolResult:
            with factory(target) as lk:
                session.mark_effect_pending("a Wi-Fi off may be under way: the console may be off the air")  # before the frame, as linkrun does
                sent = lk.radio_off(seconds, left())
                routes.note_status(lk.last_status)
                if not isinstance(sent, link.RadioOffSent):
                    return _radio_refusal(sent)
                asked = radioreport.Asked(seconds, sent.op_id, sent.pre.boot_count, sent.pre.radio_end, sent.pre.radio_count,
                                          None if sent.reply is None else sent.reply[1], sent.pre.input_arm == 2,
                                          sent.pre.debugger_arm == 2, bool(sent.pre.stream))
                wall = time.time()
                until = wall + seconds + RETURN_WINDOW_S
                try:
                    radiorecord.write_record(directory, radiorecord.Record(until, seconds, wall, sent.op_id.hex(), sent.pre.boot_count,
                                                                           (sent.pre.radio_end, sent.pre.radio_count)))
                except OSError as exc:  # a full disk must not turn a sent off into FAILED (review B2)
                    notes.append(f"the off-until record could not be saved ({exc.strerror or type(exc).__name__}); other tools will not "
                                 "know the console is off")
                if not wait:
                    return _no_wait(lk, sent, asked, until, left, directory, saved=not notes)
                got = lk.radio_wait(sent, seconds, budget_s=left())
                if got.kind is not link.ResultKind.OK or not isinstance(got.value, link.RadioFacts):
                    verdict = radioreport.no_return_verdict(asked, radiorecord.local_time_text(until))
                    result = _verdict_result(verdict, [])
                else:
                    routes.note_status(got.value.status)  # what n3ds_status shows as radio_last
                    verdict = radioreport.classify(asked, got.value)
                    result = _finish(lk, verdict, asked, rearm, left)
                radiorecord.delete_record(directory)  # wait=true: gone whatever the result (an UNKNOWN latches anyway)
                return result

        result = await anyio.to_thread.run_sync(run)  # an exception or the gate's deadline leaves the mark: the gate ends it UNKNOWN
        session.clear_effect_pending()  # the thread returned a verdict; an UNKNOWN verdict is latched by the gate itself
        if notes:
            result = dataclasses.replace(result, text=f"{result.text}; {'; '.join(notes)}" if result.text else "; ".join(notes))
        routes.mark_lost("the console's Wi-Fi was turned off: it may be unreachable")  # the next call detects again
        return result

    def _radio_refusal(settled: link.Settled) -> ToolResult:
        """The console did not act: nothing was sent, or it answered ERR."""
        if settled.code == "busy_job":
            return refused(Reason.BUSY, "a bulk job (a file or install job) is running on the console; wait for it or cancel it, then ask again")
        if settled.code == "busy":
            words = radioreport.BUSY_REPLY_WORDS.get(settled.detail, "the console refused: a file job, another off, input or the debugger "
                                                     "started by hand, or a forced wireless connection")
            return refused(Reason.BUSY, words)
        if settled.code == "io":
            return failed(Reason.LINK_ERROR, "radio_off_failed: the console could not write its radio note; nothing was turned off", code="radio_off_failed")
        return settled_result(settled, "wireless off", route="link")

    def _no_wait(lk: link.Link, sent: link.RadioOffSent, asked: radioreport.Asked, until: float, left: Callable[[], float],
                 directory: Path, *, saved: bool) -> ToolResult:
        """wait=false: OK at the reply; a lost reply gets one try at t0 + 10 s. With no record saved nothing can settle the off later,
        so a result that leaves it open is UNKNOWN ``no_record`` (latched)."""
        when = radiorecord.local_time_text(until)
        names = radioreport.stopped_names(asked)
        advice = radioreport.stop_advice(names, lost=False)
        if sent.reply is not None:
            if not saved:
                return unknown(Reason.LINK_UNSETTLED, f"no_record: the console agreed to the off and cannot be reached until about {when}, but the "
                               f"off-until record could not be saved, so nothing will settle it later; {radioreport.CLEAR_LATCH}",
                               code="no_record", asked_s=asked.seconds, until=when, stopped=names)
            text = (f"the console agreed; it cannot be reached until about {when}; before about {when} the next console tool (for example n3ds_preflight) "
                    f"settles the off; after that, n3ds_status shows how it ended (radio_last)" + (f"; {advice}" if advice else "")
                    + _rearm_advice(sent))
            return ok(text, asked_s=asked.seconds, until=when, stopped=names)
        got = lk.radio_wait(sent, asked.seconds, budget_s=left(), one_try=True)
        if got.kind is link.ResultKind.OK and isinstance(got.value, link.RadioFacts):
            verdict = radioreport.classify(asked, got.value)
            radiorecord.delete_record(directory)
            return _verdict_result(verdict, [])
        if not saved:
            return unknown(Reason.LINK_UNSETTLED, f"no_record: the console may be off the air until about {when}, and the off-until record could "
                           f"not be saved; {radioreport.CLEAR_LATCH}", code="no_record", asked_s=asked.seconds)
        return unknown(Reason.LINK_UNSETTLED, f"no_return: the console may be off the air until about {when}; if it answers after that, "
                       f"{radioreport.CLEAR_LATCH}{_rearm_advice(sent)}", code="no_return", asked_s=asked.seconds)

    def _rearm_advice(sent: link.RadioOffSent) -> str:
        """wait=false never re-arms: say what to arm again after the return (N9)."""
        pre = sent.pre
        armed = [name for name, on in (("input", pre.input_arm == 2), ("the debugger", pre.debugger_arm == 2)) if on]
        return f"; after the return, arm {' and '.join(armed)} again with n3ds_arm" if armed else ""

    def _finish(lk: link.Link, verdict: radioreport.Verdict, asked: radioreport.Asked, rearm: bool, left: Callable[[], float]) -> ToolResult:
        """The re-arm for each bit that was disarmed, then the result."""
        lines: list[str] = []
        unknown_arm = False
        if rearm and verdict.rearm:
            for bit, name in ((1, "input"), (2, "the debugger")):
                if not verdict.rearm & bit:
                    continue
                if left() <= 0:
                    lines.append(f"re-arm not done: {name}; arm it with `n3ds_arm`")
                    continue
                got = lk.arm(bit, budget_s=left())
                if got.kind is link.ResultKind.OK:
                    lines.append(f"{name} re-armed")
                elif got.kind is link.ResultKind.UNKNOWN:
                    unknown_arm = True
                    lines.append(f"{name} re-arm is UNKNOWN: {got.message or got.code}")
                elif got.code == "no_budget":
                    lines.append(f"re-arm not done: {name}; arm it with `n3ds_arm`")
                else:
                    lines.append(f"{name} was not re-armed ({got.message or got.code}); arm it with `n3ds_arm`")
        elif verdict.rearm:
            lines.append("not re-armed (rearm=false): " + " and ".join(n for b, n in ((1, "input"), (2, "the debugger")) if verdict.rearm & b))
        return _verdict_result(verdict, lines, unknown_arm=unknown_arm, asked=asked)

    def _verdict_result(verdict: radioreport.Verdict, lines: list[str], *, unknown_arm: bool = False,
                        asked: radioreport.Asked | None = None) -> ToolResult:
        data = dict(verdict.data)
        if verdict.cls == radioreport.OK and verdict.code == "ok":
            data["rearmed"] = lines
            ended = data.get("ended_by")
            off_s = None if data.get("off_ms") is None else round(int(data["off_ms"]) / 1000.0, 1)  # type: ignore[call-overload]
            text = f"Wi-Fi was off for {off_s if off_s is not None else '?'} s of the {data['asked_s']} s asked, ended by {ended}; back after {data['back_after_s']} s"
            if ended == "hand":
                text += " (someone at the console turned Wi-Fi on by hand)"
            advice = radioreport.stop_advice(list(data.get("stopped", [])), lost=asked is not None and asked.stops is None)  # type: ignore[arg-type]
            if advice:
                text += f"; {advice}"
            if lines:
                text += "; " + "; ".join(lines)
            if unknown_arm:
                return unknown(Reason.LINK_UNSETTLED, text, code="rearm_unknown", **data)
            return ok(text, **data)
        data["rearmed"] = lines
        text = verdict.text + ("; " + "; ".join(lines) if lines else "")
        if verdict.cls == radioreport.UNKNOWN or unknown_arm:
            return unknown(Reason.LINK_UNSETTLED, text, code=verdict.code, **{k: v for k, v in data.items() if k != "code"})
        if verdict.cls == radioreport.OK:
            return ok(text, code=verdict.code, **data)
        return failed(Reason.LINK_ERROR, text, code=verdict.code, **{k: v for k, v in data.items() if k != "code"})


    return [
        ToolSpec("n3ds_reboot", n3ds_reboot, Kind.CONSOLE, n3ds_reboot.__doc__ or "", reboot_budget),
        ToolSpec("n3ds_power_off", n3ds_power_off, Kind.CONSOLE, n3ds_power_off.__doc__ or "", POWER_BUDGET, before_ask=power_before_ask),
        ToolSpec("n3ds_app_front", n3ds_app_front, Kind.CONSOLE, n3ds_app_front.__doc__ or "", APP_FRONT_BUDGET),
        ToolSpec("n3ds_module_update", n3ds_module_update, Kind.CONSOLE, n3ds_module_update.__doc__ or "", TIMER_BUDGET),
        ToolSpec("n3ds_preflight", n3ds_preflight, Kind.CONSOLE, n3ds_preflight.__doc__ or "", PREFLIGHT_BUDGET),
        ToolSpec("n3ds_keep_awake", n3ds_keep_awake, Kind.CONSOLE, n3ds_keep_awake.__doc__ or "", TIMER_BUDGET),
        ToolSpec("n3ds_clock_set", n3ds_clock_set, Kind.CONSOLE, n3ds_clock_set.__doc__ or "", TIMER_BUDGET),
        ToolSpec("n3ds_quiet", n3ds_quiet, Kind.CONSOLE, n3ds_quiet.__doc__ or "", TIMER_BUDGET),
        ToolSpec("n3ds_net_release", n3ds_net_release, Kind.CONSOLE, n3ds_net_release.__doc__ or "", _net_release_budget),
        ToolSpec("n3ds_wireless_off", n3ds_wireless_off, Kind.CONSOLE, n3ds_wireless_off.__doc__ or "", _wireless_off_budget),
    ]
