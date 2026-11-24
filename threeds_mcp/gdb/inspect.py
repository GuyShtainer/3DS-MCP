"""The read tools of a catch run (KIT-PLAN 2.K6-1): ``n3ds_regs``, ``n3ds_threads``, ``n3ds_backtrace``, ``n3ds_memmap``, ``n3ds_var``.

All group ``all``, console tools behind gate step 7, no flag. They reuse K1's session: its stop registers, interrupt-and-read,
stack read (R2.2) and unwinder. Nothing here writes: the only packets are ``m``, ``g``, ``Hg``, ``qfThreadInfo`` and
``getmemregions``. Every reply passes ``check_no_raw_bytes``; a variable's bytes go to a file in the run folder (R7).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from threeds_mcp.gdb.catch import STACK_READ_MAX, CatchSession
from threeds_mcp.gdb.debugview import DebugSource, DebugView
from threeds_mcp.gdb.rsp import RspError
from threeds_mcp.gdb.tools import safe_lines
from threeds_mcp.gdb.unwind import unwind
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

VAR_MAX = 4096
INT_SIZES = (1, 2, 4, 8)
_REG_ORDER = [*(f"r{i}" for i in range(13)), "sp", "lr", "pc", "cpsr"]
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")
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


def build_inspect_tools(client: Any, debug: DebugSource | None, calibration: Any) -> list[ToolSpec]:
    """The five read tools, bound to ``client`` (a ``GdbClient``), the ELF source and the calibration (``gdb_read_running``)."""

    def budget(_args: Mapping[str, Any]) -> ToolBudget:
        return ToolBudget.of(4 * calibration.param("rsp_timeout_s") + calibration.param("halt_budget_s"))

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
            return ok(safe_lines([text + (f"; hex in {saved}" if saved else "")]), size=len(data), how=how)

        return await guarded(run())

    kind = Kind.CONSOLE
    return [
        ToolSpec("n3ds_regs", n3ds_regs, kind, n3ds_regs.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_threads", n3ds_threads, kind, n3ds_threads.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_backtrace", n3ds_backtrace, kind, n3ds_backtrace.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_memmap", n3ds_memmap, kind, n3ds_memmap.__doc__ or "", budget, needs_gdb=True, reasons=READ_REASONS),
        ToolSpec("n3ds_var", n3ds_var, kind, n3ds_var.__doc__ or "", budget, needs_gdb=True,
                 reasons=READ_REASONS | {Reason.NOT_A_GLOBAL, Reason.ELF_MISMATCH, Reason.BAD_ARGUMENT}),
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
