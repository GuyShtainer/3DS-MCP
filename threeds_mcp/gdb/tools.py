"""The GDB tools (PLAN 3.5): ``n3ds_processes``, ``n3ds_read``, ``n3ds_clock_refresh``, ``n3ds_kill``, ``n3ds_launch``.

Every one is a console tool behind gate step 7. ``Refused`` and ``Unknown`` pass up to the gate; a
``GdbError`` ends the tool as ``FAILED`` (the console ended in a known state), a ``HaltExpired`` carries
the halt time.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from threeds_mcp.gdb.client import GdbClient, GdbError, HaltExpired
from threeds_mcp.server.deadlines import ToolBudget, read_budget
from threeds_mcp.server.facade import ClockSample, Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.testapp import TEST_APP_NAME

NTP_TO_UNIX_S = 2_208_988_800  # osGetTime counts milliseconds from 1900-01-01
FRAME_PERIOD_MS = 17.0  # g_ms is written once per frame, so a read can be up to one frame stale
MAX_U32_WORDS = 16


def clock_offset_ms(g_ms: int, host_unix_s: float) -> float:
    """Console time minus host time in ms, from the app's low-32-bit ``osGetTime`` copy and the host wall time.

    The difference is taken modulo 2**32 and mapped to the signed range, which is right while the two clocks
    are within ~24 days of each other.
    """
    host_ms = (host_unix_s + NTP_TO_UNIX_S) * 1000.0
    return (g_ms - host_ms + 2**31) % 2**32 - 2**31


async def _mapped(call: Awaitable[ToolResult]) -> ToolResult:
    try:
        return await call
    except HaltExpired as exc:
        return failed(Reason.DEADLINE, str(exc), halt_s=round(exc.halt_s, 3), process_running=exc.process_running)
    except GdbError as exc:
        return failed(exc.reason, str(exc))


def build_gdb_tools(console: Console, client: GdbClient) -> list[ToolSpec]:
    """The tool specs, bound to ``client`` (which must also be ``console.gdb`` for gate step 7)."""
    calibration = console.calibration

    def halt_read_budget(_args: Mapping[str, Any]) -> ToolBudget:
        return read_budget(calibration.param("halt_budget_s"))

    def op_budget(multiple: float) -> Callable[[Mapping[str, Any]], ToolBudget]:
        return lambda _args: ToolBudget.of(multiple * calibration.param("rsp_timeout_s"))

    async def n3ds_processes(session: GateSession) -> ToolResult:
        """List the processes Luma reports (pid and 8-character name). Does not attach to anything."""
        async def run() -> ToolResult:
            found = await console.gdb.processes()
            return ok(f"{len(found)} processes", processes=[{"pid": p.pid, "name": p.name} for p in found])

        return await _mapped(run())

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

        return await _mapped(run())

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

        return await _mapped(run())

    async def n3ds_kill(session: GateSession, target: str) -> ToolResult:
        """Terminate a manifest process that this server attached or launched.

        Needs BOTH gdb_attach and gdb_kill (kill attaches first, re-checks the pid still has the expected
        name, then sends k). OK only when the process is gone from the process list afterwards.
        """
        async def run() -> ToolResult:
            gone = await client.kill(target)
            if gone:
                return ok(f"{target} terminated")
            return failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list after k")

        return await _mapped(run())

    async def n3ds_launch(session: GateSession) -> ToolResult:
        """Start the 3DS-MCP test app (the only title this tool can launch).

        Needs gdb_launch_vrun (vRun is a launch, not an attach, so gdb_attach is not required). OK only when
        the app shows up in the process list; a launch that never shows up is UNKNOWN and latches.
        """
        async def run() -> ToolResult:
            proc = await client.launch()
            return ok(f"{TEST_APP_NAME} running", pid=proc.pid)

        return await _mapped(run())

    return [
        ToolSpec("n3ds_processes", n3ds_processes, Kind.CONSOLE, n3ds_processes.__doc__ or "", op_budget(3), needs_gdb=True),
        ToolSpec("n3ds_read", n3ds_read, Kind.CONSOLE, n3ds_read.__doc__ or "", halt_read_budget, needs_gdb=True, requires_flag="gdb_attach"),
        ToolSpec("n3ds_clock_refresh", n3ds_clock_refresh, Kind.CONSOLE, n3ds_clock_refresh.__doc__ or "", halt_read_budget, needs_gdb=True, requires_flag="gdb_attach"),
        ToolSpec("n3ds_kill", n3ds_kill, Kind.CONSOLE, n3ds_kill.__doc__ or "", op_budget(4), needs_gdb=True, requires_flag="gdb_kill"),
        ToolSpec("n3ds_launch", n3ds_launch, Kind.CONSOLE, n3ds_launch.__doc__ or "", op_budget(4), needs_gdb=True, requires_flag="gdb_launch_vrun"),
    ]  # fmt: skip
