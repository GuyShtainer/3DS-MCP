"""The GDB tools (PLAN 3.5): ``n3ds_processes``, ``n3ds_read``, ``n3ds_clock_refresh``, ``n3ds_kill``, ``n3ds_launch``.

Every one is a console tool behind gate step 7. ``Refused`` and ``Unknown`` pass up to the gate; a
``GdbError`` ends the tool as ``FAILED`` (the console ended in a known state). A ``HaltExpired`` (budget
spent, socket closed, process listed again) is ``FAILED`` only when the target's frame counter is then seen
advancing across two reads ``G_FRAME_GAP_S`` apart; otherwise it is ``UNKNOWN`` and the gate latches
(wiring: being listed in ``osdata`` does not prove the process runs again).
"""

from __future__ import annotations

import re
import struct
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import anyio

from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.catch import CATCH_DEFAULT, DETACHABLE_STOPS
from threeds_mcp.gdb.hang import BUDGET_EXTRA_S, SECONDS_MAX, SECONDS_MIN, SHOT_SOURCES, SNAPSHOT_RESERVE_S, SOURCES, HangDeps, SourceFailed, SourceUnavailable, format_report, save_report, thread_report, watch
from threeds_mcp.gdb.client import LAUNCH_APPEAR_FACTOR, LAUNCH_POLL_S, AppStart, GdbClient, GdbError, HaltExpired
from threeds_mcp.gdb.policy import normalise
from threeds_mcp.gdb.rawbytes import RawBytesInReply, check_no_raw_bytes
from threeds_mcp.gdb.proof import G_FRAME_GAP_S, RESUME_PROOF_LIMIT_S, frame_frozen_reason
from threeds_mcp.run.tags import Tag
from threeds_mcp.server import presence
from threeds_mcp.server.deadlines import ToolBudget, read_budget
from threeds_mcp.server.facade import ClockSample, Console, Manifest
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import CLOSED_CARD_TEXT, Reason, Refused, ToolResult, Unknown, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.testapp import TEST_APP_NAME

NTP_TO_UNIX_S = 2_208_988_800  # osGetTime counts milliseconds from 1900-01-01
FRAME_PERIOD_MS = 17.0  # g_ms is written once per frame, so a read can be up to one frame stale
MAX_U32_WORDS = 16
PEEK_MAX_NAMES = 16
PEEK_BYTES_CAP = 256  # an untyped / `bytes` symbol shows its first 256 bytes only
_PEEK_FMT = {"u8": "<B", "u16": "<H", "u32": "<I", "u64": "<Q", "i8": "<b", "i16": "<h", "i32": "<i", "i64": "<q", "f32": "<f"}
PEEK_CHAR_MAX = 4096  # one name stays one read chunk (MAX_READ_BYTES): the budget counts one read a name
_PEEK_CHAR = re.compile(r"char\[([1-9][0-9]{0,3})\]")


CATCH_LOG_KINDS = ("all", "stdout", "debug", "stops")
CATCH_LOG_TAIL_MAX = 2000
CATCH_ATTACH_START_S = 10.0  # n3ds_sequence's own limit: the start action is at most this long
LOST = frozenset({Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED})
CATCH_READ_REASONS = frozenset({Reason.CATCH_LIVE, Reason.CATCH_STOPPED, Reason.CATCH_FENCE, Reason.CATCH_PACKET, *LOST})
WITHHELD = "[line withheld: a long hex run stays in the local log]"
_WINDOW = 20  # a run across lines needs more than 16 consecutive hex-only lines: the last 20 lines are the context


def safe_lines(lines: list[str]) -> str:
    """R7 (N7): join ``lines`` so the whole reply passes ``check_no_raw_bytes``. A line that would make a run over 16 bytes (alone or
    with the lines before it) is replaced by ``WITHHELD``; the raw text stays in the local ``<run>/catch/log.jsonl``."""
    out: list[str] = []
    for line in lines:
        try:
            check_no_raw_bytes("\n".join([*out[-_WINDOW:], line]))
        except RawBytesInReply:
            line = WITHHELD
        out.append(line)
    text = "\n".join(out)
    try:
        check_no_raw_bytes(text)
    except RawBytesInReply:  # a run the window missed: the reply keeps no log lines at all
        return WITHHELD
    return text


LINK_STEP_S = 40.0  # the time the link's ARM or DISARM and the title-list read add to a launch or a kill
#: LF-7c1 m5: one APP_CLOSE link call, worst case: the console answers or the host asks again for 15 s (``APP_CLOSE_ASK_S``), plus the
#: file-call margin of 6 s (``FILE_MARGIN_S``). ``gdb/`` may not import ``link/``, so the two numbers are copied; a test pins them.
APP_CLOSE_STEP_S = 21.0
#: One HOME press and its wait: the press, its gap and the guard's neutral tail (about 3 s) plus a 1.5 s settle; kept for the touch route.
HOME_STEP_S = 5.0


@dataclass(frozen=True)
class LinkHooks:
    """What ``gdb/`` may not import from ``link/`` (request X7, PLAN 7.5 steps 3 and 4). The wiring supplies them.

    ``owned(session, title_id_hex)``: True when the console lists the title as installed by the link (a launch of any app
    but the test app needs it). ``arm(session)``: make sure the debugger is on; True when the LINK started it (state 1), False
    when it was on already (by hand) or the link has no ARM; it raises ``Unknown`` when the answer cannot be proven.
    ``disarm(session)``: DISARM the debugger; returns a note for the reply ("" when it went as planned)."""

    owned: Callable[[GateSession, str], Awaitable[bool]]
    arm: Callable[[GateSession], Awaitable[bool]]
    disarm: Callable[[GateSession], Awaitable[str]]
    #: LF-4 (LAUNCH-FIX-PLAN M6). ``launch_app(session, title_id_hex, catch)``: APP_LAUNCH, settled; returns the ``AppStart``
    #: (caught, pid) on OK; raises ``Refused`` / ``Failed`` / ``Unknown`` for the other kinds. ``close_app(session, title_id_hex)``:
    #: APP_CLOSE, settled; returns when the module proved the app gone; raises as above (LF-CLOSE: the module refuses every close, so no real console route calls it; only a fake hook does). None: no such route (a stock console).
    launch_app: Callable[[GateSession, str, bool], Awaitable[AppStart]] | None = None
    close_app: Callable[[GateSession, str], Awaitable[None]] | None = None
    #: LF-CLOSE (LAUNCH-FIX-PLAN 4.4, 5): the text of the refusal of every close ("" = closes are sent, as a fake hook or a touch route would).
    #: When set, ``n3ds_kill`` sends nothing: it confirms by a fresh process list that the human closed the app from HOME.
    close_refusal: str = ""
    #: ``keep_copy(session, title)``: under full control, today's copy of the app's save folder is there, or ``Refused``. The
    #: look before a press asks it (a launch takes it inside ``launch_app``).
    keep_copy: Callable[[GateSession, int], Awaitable[None]] | None = None
    #: CLOSE-SWITCH part B: ``hand_close(session, title_id_hex)`` sends APP_CLOSE (and one HOME press when the app is in front) and returns when the
    #: order was accepted; only a direct ``n3ds_kill`` uses it, and only when ``app_close = true`` in console.toml (None otherwise). No automatic caller
    #: (recipes, the explorer, group steps, the kit undo, catch end, reboot, reset) names it: they keep ``close_app`` and its refusal.
    hand_close: Callable[[GateSession, str], Awaitable[None]] | None = None


def clock_offset_ms(g_ms: int, host_unix_s: float) -> float:
    """Console time minus host time in ms, from the app's low-32-bit ``osGetTime`` copy and the host wall time.

    The difference is taken modulo 2**32 and mapped to the signed range, which is right while the two clocks
    are within ~24 days of each other.
    """
    host_ms = (host_unix_s + NTP_TO_UNIX_S) * 1000.0
    return (g_ms - host_ms + 2**31) % 2**32 - 2**31


def peek_length(kind: str, declared_size: int) -> int:
    """How many bytes a symbol of type ``kind`` (u8..u64, i8..i64, f32, char[n], bytes) and declared size reads; ``ValueError`` for
    a type that does not fit the symbol or is unknown."""
    if kind in _PEEK_FMT:
        length = struct.calcsize(_PEEK_FMT[kind])
    elif (found := _PEEK_CHAR.fullmatch(kind)) is not None:
        length = int(found.group(1))
        if length > PEEK_CHAR_MAX:
            raise ValueError(f"char[n] reads at most {PEEK_CHAR_MAX} bytes, got {length}")
    elif kind == "bytes":
        return max(1, min(declared_size, PEEK_BYTES_CAP))
    else:
        raise ValueError(f"unknown type {kind!r}")
    if length > declared_size:
        raise ValueError(f"type {kind} needs {length} bytes, the symbol is declared with {declared_size}")
    return length


def decode_typed(kind: str, raw: bytes) -> Any:
    """The typed value of ``raw``: an int, a float, text up to the first NUL (``char[n]``) or hex (``bytes``)."""
    if kind in _PEEK_FMT:
        return struct.unpack(_PEEK_FMT[kind], raw)[0]
    if _PEEK_CHAR.fullmatch(kind):
        return raw.split(b"\0", 1)[0].decode("ascii", "replace")
    return raw.hex()


async def _after_halt_expiry(session: GateSession, client: GdbClient, target: str, exc: HaltExpired) -> ToolResult:
    """FAILED deadline when the frame counter proves ``target`` runs again, else raise ``Unknown`` (the gate latches)."""
    async with session.shielded(RESUME_PROOF_LIMIT_S) as bound:
        why = await frame_frozen_reason(client, target, G_FRAME_GAP_S)
    if bound.cancelled_caught:
        why = f"the resume proof took longer than {RESUME_PROOF_LIMIT_S:.0f} s"
    if why:
        raise Unknown(Reason.DEADLINE, f"{exc}; not proven running again: {why}")
    return failed(
        Reason.DEADLINE, f"{exc}; g_frame advancing after the reconnect",
        halt_s=round(exc.halt_s, 3), process_running=exc.process_running, resumed="g_frame",
    )  # fmt: skip


async def _mapped(call: Awaitable[ToolResult], session: GateSession, client: GdbClient, target: str) -> ToolResult:
    try:
        return await call
    except HaltExpired as exc:
        return await _after_halt_expiry(session, client, target, exc)
    except GdbError as exc:
        return failed(exc.reason, str(exc))


def kill_allowed(live: Any, calibration: Any) -> bool:
    """May ``n3ds_catch_end`` kill the stopped app ``live`` (vKill)? The ``gdb_kill`` flag decides, and never for an application on a
    vAttach/vRun session (LF-6a: ``k`` and ``vKill`` of an application are refused; a next-app session ends through APP_CLOSE, not vKill).
    Q1 (a kill for the test app's own faults without the flag) is one more clause here, e.g. ``or live.name == TEST_APP_NAME``, and one test."""
    if getattr(live, "application", False) and getattr(live, "host", False) is not True and getattr(live, "mode", "vrun") != "next_app":
        return False  # (a host session passes here; ``GdbClient.end_catch`` then asks the run's fence)
    return bool(calibration.flag("gdb_kill"))


def report_loss(live: Any, text: str) -> ToolResult | None:
    """R1.4 (c): a lost session answers with that loss, never "no reports". FAILED (the app was proven to run) each time. A loss
    that latched has already given its one UNKNOWN (the latch itself: the gate holds every console tool until a human clears it),
    so after the clear the tools answer OK and the caller shows the loss line (B1). Only a latch write that failed is raised
    here, once. A resume proof still pending is REFUSED busy. Returns None when the session is not lost, or its loss was answered."""
    ended = live.ended
    if ended is None or not ended.why.startswith("lost"):
        return None
    if ended.result == "failed":
        return failed(Reason.CATCH_LOST, f"{ended.why}\n{text}")
    if ended.result == "":
        raise Refused(Reason.BUSY, "the loss is still being checked (the resume proof is pending); ask again")
    if ended.latched or live.loss_reported:
        return None
    live.loss_reported = True
    raise Unknown(ended.reason or Reason.CATCH_LOST, f"{ended.why}\n{text}")


async def end_catch_checked(client: GdbClient, arming: LaunchArming, session: GateSession, *, kill_if_stopped: bool = False) -> ToolResult:
    """The body of ``n3ds_catch_end``, shared with ``n3ds_reboot`` and ``n3ds_reset_to`` (force): a live catch is ended by a checked
    ``D`` (or vKill, proved by the process list), then the one DISARM the link owes is sent. A detach that is not confirmed raises
    ``Unknown`` (the gate latches it) before any DISARM. Raises ``Refused(not_caught)`` when there is nothing to end. ``n3ds_catch_end``,
    ``n3ds_reboot`` and ``n3ds_reset_to`` all call it; a stopped next-app catch with ``kill_if_stopped`` is refused before the detach when closes are refused."""
    live = client.catch_session
    lost: ToolResult | None = None
    what = "catch ended"
    if live is not None and live.ended is None:
        if (kill_if_stopped and arming.close_refusal and live.mode == "next_app" and live.state == "stopped"
                and live.kind in DETACHABLE_STOPS):  # LF-CLOSE (review F2, F8): the detach would resume the app, and no close can follow it
            raise Refused(
                Reason.CLOSE_FROM_HOME,
                "the caught app is stopped: let it run (n3ds_continue, or n3ds_step_over_break at a breakpoint we set), "
                "end the catch (n3ds_catch_end), then " + arming.close_refusal,
            )  # fmt: skip
        close_app = None
        if live.mode == "next_app":  # LF-7c1 B2: the close runs on THIS call's session (effect mark, HOME press, deadline), not the launch call's
            manifest = client.resolve_target(live.name)
            close_app = arming.close_hook(session, manifest) if arming.link_route(manifest) else None
        how = await client.end_catch(kill=kill_if_stopped, close_app=close_app)
        if how == "still listed":
            return failed(Reason.GDB_UNAVAILABLE, f"{live.name} is still listed after vKill")
        what += " (process killed)" if how == "killed" else ""
        what = "the catch ended: the app exited by itself, no detach was needed" if how == "exited" else what
    elif live is not None:
        lost = report_loss(live, safe_lines([live.status_line()]))
        why = live.ended.why if live.ended else ""
        what = "the catch had already ended: the app exited" if why == "exited" else f"the catch had already ended ({why})"  # N4
    name = client.resolve_target(live.name).name if live is not None else ""
    note = await arming.owe_disarm(session, name)
    if note is None and live is None:
        raise Refused(Reason.NOT_CAUGHT, "no catch run in this run of the server")
    tail = "" if note is None else ("; " + note if note else "; the debugger the link started is off")
    if lost is not None:
        return failed(Reason.CATCH_LOST, lost.text + tail)
    return ok(what + tail)


async def end_catch_forced(client: GdbClient, arming: LaunchArming, session: GateSession, *, kill_if_stopped: bool = False) -> ToolResult:
    """``end_catch_checked`` with the tool wrapper's error mapping (a halt that expired, a GDB error): what ``n3ds_catch_end`` answers."""
    live = client.catch_session
    return await _mapped(end_catch_checked(client, arming, session, kill_if_stopped=kill_if_stopped), session, client,
                         live.name if live is not None else TEST_APP_NAME)


#: LF-9 step 1: the RSP exchanges of an svcBreak catch end, worst case: ``m``, ``Hg``, ``Pf``, ``Hg``, ``g``, ``c`` (the step past), one ``z`` clear
#: and the ``D``; the 0.3 s re-stop watch is rounded up to the 1 s of margin.
CATCH_END_EXCHANGES = 8
CATCH_END_WATCH_S = 1.0


def catch_end_budget_s(calibration: Any, link_hooks: Any) -> float:
    """The time a checked catch end needs, worst case. Stock route: ``CATCH_END_EXCHANGES`` RSP timeouts plus the watch margin (the svcBreak step
    past), never less than the vKill and its process-list proof. Link route: the larger of that and a stopped app's detach, and the time the old two-call close
    route took (the budget is kept; since LF-CLOSE no APP_CLOSE or HOME press is sent), plus the link's DISARM step. With the defaults: 41 s stock, 102 s on the link."""
    rsp = calibration.param("rsp_timeout_s")
    step_past = CATCH_END_EXCHANGES * rsp + CATCH_END_WATCH_S
    if link_hooks is None:
        return step_past
    close_route = 3 * rsp + 2 * APP_CLOSE_STEP_S + HOME_STEP_S
    return max(step_past, close_route) + LINK_STEP_S


async def check_launchable(client: GdbClient, arming: LaunchArming, link_hooks: LinkHooks | None, session: GateSession, app: str) -> Manifest:
    """The checks before a launch of ``app`` (``n3ds_launch`` and ``n3ds_restart``): the manifest, and for an app but the test app the
    link route or the installed-by-the-link rule. Raises ``Refused``; sends nothing."""
    manifest = client.resolve_target(app)
    if manifest.process_name != TEST_APP_NAME:
        if link_hooks is None:
            raise Refused(Reason.BAD_ARGUMENT, f"{app}: only the test app can be launched without the link")
        # LF-5: on the link route the module's allow_launch (off / own / any, default any) decides, so a title the link did not
        # install is launched when the console allows it (the module answers PERM_OFF or NOT_OWNED otherwise); the old
        # installed-by-the-link proof stays for the retired route only
        if not arming.link_route(manifest) and not await link_hooks.owned(session, manifest.title_id.upper()):
            raise Refused(Reason.BAD_ARGUMENT, f"{app}: the console does not list {manifest.title_id.upper()} as installed by the link")
    return manifest


def build_gdb_tools(console: Console, client: GdbClient, hush_check: Callable[[Manifest], None] | None = None,
                    link_hooks: LinkHooks | None = None, arming: LaunchArming | None = None,
                    play: Callable[[GateSession, list[dict[str, Any]]], Awaitable[ToolResult]] | None = None,
                    radio_off: Callable[[], bool] | None = None, hang: HangDeps | None = None) -> list[ToolSpec]:
    """The tool specs, bound to ``client`` (which must also be ``console.gdb`` for gate step 7). ``hush_check`` is
    ``ProbeService.check_hush``: ``n3ds_peek`` of a manifest with a ``probe`` is refused PROBE_HUSHED in a hush window (a GDB
    halt is forbidden in a timed window, PLAN P3); the wiring passes it, and without it a probe manifest is refused."""
    calibration = console.calibration

    arming = arming or LaunchArming(client, link_hooks)  # R1.11: the one owner of the arm and the DISARM it owes

    def halt_read_budget(_args: Mapping[str, Any]) -> ToolBudget:
        return read_budget(calibration.param("halt_budget_s"))

    def op_budget(multiple: float) -> Callable[[Mapping[str, Any]], ToolBudget]:
        extra = LINK_STEP_S if link_hooks is not None else 0.0
        return lambda _args: ToolBudget.of(multiple * calibration.param("rsp_timeout_s") + extra)

    def _client_kill(session: GateSession) -> bool:
        """True only for an ``n3ds_kill`` the client called itself: the call's marker is True and the session is this tool's own (some tools run
        another tool's body with their own session). A step, a recipe, the explorer and the runners never pass it."""
        return getattr(getattr(session, "call", None), "by_client", False) is True and session.spec.name == "n3ds_kill"

    def kill_budget(_args: Mapping[str, Any]) -> ToolBudget:
        """``n3ds_kill`` (LF-7c1 m5). Stock route: 4 RSP timeouts. Link route, worst case in order: the detach of a stopped catch (D plus
        clearing a break: 2 RSP timeouts), the time of the two-call close route (``2 * APP_CLOSE_STEP_S`` and one ``HOME_STEP_S``; since LF-CLOSE
        nothing is sent unless ``app_close = true`` and the client called this tool itself: then ``hand_close`` uses it, and the budget is kept as it was), the process-list proof (1 RSP timeout; the 3 RSP timeouts also cover the two lists of ``close_by_hand``), then the DISARM and
        the title read (``LINK_STEP_S``). With the defaults: 15 + 42 + 5 + 40 = 102 s, so a slow but good close is not cut into UNKNOWN."""
        rsp = calibration.param("rsp_timeout_s")
        if link_hooks is None:
            return ToolBudget.of(4 * rsp)
        return ToolBudget.of(3 * rsp + 2 * APP_CLOSE_STEP_S + HOME_STEP_S + LINK_STEP_S)

    async def n3ds_processes(session: GateSession) -> ToolResult:
        """List the processes Luma reports (pid and 8-character name). Does not attach to anything."""
        async def run() -> ToolResult:
            found = await console.gdb.processes()
            return ok(f"{len(found)} processes", processes=[{"pid": p.pid, "name": p.name} for p in found])

        return await _mapped(run(), session, client, TEST_APP_NAME)  # osdata never halts: no expiry to prove

    async def n3ds_read(
        session: GateSession, target: str, length: int = 4, symbol: str | None = None, addr: int | None = None
    ) -> ToolResult:
        """Read memory of a manifest process (e.g. the test app) at a symbol from boot.txt or an address.

        This HALTS the process for a moment (attach, read, detach) and is refused if the halt would not fit
        the halt budget. System processes are never attached.
        """
        if (symbol is None) == (addr is None):
            raise Refused(Reason.BAD_ARGUMENT, "give exactly one of symbol or addr")
        where: str | int = symbol if symbol is not None else int(addr or 0)

        async def run() -> ToolResult:
            data = await console.gdb.read(target, where, length)
            words = [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data) - len(data) % 4, 4)]
            extra: dict[str, Any] = {"u32_le": words} if len(words) <= MAX_U32_WORDS and len(data) % 4 == 0 else {}
            stamp = client.last_read
            if stamp is not None:
                extra["halt_s"] = round(stamp.halt_s, 3)
            return ok(f"{len(data)} bytes from {target}", hex=data.hex(), **extra)

        return await _mapped(run(), session, client, target)

    async def n3ds_clock_refresh(session: GateSession) -> ToolResult:
        """Sample the console clock from the test app's g_ms and g_frame (HALTS the app briefly) and feed the clock model."""
        async def run() -> ToolResult:
            frame, millis, stamp = await client.clock_refresh_values()
            middle = (stamp.wall_before + stamp.wall_after) / 2.0
            offset = clock_offset_ms(millis, middle)
            half_rtt_ms = (stamp.wall_after - stamp.wall_before) * 500.0
            console.clock.add_sample(ClockSample(offset, "gdb", console.clock.mono()))
            return ok(
                f"console - host = {offset:.0f} ms",
                offset_ms=round(offset, 1), g_frame=frame, g_ms=millis,
                uncertainty_ms=round(half_rtt_ms + (FRAME_PERIOD_MS if stamp.halted else 0.0), 1),
                halt_s=round(stamp.halt_s, 3),
            )  # fmt: skip

        return await _mapped(run(), session, client, TEST_APP_NAME)

    async def n3ds_kill(session: GateSession, target: str) -> ToolResult:
        """Stock route: terminate a manifest process that this server attached or launched (a console with no link launch route).

        Needs BOTH gdb_attach and gdb_kill (kill attaches first, re-checks the pid still has the expected
        name, then sends k). OK only when the process is gone from the process list afterwards. When the link started the
        debugger for that process's launch, the link stops it again (one DISARM, never for a debugger started by hand).
        On the link route an application is never closed from here (LF-CLOSE: a close sent behind HOME's back leaves HOME's card stale): nothing is sent and
        nothing is detached. The call reads the process list once: the app gone (the human closed it from HOME) is OK "not running (closed
        from HOME)"; still listed is REFUSED close_from_home, with the hand steps; a live catch of it must be ended first (n3ds_catch_end).
        The time budget is unchanged (it covers the detach-and-close routes a touch route will use).
        Only when ``app_close = true`` in console.toml and the console module has the close switched on, a direct call of this tool sends the close itself (one HOME press at most).
        Known fault: the app ends but HOME keeps its card, and the app can freeze when opened again, so close the card from HOME first.
        """
        async def run() -> ToolResult:
            manifest = client.resolve_target(target)
            if arming.link_route(manifest) and arming.hand_close_on and _client_kill(session):  # CLOSE-SWITCH part B: a direct call, the switch on
                how = await arming.close_by_hand(session, manifest)
                if how == "listed":
                    return failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list: close it from HOME (press HOME, tap Close, confirm)")
                note = await arming.owe_disarm(session, manifest.name)
                said = f"{target} not running (closed from HOME)" if how == "already" else f"{target}: {CLOSED_CARD_TEXT}"
                return ok(said + ("" if note is None else f"; {note}" if note else "; the debugger the link started is off"))
            if arming.link_route(manifest):  # LF-4: an application is never closed from here (LF-CLOSE: the human closes it from HOME), never ``k``/``vKill``
                ordered = client.close_was_ordered(target)  # read before the call: an app gone after our own close order is not "closed from HOME"
                gone = await arming.kill(session, manifest)
                if not gone:
                    return failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list: close it from HOME (press HOME, tap Close, confirm)")
                note = await arming.owe_disarm(session, manifest.name)
                if ordered:
                    said = f"{target}: {CLOSED_CARD_TEXT}"
                else:
                    said = f"{target} {'not running (closed from HOME)' if arming.close_refusal else 'closed'}"
                return ok(said + ("" if note is None else f"; {note}" if note else "; the debugger the link started is off"))
            gone = await client.kill(target)
            if not gone:
                return failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list after k")
            name = client.resolve_target(target).name
            note = await arming.owe_disarm(session, name)  # one DISARM per arm, whatever it answers; None when none is owed
            if note is not None:
                return ok(f"{target} terminated" + (f"; {note}" if note else "; the debugger the link started is off"))
            return ok(f"{target} terminated")

        return await _mapped(run(), session, client, target)

    def launch_needs_no_debugger(session: GateSession, args: Mapping[str, Any]) -> bool:
        """True for an uncaught open, on the link route, of an app that the rules of a keeper with full control list. A live
        catch session means the debugger is in use: the ordinary path then."""
        if args.get("catch", CATCH_DEFAULT) or client.catch_session is not None:
            return False
        app = args.get("app", TEST_APP_NAME)
        try:
            manifest = client.resolve_target(app)
        except Refused:
            return False  # the ordinary path words the refusal
        return arming.link_route(manifest) and session.full_control_open(app, manifest.title_id)

    async def n3ds_launch(session: GateSession, app: str = TEST_APP_NAME, catch: bool = CATCH_DEFAULT) -> ToolResult:
        """Start an app by its manifest: the 3DS-MCP test app by default, or any app with an accepted manifest that the console
        lists as installed by the link (n3ds_title_install). The link starts the debugger when it is off.

        Needs link_launch_app (a launch is not an attach, so gdb_attach is not required). OK only when
        the app shows up in the process list; a launch that never shows up is UNKNOWN and latches.

        catch=true keeps the debugger attached: a crash is caught instead of Luma's crash screen; opt-in until the H3 sitting.
        """
        async def run() -> ToolResult:
            if catch and radio_off is not None and radio_off():  # R1.8: wireless off cannot be caught
                raise Refused(Reason.CATCH_WIRELESS_OFF, "crash catch off: wireless off; launch without catch, or wait for the radio")
            manifest = await check_launchable(client, arming, link_hooks, session, app)
            if session is not None and session.gdb_skipped:  # full control: no debugger at all (``launch_needs_no_debugger``)
                pid = await arming.launch_unwatched(session, manifest)
                return ok(f"{manifest.process_name} running (read as the running title; no debugger)", **({"pid": pid} if pid else {}))
            proc = await arming.launch(session, manifest, catch=catch)
            note = client.catch_note
            where = " (caught)" if catch and not note and client.catch_session is not None else ""
            return ok(f"{manifest.process_name} running{where}" + (f"; {note}" if note else ""), pid=proc.pid)

        return await _mapped(run(), session, client, app)

    def peek_budget(args: Mapping[str, Any]) -> ToolBudget:
        names = args.get("names")
        count = len(names) if isinstance(names, (list, tuple)) else 1
        per_read = calibration.param("halt_budget_s") + calibration.param("rsp_timeout_s")
        # + one rsp_timeout_s: the osdata trip of the hello rule (``_require_hello``), made when the boot file is in the probe tree (review m5)
        return ToolBudget.of(10.0 + 30.0 + max(1, count) * per_read + calibration.param("rsp_timeout_s"))

    def peek_plan(app: str, names: list[str]) -> list[tuple[str, str, int]]:
        """Everything about a peek decidable without the console: the names, the manifest, the hush window of a probe
        manifest (PROBE_HUSHED, no packet) and each name's declared size and type. ``Refused`` otherwise."""
        if not names or len(names) > PEEK_MAX_NAMES or len(set(names)) != len(names):
            raise Refused(Reason.BAD_ARGUMENT, f"give 1 to {PEEK_MAX_NAMES} distinct symbol names")
        manifest = client.resolve_target(app)
        if getattr(manifest, "probe", False):
            if hush_check is None:
                raise Refused(Reason.PROBE_ABSENT, f"manifest {manifest.name} has a probe but the probe service is not wired to n3ds_peek")
            hush_check(manifest)  # PROBE_HUSHED while a hush window (a precautionary one included) is open; no packet
        plan: list[tuple[str, str, int]] = []
        for name in names:
            declared = next((d for d in getattr(manifest, "symbols", ()) if d.name == name), None)
            if declared is None or not declared.size:
                raise Refused(Reason.BAD_ARGUMENT, f"{name!r} is not a symbol of manifest {manifest.name} with a declared size")
            kind = getattr(declared, "type", "") or "bytes"
            try:
                plan.append((name, kind, peek_length(kind, declared.size)))
            except ValueError as exc:
                raise Refused(Reason.BAD_ARGUMENT, f"{name}: {exc}") from exc
        return plan

    def peek_precheck(args: Mapping[str, Any]) -> None:
        names = args.get("names")
        peek_plan(str(args.get("app", "")), list(names) if isinstance(names, (list, tuple)) else [])

    async def n3ds_peek(session: GateSession, app: str, names: list[str]) -> ToolResult:
        """Read up to 16 declared variables of a manifest app by name (typed: u8..u64, i8..i64, f32, char[n], bytes), one
        boot-file read for all, each variable in its own short halt of the app. Reads only; every region and build check
        of n3ds_read applies per chunk. Needs no probe in the app."""
        plan = peek_plan(app, names)

        async def run() -> ToolResult:
            boot, _text = await client.read_boot(app)  # one boot read for all names
            values: dict[str, Any] = {}
            halts: list[float] = []
            for name, kind, length in plan:
                raw = await client.read_symbol_span(app, name, 0, length, boot=boot)
                values[name] = {"type": kind, "value": decode_typed(kind, raw), "hex": raw.hex()}
                if client.last_read is not None:
                    halts.append(round(client.last_read.halt_s, 3))
            return ok(f"{len(values)} values from {app}", values=values, halt_s=halts)

        return await _mapped(run(), session, client, app)


    # ---- the catch tools (KIT-PLAN K1-B) ----------------------------------------------------------------------------
    def log_body(live: Any, kind: str, tail: int, since: int) -> tuple[str, list[str]]:
        rows = live.log.lines(kind, tail, since)
        line = live.status_line()
        if live.ended is None:  # the state is what was last heard, not a question asked now
            line += f"; last heard from the console {presence.age_words(live.heard_age_s())} ago"
        head = [line]
        summary = live.last_summary
        if summary:
            head.append(f"last stop: {summary.get('kind')} signal {summary.get('signal')} thread {summary.get('thread')} pc {summary.get('pc', 0):#x}")
            head += [f"  frame {i}: {frame}" for i, frame in enumerate(summary.get("frames", []))]
        body = [f"{r['n']} {r['kind']}: {r['text']}" for r in rows]
        return safe_lines(head + body), body

    async def n3ds_catch_log(session: GateSession, kind: str = "all", tail: int = 200, since: int = 0) -> ToolResult:
        """Read the caught app's log without sending a packet: the session state, the last stop (kind, function and line, up to 8
        frames) and the lines (kind: all, stdout, debug, stops; tail 1 to 2,000; since a line number). After a loss it answers that loss
        once as UNKNOWN (with the log), then shows the log. Long hex runs are never shown; the local log file keeps the raw text."""
        if kind not in CATCH_LOG_KINDS or not 1 <= tail <= CATCH_LOG_TAIL_MAX or since < 0:
            raise Refused(Reason.BAD_ARGUMENT, f"kind is one of {', '.join(CATCH_LOG_KINDS)}; tail 1 to {CATCH_LOG_TAIL_MAX}; since 0 or more")
        live = client.catch_session
        if live is None:
            raise Refused(Reason.NOT_CAUGHT, "no catch run in this run of the server")
        text, _body = log_body(live, kind, tail, since)
        lost = report_loss(live, text)
        if lost is not None:
            return lost
        if live.ended is not None and live.ended.why.startswith("lost"):
            text = safe_lines([f"the catch was lost: {live.ended.why}"]) + "\n" + text  # B1: after the clear the loss line comes first
        return ok(text, tags=[Tag.CATCH_ON.value], state=live.state, ended=None if live.ended is None else live.ended.why, lines=live.log.number, dropped=live.log.dropped)

    async def n3ds_catch_end(session: GateSession, kill_if_stopped: bool = False) -> ToolResult:
        """End the caught run: a running app is detached (checked), a stopped one only with kill_if_stopped=true (vKill, needs gdb_kill;
        the process must then be gone from the list). An app stopped on its own svcBreak is stepped past first (m, Hg, Pf, Hg, g, c, a 0.3 s
        watch, the z clears, then D). A stopped next-app app with kill_if_stopped is REFUSED close_from_home before any detach (a detach would resume it
        and no close can follow; let it run first). The budget is ``catch_end_budget_s``
        (8 RSP timeouts plus 1 s; on the link the close route and the DISARM step too). The DISARM the link owes is sent once, here."""
        live = client.catch_session
        if live is None and not arming.left_on and not arming.armed:
            raise Refused(Reason.NOT_CAUGHT, "no catch run in this run of the server")
        if live is not None and live.ended is None and kill_if_stopped and not kill_allowed(live, calibration):
            raise Refused(Reason.FLAG_OFF, "kill_if_stopped needs the gdb_kill flag; set it in the calibration, or end a stopped catch with the console's power button (n3ds_reboot is refused while the catch lives)")
        return await end_catch_forced(client, arming, session, kill_if_stopped=kill_if_stopped)

    def hang_budget(args: Mapping[str, Any]) -> ToolBudget:
        seconds = args.get("seconds", 10)
        shots = 2 * hang.shot_deadline_s() if hang is not None and args.get("source", "auto") in SHOT_SOURCES else 0.0  # two shots may be taken
        return ToolBudget.of((seconds if isinstance(seconds, int) and SECONDS_MIN <= seconds <= SECONDS_MAX else SECONDS_MAX) + BUDGET_EXTRA_S + shots)

    async def n3ds_hang_check(session: GateSession, seconds: int = 10, source: str = "auto") -> ToolResult:
        """Is the caught app hung? Watches it for `seconds` (2 to 120): the probe's frame counter (and the helper's GPU-hang marker) when the app
        has a probe, else two screenshots compared by what changed on screen (source: auto, shots, stream, probe). Moving: answers "alive" (also "asleep by override" while n3ds_probe_override holds the app's lid closed with sleep). Not moving:
        interrupts the app, reads every thread's registers and stack, answers "hung" with each thread's pc and symbolized backtrace (a frame's
        [guessed], [fp] or [lr] mark says how the unwinder found it), saves the full report in the run folder, and lets the app continue. It never kills
        the app. Needs a live catch run (n3ds_launch catch=true or n3ds_catch_attach); a catch that is already stopped on a fault is read with n3ds_catch_log."""
        if not isinstance(seconds, int) or isinstance(seconds, bool) or not SECONDS_MIN <= seconds <= SECONDS_MAX or source not in SOURCES:
            raise Refused(Reason.BAD_ARGUMENT, f"seconds is {SECONDS_MIN} to {SECONDS_MAX}; source is one of {', '.join(SOURCES)}")
        live = client.catch_session
        if live is None:
            raise Refused(Reason.HANG_NOT_CAUGHT, "no catch run in this run of the server")
        lost = report_loss(live, safe_lines([live.status_line()]))
        if lost is not None:
            return lost
        if live.ended is not None:
            raise Refused(Reason.HANG_NOT_CAUGHT, f"the catch run has ended ({live.ended.why})")
        if live.state == "stopped":
            raise Refused(Reason.CATCH_STOPPED, f"{live.name} is already stopped ({live.kind or 'a stop'}): read it with n3ds_catch_log")
        if hang is None:
            raise Refused(Reason.BAD_ARGUMENT, "this server has no probe or screenshot service for the hang check")

        def hushed() -> None:
            """S1: no halt in a hush window (PLAN P3), as n3ds_peek: checked before the watch and again before the interrupt."""
            manifest = client.resolve_target(live.name)
            if hush_check is not None and getattr(manifest, "probe", False):
                hush_check(manifest)

        async def run() -> ToolResult:
            hushed()
            try:
                verdict = await watch(hang, session, live.name, seconds, source)
            except SourceUnavailable as exc:
                raise Refused(Reason.BAD_ARGUMENT, f"source {source} cannot be used: {exc}") from None
            except SourceFailed as exc:
                return failed(exc.reason, exc.text)
            if verdict.alive:
                extra = {} if verdict.stalls is None else {"gpu_stalls": verdict.stalls}
                return ok(safe_lines([verdict.text, *verdict.notes]), tags=[Tag.CATCH_ON.value], hung=False, source=verdict.source, **extra)
            # N-4: like the B2 branch below, this may latch a second time (conservative, accepted); report_loss knows those cases
            if live.ended is not None and live.ended.why.startswith("lost"):  # N-c: a loss during the watch is UNKNOWN as one after the snapshot
                raise Unknown(Reason.CATCH_LOST, f"the catch was lost while the check ran ({live.ended.why})")
            if live.ended is not None or live.state == "stopped":  # the app crashed or ended while we watched: that stop is the news
                return failed(Reason.CATCH_STOPPED, f"{live.name} {'ended' if live.ended is not None else 'stopped'} while the check ran ({live.ended.why if live.ended is not None else live.kind or 'a stop'}): read it with n3ds_catch_log")  # N4
            hushed()
            left = getattr(session, "time_left_s", None)
            if left is not None and left() < SNAPSHOT_RESERVE_S:  # B1: nothing is sent unless the reads and the continue fit in what is left
                return failed(Reason.DEADLINE, f"the watch used the budget: under {SNAPSHOT_RESERVE_S:.0f} s are left to read the threads, so the app was not interrupted; ask again")
            taken = await live.snapshot_interrupted()
            # N-4: may latch a second time or after the resume proof showed the app moved (conservative, accepted)
            if live.ended is not None:  # B2: a session lost (or ended) mid-snapshot is never an OK "hung"
                if live.ended.why.startswith("lost"):
                    raise Unknown(Reason.CATCH_LOST, f"the catch was lost while the threads were read ({live.ended.why})")
                return failed(Reason.CATCH_STOPPED, f"{live.name} ended while the threads were read ({live.ended.why})")
            if taken is None or live.state == "stopped":  # N-a: a stop seen while the threads were read is never an OK "hung"
                return failed(Reason.CATCH_STOPPED, f"{live.name} stopped on {live.kind} while the check ran: read it with n3ds_catch_log")
            stop, threads = taken
            rows = thread_report(stop, threads, live.hook_frames)
            live.hangs += 1
            name = save_report(live._run_dir, verdict, stop, threads, rows)  # noqa: SLF001 - the session's own run folder
            live.log.add("note", f"hang check: hung ({verdict.source}); {len(rows)} thread(s)")
            lines = [*format_report(verdict, rows), *verdict.notes]
            if live._symbolize is None or not any(row.get("frames") for row in rows):  # noqa: SLF001 - N6: no hook, or one still loading or failed
                lines.append("no symbols for this app (none, still loading, or not loaded): pcs are shown without function names")
            return ok(safe_lines(lines), tags=[Tag.CATCH_ON.value], hung=True, source=verdict.source, threads=len(rows), file=name)

        return await _mapped(run(), session, client, live.name)

    def attach_budget(_args: Mapping[str, Any]) -> ToolBudget:
        rsp = calibration.param("rsp_timeout_s")
        return ToolBudget.of(CATCH_ATTACH_START_S + (LAUNCH_APPEAR_FACTOR + 4) * rsp + (LINK_STEP_S if link_hooks is not None else 0.0))

    async def n3ds_catch_attach(session: GateSession, app: str, start: list[dict[str, Any]]) -> ToolResult:
        """Catch an app the AI starts itself (a HOME tap, a sequence): lists the processes, plays the start steps (the same list
        n3ds_sequence takes, 10 s at most), waits for a NEW process of the app's manifest, and attaches to it with the catch kept.
        An app that ran before the start steps is never attached."""
        manifest = client.attach_precheck(app)
        if play is None:
            raise Refused(Reason.BAD_ARGUMENT, "this server has no input service to play the start steps")
        if not start:
            raise Refused(Reason.BAD_ARGUMENT, "start: the steps that start the app (the same list n3ds_sequence takes)")

        async def run() -> ToolResult:
            if radio_off is not None and radio_off():  # R1.8
                raise Refused(Reason.CATCH_WIRELESS_OFF, "crash catch off: wireless off; wait for the radio")
            before = frozenset(p.pid for p in await client.processes())
            played = await play(session, start)
            if played.is_error:
                return played
            deadline = anyio.current_time() + LAUNCH_APPEAR_FACTOR * calibration.param("rsp_timeout_s")
            while True:
                fresh = [p for p in await client.processes() if normalise(p.name) == normalise(manifest.process_name) and p.pid not in before]
                if fresh:
                    break
                if anyio.current_time() >= deadline:
                    return failed(Reason.GDB_UNAVAILABLE, f"no new {manifest.process_name} process appeared after the start steps")
                await anyio.sleep(LAUNCH_POLL_S)
            proc = await arming.attach(session, manifest, before)
            return ok(f"{manifest.process_name} attached and continued (caught)", pid=proc.pid)

        return await _mapped(run(), session, client, app)

    def reasons(*items: Reason) -> frozenset[Reason]:
        return frozenset(items)

    return [
        ToolSpec("n3ds_processes", n3ds_processes, Kind.CONSOLE, n3ds_processes.__doc__ or "", op_budget(3), needs_gdb=True),
        ToolSpec("n3ds_read", n3ds_read, Kind.CONSOLE, n3ds_read.__doc__ or "", halt_read_budget, needs_gdb=True, requires_flag="gdb_attach", reasons=CATCH_READ_REASONS),
        ToolSpec("n3ds_clock_refresh", n3ds_clock_refresh, Kind.CONSOLE, n3ds_clock_refresh.__doc__ or "", halt_read_budget, needs_gdb=True, requires_flag="gdb_attach"),
        ToolSpec("n3ds_kill", n3ds_kill, Kind.CONSOLE, n3ds_kill.__doc__ or "", kill_budget, needs_gdb=True, requires_flag=("gdb_attach", "gdb_kill"), reasons=reasons(Reason.CATCH_LIVE, Reason.CLOSE_FROM_HOME)),
        ToolSpec("n3ds_launch", n3ds_launch, Kind.CONSOLE, n3ds_launch.__doc__ or "", op_budget(4), needs_gdb=True, gdb_skip=launch_needs_no_debugger, requires_flag="link_launch_app",
                 reasons=reasons(Reason.CATCH_STOPPED, Reason.CATCH_UNREADY, Reason.CATCH_WIRELESS_OFF, *LOST)),
        ToolSpec("n3ds_peek", n3ds_peek, Kind.CONSOLE, n3ds_peek.__doc__ or "", peek_budget, needs_gdb=True, requires_flag="gdb_attach", precheck=peek_precheck, reasons=CATCH_READ_REASONS),
        ToolSpec("n3ds_catch_log", n3ds_catch_log, Kind.CONSOLE, n3ds_catch_log.__doc__ or "", op_budget(1), needs_gdb=True, reasons=reasons(Reason.NOT_CAUGHT, *LOST)),
        ToolSpec("n3ds_catch_end", n3ds_catch_end, Kind.CONSOLE, n3ds_catch_end.__doc__ or "", lambda _args: ToolBudget.of(catch_end_budget_s(calibration, link_hooks)), needs_gdb=True,
                 reasons=reasons(Reason.NOT_CAUGHT, Reason.CATCH_STOPPED, Reason.CLOSE_FROM_HOME, *LOST)),
        ToolSpec("n3ds_hang_check", n3ds_hang_check, Kind.CONSOLE, n3ds_hang_check.__doc__ or "", hang_budget, needs_gdb=True,
                 reasons=reasons(Reason.HANG_NOT_CAUGHT, Reason.CATCH_STOPPED, Reason.PROBE_HUSHED, Reason.DEADLINE, *LOST)),
        ToolSpec("n3ds_catch_attach", n3ds_catch_attach, Kind.CONSOLE, n3ds_catch_attach.__doc__ or "", attach_budget, needs_gdb=True, requires_flag="gdb_attach",
                 reasons=reasons(Reason.CATCH_ATTACH_OLD, Reason.CATCH_LIVE, Reason.CATCH_STOPPED, Reason.CATCH_WIRELESS_OFF, Reason.CATCH_UNREADY, *LOST)),
    ]  # fmt: skip
