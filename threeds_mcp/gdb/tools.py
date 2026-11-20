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

from threeds_mcp.gdb.client import GdbClient, GdbError, HaltExpired
from threeds_mcp.server.deadlines import ToolBudget, read_budget
from threeds_mcp.server.facade import ClockSample, Console, Manifest
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, Unknown, failed, ok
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
G_FRAME_GAP_S = 0.1  # the resume proof: two frame-counter reads this far apart (PLAN 3.7's g_frame rule)
RESUME_PROOF_LIMIT_S = 10.0  # the proof runs shielded (it may outlive the tool's deadline) but never longer than this


LINK_STEP_S = 40.0  # the time the link's ARM or DISARM and the title-list read add to a launch or a kill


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


async def _frame_frozen_reason(client: GdbClient, target: str) -> str:
    """Empty when ``target``'s frame counter advances across two reads; else why it is not proven running."""
    try:
        symbol = client.resolve_target(target).frame_symbol
        if not symbol:
            return f"{target} has no frame counter in its manifest"
        first = await client.read(target, symbol, 4)
        await anyio.sleep(G_FRAME_GAP_S)
        second = await client.read(target, symbol, 4)
    except (Refused, Unknown, GdbError, OSError, TimeoutError) as exc:
        return f"its frame counter could not be read ({type(exc).__name__}: {exc})"
    if first == second:
        return f"{symbol} did not advance"
    return ""


async def _after_halt_expiry(session: GateSession, client: GdbClient, target: str, exc: HaltExpired) -> ToolResult:
    """FAILED deadline when the frame counter proves ``target`` runs again, else raise ``Unknown`` (the gate latches)."""
    async with session.shielded(RESUME_PROOF_LIMIT_S) as bound:
        why = await _frame_frozen_reason(client, target)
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


def build_gdb_tools(console: Console, client: GdbClient, hush_check: Callable[[Manifest], None] | None = None,
                    link_hooks: LinkHooks | None = None) -> list[ToolSpec]:
    """The tool specs, bound to ``client`` (which must also be ``console.gdb`` for gate step 7). ``hush_check`` is
    ``ProbeService.check_hush``: ``n3ds_peek`` of a manifest with a ``probe`` is refused PROBE_HUSHED in a hush window (a GDB
    halt is forbidden in a timed window, PLAN P3); the wiring passes it, and without it a probe manifest is refused."""
    calibration = console.calibration

    armed_by_link: set[str] = set()  # manifest names whose debugger the LINK started (state 1): the one DISARM after their kill

    def halt_read_budget(_args: Mapping[str, Any]) -> ToolBudget:
        return read_budget(calibration.param("halt_budget_s"))

    def op_budget(multiple: float) -> Callable[[Mapping[str, Any]], ToolBudget]:
        extra = LINK_STEP_S if link_hooks is not None else 0.0
        return lambda _args: ToolBudget.of(multiple * calibration.param("rsp_timeout_s") + extra)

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
        """Terminate a manifest process that this server attached or launched.

        Needs BOTH gdb_attach and gdb_kill (kill attaches first, re-checks the pid still has the expected
        name, then sends k). OK only when the process is gone from the process list afterwards. When the link started the
        debugger for that process's launch, the link stops it again (one DISARM, never for a debugger started by hand).
        """
        async def run() -> ToolResult:
            gone = await client.kill(target)
            if not gone:
                return failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list after k")
            name = client.resolve_target(target).name
            if link_hooks is not None and name in armed_by_link:
                armed_by_link.discard(name)  # one DISARM per arm, whatever it answers
                note = await link_hooks.disarm(session)
                return ok(f"{target} terminated" + (f"; {note}" if note else "; the debugger the link started is off"))
            return ok(f"{target} terminated")

        return await _mapped(run(), session, client, target)

    async def n3ds_launch(session: GateSession, app: str = TEST_APP_NAME) -> ToolResult:
        """Start an app by its manifest: the 3DS-MCP test app by default, or any app with an accepted manifest that the console
        lists as installed by the link (n3ds_title_install). The link starts the debugger when it is off.

        Needs gdb_launch_vrun (vRun is a launch, not an attach, so gdb_attach is not required). OK only when
        the app shows up in the process list; a launch that never shows up is UNKNOWN and latches.
        """
        async def run() -> ToolResult:
            manifest = client.resolve_target(app)
            if manifest.process_name != TEST_APP_NAME:
                if link_hooks is None:
                    raise Refused(Reason.BAD_ARGUMENT, f"{app}: only the test app can be launched without the link")
                if not await link_hooks.owned(session, manifest.title_id.upper()):
                    raise Refused(Reason.BAD_ARGUMENT, f"{app}: the console does not list {manifest.title_id.upper()} as installed by the link")
            started = False
            if link_hooks is not None:
                started = await link_hooks.arm(session)
            try:
                proc = await client.launch(manifest.name if manifest.process_name != TEST_APP_NAME else TEST_APP_NAME)
            except Unknown:
                if started:
                    armed_by_link.add(manifest.name)  # the app may be running: the kill still owes the DISARM
                raise
            except BaseException:
                if started:
                    with anyio.CancelScope(shield=True):
                        await link_hooks.disarm(session)  # type: ignore[union-attr]
                raise
            if started:
                armed_by_link.add(manifest.name)
            return ok(f"{manifest.process_name} running", pid=proc.pid)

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

    return [
        ToolSpec("n3ds_processes", n3ds_processes, Kind.CONSOLE, n3ds_processes.__doc__ or "", op_budget(3), needs_gdb=True),
        ToolSpec("n3ds_read", n3ds_read, Kind.CONSOLE, n3ds_read.__doc__ or "", halt_read_budget, needs_gdb=True, requires_flag="gdb_attach"),
        ToolSpec("n3ds_clock_refresh", n3ds_clock_refresh, Kind.CONSOLE, n3ds_clock_refresh.__doc__ or "", halt_read_budget, needs_gdb=True, requires_flag="gdb_attach"),
        ToolSpec("n3ds_kill", n3ds_kill, Kind.CONSOLE, n3ds_kill.__doc__ or "", op_budget(4), needs_gdb=True, requires_flag=("gdb_attach", "gdb_kill")),
        ToolSpec("n3ds_launch", n3ds_launch, Kind.CONSOLE, n3ds_launch.__doc__ or "", op_budget(4), needs_gdb=True, requires_flag="gdb_launch_vrun"),
        ToolSpec("n3ds_peek", n3ds_peek, Kind.CONSOLE, n3ds_peek.__doc__ or "", peek_budget, needs_gdb=True, requires_flag="gdb_attach", precheck=peek_precheck),
    ]  # fmt: skip
