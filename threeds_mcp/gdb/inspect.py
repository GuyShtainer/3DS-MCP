"""The read tools of a catch run (KIT-PLAN 2.K6-1): ``n3ds_regs``, ``n3ds_threads``, ``n3ds_backtrace``, ``n3ds_memmap``, ``n3ds_var``,
and K22's ``n3ds_wait_for_global`` (port amendment A5), which polls the same global read.

All group ``all``, console tools behind gate step 7, no flag. They reuse K1's session: its stop registers, interrupt-and-read,
stack read (R2.2) and unwinder. Nothing here writes: the only packets are ``m``, ``g``, ``Hg``, ``qfThreadInfo`` and
``getmemregions``. Every reply passes ``check_no_raw_bytes``; a variable's bytes go to a file in the run folder (R7).
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import anyio

from threeds_mcp.gdb.catch import STACK_READ_MAX, CatchSession
from threeds_mcp.gdb.debugview import DebugSource, DebugView
from threeds_mcp.gdb.rsp import RspError, RspReplyError
from threeds_mcp.gdb.tools import safe_lines
from threeds_mcp.gdb.unwind import unwind
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Failed, Reason, Refused, ToolResult, Unknown, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

VAR_MAX = 4096
INT_SIZES = (1, 2, 4, 8)
_REG_ORDER = [*(f"r{i}" for i in range(13)), "sp", "lr", "pc", "cpsr"]
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")
WAIT_OPS = ("eq", "ne", "ge", "le", "changed")
WAIT_TIMEOUT_MAX_S = 120.0
WAIT_POLL_MS_MIN, WAIT_POLL_MS_MAX = 50, 60_000
HALT_FLOOR_FIRST_S = 0.6  # N4: 10 x the 60 ms bound on one halt, until a halt has been measured
HALT_FLOOR_NEXT_S = 0.4
HALT_SHARE = 10  # the gap is at least this many times the largest halt seen: at most about 10 % of the time halted
READ_REASONS = frozenset({Reason.NOT_CAUGHT, Reason.CATCH_FENCE, Reason.CATCH_STOPPED, Reason.GDB_UNAVAILABLE})


def live_session(client: Any) -> CatchSession:
    """The client's live catch session, else REFUSED ``not_caught``."""
    live = getattr(client, "catch_session", None)
    if live is None or live.ended is not None:
        why = "" if live is None else f" ({live.ended.why})"
        raise Refused(Reason.NOT_CAUGHT, f"no catch run is live{why}")
    return live  # type: ignore[no-any-return]


async def optional_view(debug: DebugSource | None, name: str) -> DebugView | None:
    """The app's symbols when they can be had; None when not (the tools then show raw addresses)."""
    if debug is None:
        return None
    try:
        return await debug.view(name)
    except Refused:
        return None


def describe(view: DebugView | None, address: int) -> str:
    """``0x... function+off (file:line)`` when symbols are known, else the address alone."""
    return view.symbolizer.lookup(address).describe() if view is not None else f"0x{address:08x}"


def need_stopped(live: CatchSession, what: str) -> None:
    """REFUSED ``catch_fence`` while the app runs: registers and stacks exist only at a stop."""
    if live.state != "stopped":
        raise Refused(Reason.CATCH_FENCE, f"{what} need a stopped app: interrupt first with n3ds_hang_check, or stop it at a breakpoint")


async def pick_thread(live: CatchSession, thread: int) -> str:
    """The id (``p<pid>.<tid>``) of thread number ``thread`` (the tid, 0 = the stopped thread)."""
    stop = live.last_stop
    if thread == 0:
        if stop is None or not stop.thread:
            raise Refused(Reason.CATCH_FENCE, "the stop names no thread; give a thread number from n3ds_threads")
        return str(stop.thread)
    if thread < 0:
        raise Refused(Reason.BAD_ARGUMENT, "thread is 0 (the stopped thread) or a thread number from n3ds_threads")
    for tid in await live.list_threads():
        if int(tid.split(".")[1], 16) == thread:
            return tid
    raise Refused(Reason.BAD_ARGUMENT, f"no thread {thread}; n3ds_threads lists them")


def _tid(thread_id: str) -> int:
    return int(thread_id.split(".")[1], 16)


async def resolve_global(debug: DebugSource | None, live: CatchSession, name: str) -> Any:
    """The ELF symbol of the global ``name`` of the caught app, else REFUSED ``elf_mismatch`` / ``not_a_global``."""
    if debug is None:
        raise Refused(Reason.ELF_MISMATCH, "this server has no ELF source")
    view = await debug.view(live.name)
    if name in view.symbols.ambiguous:
        raise Refused(Reason.NOT_A_GLOBAL, f"{name!r} is ambiguous in the ELF")
    symbol = view.symbols.symbols.get(name)
    if symbol is None:
        raise Refused(Reason.NOT_A_GLOBAL, f"{name!r} is not a symbol of the ELF")
    if not is_global(symbol):
        raise Refused(Reason.NOT_A_GLOBAL, f"{name!r} is not a .data or .bss variable (it is {symbol.kind} in {symbol.section})")
    return symbol


BOOT_READ_S = 30.0  # one boot-file read when the build id is not known yet (the link get's own cap, appprobe/transport_link.py)


def wait_met(op: str, now: int, want: int, first: int) -> bool:
    """Whether the read ``now`` meets ``op`` against ``want`` (``changed``: differs from the first read ``first``)."""
    return {"eq": now == want, "ne": now != want, "ge": now >= want, "le": now <= want, "changed": now != first}[op]


def build_inspect_tools(
    client: Any,
    debug: DebugSource | None,
    calibration: Any,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> list[ToolSpec]:
    """The six read tools, bound to ``client`` (a ``GdbClient``), the ELF source and the calibration (``gdb_read_running``).
    ``clock`` and ``sleep`` are the wait tool's time (tests give it a fake one)."""

    def budget(_args: Mapping[str, Any]) -> ToolBudget:
        return ToolBudget.of(4 * calibration.param("rsp_timeout_s") + calibration.param("halt_budget_s") + BOOT_READ_S)

    async def guarded(call: Awaitable[ToolResult]) -> ToolResult:
        try:
            return await call
        except RspError as exc:
            return failed(Reason.GDB_UNAVAILABLE, f"the stub answered badly: {exc}")

    async def n3ds_regs(session: GateSession, thread: int = 0) -> ToolResult:
        """r0-r12, sp, lr, pc and CPSR of a stopped thread of the caught app (thread 0 = the one that stopped), each value
        symbolized when it points into the app's code. Needs a stop: while the app runs it is refused."""
        live = live_session(client)
        need_stopped(live, "registers")

        async def run() -> ToolResult:
            tid = await pick_thread(live, thread)
            regs = await live.thread_registers(tid)
            view = await optional_view(debug, live.name)
            lines = [f"thread {_tid(tid)} ({tid})"]
            for name in _REG_ORDER:
                value = regs.get(name)
                if value is None:
                    continue
                note = ""
                if view is not None and view.in_text(value & ~1) and name != "cpsr":
                    note = " " + describe(view, value).split(" ", 1)[1]
                lines.append(f"{name} = 0x{value:08x}{note}")
            return ok(safe_lines(lines), thread=_tid(tid))

        return await guarded(run())

    async def n3ds_threads(session: GateSession) -> ToolResult:
        """The caught app's threads: id and thread number, the stopped one marked. A running app is halted for the list and
        continued after."""
        live = live_session(client)

        async def run() -> ToolResult:
            ids = await live.while_halted(live.list_threads)
            stopped = live.last_stop.thread if live.last_stop is not None and live.state == "stopped" else ""
            lines = [f"{len(ids)} thread(s)"]
            lines += [f"thread {_tid(t)} ({t})" + (" stopped here" if t == stopped else "") for t in ids]
            return ok(safe_lines(lines), threads=[_tid(t) for t in ids])

        return await guarded(run())

    async def n3ds_backtrace(session: GateSession, thread: int = 0) -> ToolResult:
        """Up to 32 frames of a stopped thread of the caught app, each as address, function and line. Needs a stop: while the
        app runs it is refused."""
        live = live_session(client)
        need_stopped(live, "a backtrace")

        async def run() -> ToolResult:
            tid = await pick_thread(live, thread)
            regs = await live.thread_registers(tid)
            view = await optional_view(debug, live.name)
            if view is None:  # R3.2: no ELF, so no symbols and no walk past frame 0
                pc = regs.get("pc", 0)
                lines = [f"thread {_tid(tid)}: 1 frame (no symbols: a title we did not build)", f"#0 0x{pc:08x}", f"lr = 0x{regs.get('lr', 0):08x}"]
                return ok(safe_lines(lines), frames=1)
            sp = regs.get("sp", 0)
            end = await live.mapping_end(sp) if sp else None
            size = STACK_READ_MAX if end is None else min(STACK_READ_MAX, end - sp)
            stack = await live.read_stack(sp, sp, size, end) if size > 0 else b""
            frames = unwind(regs, stack, cfi=view.cfi, is_code=lambda a: view.in_text(a))
            lines = [f"thread {_tid(tid)}: {len(frames)} frame(s)"]
            for index, frame in enumerate(frames):
                mark = f" [{frame.how}]" if frame.how in ("guessed", "fp", "lr") else ""
                lines.append(f"#{index} {describe(view, frame.pc)}{mark}")
            return ok(safe_lines(lines), frames=len(frames))

        return await guarded(run())

    async def n3ds_memmap(session: GateSession) -> ToolResult:
        """The caught app's memory mappings (start, end, permissions, state) from Luma's getmemregions; says "partial" when Luma
        cut the list. A running app is halted for the question and continued after."""
        live = live_session(client)

        async def run() -> ToolResult:
            found = await live.while_halted(live.memory_regions)
            if found is None:
                return failed(Reason.GDB_UNAVAILABLE, "the stub answered no memory map")
            regions, partial = found
            lines = [f"{len(regions)} mapping(s)" + (" (partial: Luma cut the list, the last rows may be missing)" if partial else "")]
            lines += [f"{r.start:08x}-{r.start + r.length:08x} {r.perms or '---'} {r.state or '?'}" for r in regions]
            return ok(safe_lines(lines), partial=partial, mappings=len(regions))

        return await guarded(run())

    async def n3ds_var(session: GateSession, name: str, offset: int = 0, length: int = 0) -> ToolResult:
        """Read a global (.data or .bss variable) of the caught app by its ELF name. length 0 is the symbol's size (4,096 at most);
        a read past the symbol is refused. The value is shown as an integer for 1, 2, 4 or 8 bytes, else the bytes are saved
        in the run folder. A running app is read by interrupt, or while running when gdb_read_running is on."""
        live = live_session(client)
        if offset < 0 or length < 0 or length > VAR_MAX:
            raise Refused(Reason.BAD_ARGUMENT, f"offset 0 or more; length 0 to {VAR_MAX}")
        symbol = await resolve_global(debug, live, name)
        want = length or min(symbol.size - offset, VAR_MAX)
        if symbol.size < 1 or want < 1 or offset + want > symbol.size:
            raise Refused(Reason.CATCH_FENCE, f"{offset}+{want} is past {name!r} ({symbol.size} bytes)")
        address = symbol.value + offset

        async def run() -> ToolResult:
            if live.state == "running" and calibration.flag("gdb_read_running"):
                data, how = await live.read_running(address, want), "read while running"
            else:
                data, how = await live.read(address, want), "read by interrupt"
            saved = save_hex(live, name, data)
            if len(data) in INT_SIZES:
                value = int.from_bytes(data, "little")
                text = f"{name} = {value} (0x{value:x}), {how}"
            else:
                text = f"{len(data)} bytes saved, {how}"
            extra = {"value": value} if len(data) in INT_SIZES else {}
            return ok(safe_lines([text + (f"; hex in {saved}" if saved else "")]), size=len(data), how=how, **extra)

        return await guarded(run())

    def wait_budget(args: Mapping[str, Any]) -> ToolBudget:
        raw = args.get("timeout_s", 30)
        valid = isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 < raw <= WAIT_TIMEOUT_MAX_S
        timeout = float(raw) if valid else WAIT_TIMEOUT_MAX_S
        return ToolBudget.of(timeout + 4 * calibration.param("rsp_timeout_s") + calibration.param("halt_budget_s"))

    async def n3ds_wait_for_global(
        session: GateSession, symbol: str, value: int, timeout_s: float = 30, op: str = "eq", poll_ms: int = 250
    ) -> ToolResult:
        """Wait until a global (a .data or .bss integer of 1, 2, 4 or 8 bytes, by its ELF name) of the caught app meets op against
        value (op eq, ne, ge, le, or changed from the first read, value then ignored; ge and le compare the raw unsigned value); timeout_s 1 to 120. Reads like n3ds_var and
        never writes: while running when gdb_read_running is on, else by interrupt (the app halts for each read: the gap between
        reads is at least 600 ms, then at least 10 times the longest halt seen, and the halted ms are reported). It holds the
        console for the whole wait, so input must come from a script armed before. FAILED wait_timeout names the last value read."""
        if op not in WAIT_OPS:
            raise Refused(Reason.BAD_ARGUMENT, f"op is one of {', '.join(WAIT_OPS)}")
        if isinstance(timeout_s, bool) or not 1 <= timeout_s <= WAIT_TIMEOUT_MAX_S:
            raise Refused(Reason.BAD_ARGUMENT, f"timeout_s is 1 to {WAIT_TIMEOUT_MAX_S:g}")
        if isinstance(poll_ms, bool) or not WAIT_POLL_MS_MIN <= poll_ms <= WAIT_POLL_MS_MAX:
            raise Refused(Reason.BAD_ARGUMENT, f"poll_ms is {WAIT_POLL_MS_MIN} to {WAIT_POLL_MS_MAX}")
        if isinstance(value, bool) or not isinstance(value, int):
            raise Refused(Reason.BAD_ARGUMENT, "value is an integer")
        live = live_session(client)
        if live.state == "stopped":
            raise Refused(Reason.CATCH_STOPPED, "the caught app is stopped, so no global can change: continue it first")
        sym = await resolve_global(debug, live, symbol)
        if sym.size not in INT_SIZES:
            raise Refused(Reason.BAD_ARGUMENT, f"{symbol!r} is {sym.size} bytes; a wait reads 1, 2, 4 or 8: use n3ds_var for the rest")
        bits = sym.size * 8
        if op in ("ge", "le") and value < 0:
            raise Refused(Reason.BAD_ARGUMENT, "ge and le compare the raw unsigned value: give a value of 0 or more")
        if op != "changed" and not -(1 << (bits - 1)) <= value < (1 << bits):
            raise Refused(Reason.BAD_ARGUMENT, f"value does not fit {sym.size} byte(s)")
        want = value & ((1 << bits) - 1)  # the read is the raw little-endian integer; a negative value is its two's complement

        def stopped_midwait(last: int, polls: int, sent: bool) -> ToolResult:
            """S4: a poll has sent bytes (``sent``, even if no reply was read) and the app then stopped on its own: FAILED, never REFUSED."""
            if not sent:
                raise Refused(Reason.CATCH_STOPPED, "the caught app is stopped, so no global can change: continue it first")
            return failed(Reason.CATCH_STOPPED, f"the caught app stopped during the wait (last read {last} after {polls} poll(s))",
                          last_value=last, polls=polls)

        async def answer_loss(live: CatchSession, last: int, polls: int, sent: bool) -> ToolResult:
            """S2: R1.4 (c) as ``report_loss`` answers it, never a fresh latch and no byte on the ended session."""
            ended = live.ended
            assert ended is not None  # noqa: S101
            if not ended.why.startswith("lost"):
                if not sent:  # no byte went out: nothing changed on the console
                    raise Refused(Reason.NOT_CAUGHT, f"the catch ended during the wait ({ended.why})")
                return failed(Reason.NOT_CAUGHT, f"the catch ended during the wait ({ended.why}; last read {last} after {polls} poll(s))",
                              last_value=last, polls=polls)
            if ended.result == "":  # the resume proof is still running: give it the RSP timeout, then answer as latched
                with anyio.move_on_after(calibration.param("rsp_timeout_s")):
                    while ended.result == "":
                        await anyio.sleep(0.02)
            if ended.result == "failed":
                return failed(Reason.CATCH_LOST, f"{ended.why} (the app was proven to run; last read {last} after {polls} poll(s))",
                              last_value=last, polls=polls)
            raise Unknown(ended.reason or Reason.CATCH_LOST, f"the catch was lost during the wait: {ended.why}")

        async def run() -> ToolResult:
            start = clock()
            deadline = start + timeout_s
            polls = 0
            sent = False  # set before the first byte goes out: a stop on the first poll is FAILED, not REFUSED
            first = last = 0
            halted: list[float] = []  # one entry per poll made by interrupt
            by_interrupt = not calibration.flag("gdb_read_running")
            while True:
                if live.ended is not None:  # S2: a lost session is answered as K1's report_loss does, before any byte
                    return await answer_loss(live, last, polls, sent)
                if live.state != "running":
                    return stopped_midwait(last, polls, sent)
                began = clock()
                sent = True
                try:
                    if by_interrupt:
                        data = await live.read(sym.value, sym.size)
                        halted.append(clock() - began)
                    else:
                        data = await live.read_running(sym.value, sym.size)
                except RspReplyError:  # S1: an E, short or non-hex reply; the transport is fine, so FAILED gdb_unavailable and the catch stays
                    raise
                except (RspError, OSError) as exc:  # the socket dropped under the send: the catch's own loss path, never a fresh latch
                    await live.lose(f"transport: {exc}")
                    raise Unknown(Reason.CATCH_LOST, f"the link to the caught app was lost during the wait: {exc}") from exc
                except (Refused, Failed) as exc:
                    if exc.reason is Reason.CATCH_STOPPED:  # S4: bytes went out, the app stopped on its own: FAILED, state known
                        return stopped_midwait(last, polls, sent)
                    raise
                last = int.from_bytes(data, "little")
                polls += 1
                if polls == 1:
                    first = last
                elapsed = clock() - start
                report = {"polls": polls, "elapsed_s": round(elapsed, 3), "read_mode": "interrupt" if by_interrupt else "running"}
                if by_interrupt:
                    total, longest = sum(halted), max(halted)
                    report |= {
                        "halted_ms_total": round(total * 1000, 1),
                        "halted_ms_max": round(longest * 1000, 1),
                        "halted_share": round(total / elapsed, 3) if elapsed > 0 else 1.0,
                    }
                note = "; read by interrupt: frame time disturbed" if by_interrupt else ""
                if wait_met(op, last, want, first):
                    return ok(f"{symbol} = {last} ({op} {value}) after {polls} poll(s){note}", value=last, **report)
                left = deadline - clock()
                if left <= 0:
                    return failed(Reason.WAIT_TIMEOUT, f"{symbol} never reached the value ({op} {value}); last read {last} after {polls} poll(s){note}",
                                  last_value=last, **report)
                gap = poll_ms / 1000.0
                if by_interrupt:  # N4: the gap before poll 2 is never under 600 ms; after, 10 times the longest halt, at least 400 ms
                    gap = max(gap, HALT_SHARE * max(halted), HALT_FLOOR_FIRST_S if polls == 1 else HALT_FLOOR_NEXT_S)
                await sleep(min(gap, left))

        return await guarded(run())

    kind = Kind.CONSOLE
    return [
        ToolSpec("n3ds_regs", n3ds_regs, kind, n3ds_regs.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_threads", n3ds_threads, kind, n3ds_threads.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_backtrace", n3ds_backtrace, kind, n3ds_backtrace.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_memmap", n3ds_memmap, kind, n3ds_memmap.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_var", n3ds_var, kind, n3ds_var.__doc__ or "", budget, needs_gdb=True,
                 reasons=READ_REASONS | {Reason.NOT_A_GLOBAL, Reason.ELF_MISMATCH, Reason.BAD_ARGUMENT}),
        ToolSpec("n3ds_wait_for_global", n3ds_wait_for_global, kind, n3ds_wait_for_global.__doc__ or "", wait_budget, needs_gdb=True,
                 reasons=READ_REASONS | {Reason.NOT_A_GLOBAL, Reason.ELF_MISMATCH, Reason.BAD_ARGUMENT, Reason.WAIT_TIMEOUT, Reason.CATCH_LOST}),
    ]  # fmt: skip


def is_global(symbol: Any) -> bool:
    """R2.4: an OBJECT in ``.data``, ``.bss`` or a ``.data.*`` / ``.bss.*`` section (a ``.rodata`` symbol is not a global)."""
    return symbol.kind == "object" and (symbol.section in (".data", ".bss") or symbol.section.startswith((".data.", ".bss.")))


def save_hex(live: CatchSession, name: str, data: bytes) -> str:
    """Write ``data`` as hex to ``<run>/catch/var-<name>.hex``; returns the file name, or "" when there is no run folder."""
    if live.run_dir is None:
        return ""
    path = live.run_dir / "catch" / f"var-{_SAFE_NAME.sub('_', name)[:48]}.hex"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data.hex() + "\n", encoding="ascii")
    except OSError:
        return ""
    return path.name
