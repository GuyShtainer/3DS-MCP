"""``n3ds_wait_value`` (AT3, mcp-353): wait for a declared integer variable of a manifest app, with no crash catch.

It polls like ``n3ds_peek`` (one boot read, then one checked halt-and-read of the symbol per poll) and compares like
``n3ds_wait_for_global`` (``wait_met``, the same gap rule). Each read stops the app, so the gap between polls is at least
``HALT_SHARE`` times the longest halt seen. Nothing is cached: every read keeps its own region and build checks.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import anyio

from threeds_mcp.gdb.client import GdbError, HaltExpired
from threeds_mcp.gdb.comeback import _pid_of
from threeds_mcp.gdb.inspect import (
    HALT_FLOOR_FIRST_S,
    HALT_FLOOR_NEXT_S,
    HALT_SHARE,
    WAIT_OPS,
    WAIT_TIMEOUT_MAX_S,
    wait_met,
)
from threeds_mcp.gdb.tools import CATCH_READ_REASONS, _mapped, decode_typed, peek_length
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

WAIT_TIMEOUT_MIN_S = 1.0
POLL_MS_MIN, POLL_MS_MAX = 400, 5000
_LIST_TRIPS = 3  # ``n3ds_processes`` budgets three round trips of the RSP timeout for one list
INT_BITS = {"u8": 8, "u16": 16, "u32": 32, "u64": 64, "i8": 8, "i16": 16, "i32": 32, "i64": 64}


def value_range(kind: str) -> tuple[int, int]:
    """The smallest and largest whole number of an integer type of ``INT_BITS``."""
    bits = INT_BITS[kind]
    return (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if kind.startswith("i") else (0, (1 << bits) - 1)


def check_numbers(op: str, value: Any, timeout_s: Any, poll_ms: Any) -> None:
    """``Refused(bad_argument)`` unless ``op`` is known, ``timeout_s`` is 1 to 120 and ``poll_ms`` is 400 to 5000."""
    if op not in WAIT_OPS:
        raise Refused(Reason.BAD_ARGUMENT, f"op is one of {', '.join(WAIT_OPS)}")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not WAIT_TIMEOUT_MIN_S <= timeout_s <= WAIT_TIMEOUT_MAX_S:
        raise Refused(Reason.BAD_ARGUMENT, f"timeout_s is {WAIT_TIMEOUT_MIN_S:g} to {WAIT_TIMEOUT_MAX_S:g}")
    if isinstance(poll_ms, bool) or not isinstance(poll_ms, int) or not POLL_MS_MIN <= poll_ms <= POLL_MS_MAX:
        raise Refused(Reason.BAD_ARGUMENT, f"poll_ms is {POLL_MS_MIN} to {POLL_MS_MAX}")
    if op != "changed" and (isinstance(value, bool) or not isinstance(value, int)):
        raise Refused(Reason.BAD_ARGUMENT, "value is a whole number")


def build_wait_value_tool(
    client: Any,
    calibration: Any,
    *,
    hush_check: Callable[[Any], None] | None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> list[ToolSpec]:
    """The one tool, bound to ``client`` (a ``GdbClient``). ``hush_check`` is ``ProbeService.check_hush``; ``clock`` and ``sleep``
    are the wait's time (tests give a fake one)."""

    def budget(args: Mapping[str, Any]) -> ToolBudget:
        timeout = args.get("timeout_s", 10)
        wait = float(timeout) if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 0 < timeout <= WAIT_TIMEOUT_MAX_S else WAIT_TIMEOUT_MAX_S
        per_read = calibration.param("halt_budget_s") + calibration.param("rsp_timeout_s")
        rsp = calibration.param("rsp_timeout_s")
        return ToolBudget.of(wait + 10.0 + 30.0 + per_read + rsp + 2 * _LIST_TRIPS * rsp)  # the process list before and after

    def quiet(manifest: Any) -> None:
        """PROBE_HUSHED while a hush window is open (no packet), as ``n3ds_peek``."""
        if getattr(manifest, "probe", False):
            if hush_check is None:
                raise Refused(Reason.PROBE_ABSENT, f"manifest {manifest.name} has a probe but the probe service is not wired to n3ds_wait_value")
            hush_check(manifest)

    def plan(app: str, name: str, op: str, value: Any, timeout_s: Any, poll_ms: Any) -> tuple[Any, str, int]:
        """(manifest, type, length) once every argument and the symbol's declaration are checked; ``Refused`` otherwise."""
        check_numbers(op, value, timeout_s, poll_ms)
        manifest = client.resolve_target(app)
        quiet(manifest)
        declared = next((d for d in getattr(manifest, "symbols", ()) if d.name == name), None)
        if declared is None or not declared.size:
            raise Refused(Reason.BAD_ARGUMENT, f"{name!r} is not a symbol of manifest {manifest.name} with a declared size")
        kind = getattr(declared, "type", "") or "bytes"
        if kind not in INT_BITS:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} has type {kind}: n3ds_wait_value takes {', '.join(INT_BITS)}; use n3ds_peek")
        try:
            length = peek_length(kind, declared.size)
        except ValueError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"{name}: {exc}") from exc
        low, high = value_range(kind)
        if op != "changed" and not low <= value <= high:
            raise Refused(Reason.BAD_ARGUMENT, f"value {value} does not fit {kind} ({low} to {high})")
        return manifest, kind, length

    def precheck(args: Mapping[str, Any]) -> None:
        plan(str(args.get("app", "")), str(args.get("name", "")), str(args.get("op", "eq")), args.get("value", 0),
             args.get("timeout_s", 10), args.get("poll_ms", 1000))  # fmt: skip

    async def pid_now(process_name: str) -> tuple[bool, int | None]:
        """(the list was read, the app's pid or None). The list halts nothing. Two processes of that name prove nothing."""
        try:
            return True, _pid_of(await client.processes(), process_name)
        except HaltExpired:
            raise
        except (GdbError, Refused, TimeoutError, OSError):
            return False, None

    def unproven_run(why: str, **data: Any) -> ToolResult:
        return failed(Reason.EXPECT_FAILED, why, **data)

    async def n3ds_wait_value(
        session: GateSession, app: str, name: str, op: str = "eq", value: int = 0, timeout_s: float = 10, poll_ms: int = 1000
    ) -> ToolResult:
        """Wait until a declared integer variable (u8 to u64, i8 to i64) of a manifest app meets a condition, without a crash catch.
        op: eq, ne, ge, le (against `value`) or changed (differs from the first read). timeout_s 1 to 120, poll_ms 400 to 5000. Each
        read halts the app for a moment, so the gap between polls is at least 10 times the longest halt (0.6 s before the first
        halt is measured, then 0.4 s). Reads only. Met: OK with value, first, already (true when it was met at the first read, so it may predate
        your action), polls, waited_ms. Time over: FAILED wait_timeout with last_value. The app gone, or a quiet window opening, after a
        read was made: FAILED with last_value and polls, never REFUSED. The app's process id is read before the first poll and
        again when the condition is met: another id (another run of the app), none, or no list is FAILED. Any other type (char[n], bytes, f32): REFUSED, use n3ds_peek."""
        manifest, kind, length = plan(app, name, op, value, timeout_s, poll_ms)

        async def run() -> ToolResult:
            boot, _text = await client.read_boot(app)
            listed, pid = await pid_now(manifest.process_name)
            if not listed:
                return unproven_run("the process list could not be read, so a match is not proven to be the same run; nothing was polled")
            start = clock()
            deadline = start + timeout_s
            polls, first, last, longest = 0, 0, 0, 0.0
            while True:
                try:
                    quiet(manifest)  # the quiet window may have opened since the last poll
                    raw = await client.read_symbol_span(app, name, 0, length, boot=boot)
                except Refused as exc:
                    if polls == 0:
                        raise  # nothing was sent yet: REFUSED
                    # M4: a halt was already sent, so this is never REFUSED. A gone app is "gdb_unavailable"; a hush window keeps its reason.
                    reason = Reason.GDB_UNAVAILABLE if exc.reason is Reason.BAD_ARGUMENT else exc.reason
                    return failed(reason, f"{exc} (after {polls} poll(s); last read {last})",
                                  last_value=last, polls=polls, waited_ms=round((clock() - start) * 1000), halt_s=round(longest, 3))  # fmt: skip
                polls += 1
                halt = client.last_read.halt_s if client.last_read is not None else 0.0
                longest = max(longest, halt)
                last = decode_typed(kind, raw)
                first = last if polls == 1 else first
                report = {"polls": polls, "waited_ms": round((clock() - start) * 1000), "halt_s": round(longest, 3)}
                if wait_met(op, last, value, first):
                    listed, pid_after = await pid_now(manifest.process_name)
                    if not listed:
                        return unproven_run(f"{name} = {last}, but the process list could not be read: not proven to be the same run",
                                            last_value=last, **report)  # fmt: skip
                    if pid is None or pid_after != pid:
                        return unproven_run(f"{name} = {last}, but this is another run of the app (process id {pid} before, {pid_after} now)",
                                            last_value=last, **report)  # fmt: skip
                    early = " (already true at the first read: it may predate the action)" if polls == 1 else ""
                    return ok(f"{name} = {last} ({op} {value}) after {polls} poll(s){early}", value=last, first=first, already=polls == 1, **report)
                left = deadline - clock()
                if left <= 0:
                    return failed(Reason.WAIT_TIMEOUT, f"{name} never reached the value ({op} {value}); last read {last} after {polls} poll(s)",
                                  last_value=last, **report)  # fmt: skip
                gap = max(poll_ms / 1000.0, HALT_SHARE * longest, HALT_FLOOR_FIRST_S if polls == 1 else HALT_FLOOR_NEXT_S)
                if gap >= left:  # m1: the whole gap does not fit: sleep the time left and end, no read less than a gap after the last
                    await sleep(left)
                    return failed(Reason.WAIT_TIMEOUT, f"{name} never reached the value ({op} {value}); last read {last} after {polls} poll(s)",
                                  last_value=last, **{**report, "waited_ms": round((clock() - start) * 1000)})  # fmt: skip
                await sleep(gap)

        return await _mapped(run(), session, client, app)

    return [
        ToolSpec("n3ds_wait_value", n3ds_wait_value, Kind.CONSOLE, n3ds_wait_value.__doc__ or "", budget, needs_gdb=True,
                 requires_flag="gdb_attach", precheck=precheck, reasons=CATCH_READ_REASONS | {Reason.WAIT_TIMEOUT, Reason.GDB_UNAVAILABLE, Reason.PROBE_HUSHED, Reason.EXPECT_FAILED}),
    ]  # fmt: skip
