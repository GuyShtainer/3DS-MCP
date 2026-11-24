"""The break tools of a catch run (KIT-PLAN 2.K6-2, R3): ``n3ds_break``, ``n3ds_watchpoint``, ``n3ds_continue``, ``n3ds_step_over_break``.

Each is behind the ``gdb_break`` flag and acts only on a build a clean build record proves we made (R10.1; else REFUSED
``c10_untracked`` before any ``Z`` is sent). The session's packet check lets ``Z``/``z`` through only after the checks here
pass (``CatchSession.allow_breaks``). Limits: 8 breakpoints per session, 1 watchpoint per console (Luma's detach leaves a
second one armed), a watchpoint inside one aligned word, a ``z`` only with the exact kind, address and size that were set.
A breakpoint goes only inside the app's executable sections. Never ``vKill``; ``M``/``X`` stay banned.

The pinned Luma has no single step (``vCont;s`` answers ``E01``), so ``n3ds_step_over_break`` is done in software as GDB does on
ARM (K6 fix, SO1 to SO8): the breakpoint is cleared, a temporary ``Z0`` goes at the next instruction (``gdb/armnext.py`` decodes it
from the bytes kept at ``n3ds_break``), ``c``, the temporary stop, the temporary ``z``, the breakpoint again, ``c``.
"""

from __future__ import annotations

import re
import weakref
from collections.abc import Awaitable, Mapping
from typing import Any

import anyio

from threeds_mcp.gdb.armnext import Next, next_after
from threeds_mcp.gdb.catch import CatchSession, PointRefused
from threeds_mcp.gdb.debugview import DebugSource, DebugView
from threeds_mcp.gdb.inspect import describe, is_global, live_session
from threeds_mcp.gdb.rsp import RspError
from threeds_mcp.gdb.stops import WATCH_KEYS
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, Unknown, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

BREAK_MAX = 8  # per session (Luma's own cap is 64)
WATCH_MAX = 1  # per console (R3: Luma's detach leaves a second one armed)
WATCH_KINDS = {"write": 2, "read": 3, "access": 4}
EBUSY_REPLY = "E10"  # Luma's -EBUSY (errno 16) when its watchpoint slots are taken
_HEX_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{1,8}")
_SYMBOL_OFFSET = re.compile(r"([A-Za-z_][A-Za-z0-9_.$]*)(?:\+(0[xX][0-9a-fA-F]+|[0-9]+))?")
STEP_LABEL = "<step>"  # the label of the temporary point a step-over sets (SO4)
STEP_FIX = "use n3ds_step_over_break, or clear it with n3ds_break(on=false) and continue"
BREAK_REASONS = frozenset({Reason.NOT_CAUGHT, Reason.C10_UNTRACKED, Reason.ELF_MISMATCH, Reason.BAD_ARGUMENT, Reason.CATCH_STOPPED, Reason.CATCH_LOST,
                           Reason.GDB_UNAVAILABLE})  # fmt: skip


class WatchBook:
    """Which sessions of a console hold a watchpoint, so the one-per-console rule counts a second session too. A session is
    noted when a break tool first sees it; a lost one still counts while its points are set (a lost one never cleared them: ``_lost_body``
    keeps ``points``, only ``_finish`` clears them; ``test_lost_session_still_counts`` pins it)."""

    def __init__(self) -> None:
        self._sessions: weakref.WeakSet[CatchSession] = weakref.WeakSet()

    def note(self, session: CatchSession) -> None:
        self._sessions.add(session)

    def armed(self, console_id: str) -> int:
        """Watchpoints set on ``console_id`` by every noted session."""
        return sum(1 for s in self._sessions if s.console_id == console_id for kind, _a, _s in s.points if kind in (2, 3, 4))


def _is_thumb(view: DebugView, address: int) -> bool:
    """True when the function symbol holding ``address`` has its Thumb bit (bit 0 of ``st_value``) set."""
    for symbol in view.symbols.symbols.values():
        if symbol.kind == "func" and (symbol.value & ~1) <= address < (symbol.value & ~1) + max(symbol.size, 1):
            return bool(symbol.value & 1)
    return False


def parse_at(view: DebugView, at: str) -> tuple[int, int]:
    """``(address, size)`` of a breakpoint place: a FUNC symbol, ``symbol+off`` or a ``0x`` address. Size is 2 for Thumb, else 4
    (Luma refuses an unaligned ARM breakpoint). ``Refused(bad_argument)`` for an unknown symbol or an unaligned address."""
    text = at.strip()
    if _HEX_ADDRESS.fullmatch(text):
        address = int(text, 16)
        size = 2 if _is_thumb(view, address) else 4
    else:
        found = _SYMBOL_OFFSET.fullmatch(text)
        symbol = view.symbols.symbols.get(found.group(1)) if found else None
        if found is None or symbol is None or symbol.kind != "func":
            raise Refused(Reason.BAD_ARGUMENT, f"{at!r} is not a function of the caught app's ELF; give a function name, name+offset or a 0x address")
        size = 2 if symbol.value & 1 else 4
        offset = found.group(2) or "0"
        address = (symbol.value & ~1) + (int(offset, 16) if offset[:2] in ("0x", "0X") else int(offset, 10))
    if address % size:
        raise Refused(Reason.BAD_ARGUMENT, f"{address:#x} is not aligned to {size} bytes")
    return address, size


def _unusable(exc: PointRefused, *, watch: bool = False) -> Refused:
    if watch and exc.reply == EBUSY_REPLY:
        return Refused(Reason.WATCH_LIMIT, "Luma has no free watchpoint slot (another debugger may hold it)")
    return Refused(Reason.BAD_ARGUMENT, f"the stub refused it: {exc}")


def build_break_tools(client: Any, debug: DebugSource | None, calibration: Any, book: WatchBook | None = None) -> list[ToolSpec]:
    """The four break tools, all behind ``gdb_break``. ``book`` counts watchpoints across the console's sessions."""
    watches = book if book is not None else WatchBook()

    def budget(_args: Mapping[str, Any]) -> ToolBudget:
        return ToolBudget.of(5 * calibration.param("rsp_timeout_s") + calibration.param("halt_budget_s"))

    async def guarded(call: Awaitable[ToolResult]) -> ToolResult:
        try:
            return await call
        except RspError as exc:
            return failed(Reason.GDB_UNAVAILABLE, f"the stub answered badly: {exc}")

    async def vetted(live: CatchSession) -> DebugView:
        if debug is None:
            raise Refused(Reason.C10_UNTRACKED, "this server has no ELF source, so no build record can vouch for the build")
        view = await debug.vetted(live.name)
        watches.note(live)
        return view

    async def n3ds_break(session: GateSession, at: str, on: bool = True) -> ToolResult:
        """Set (on=true) or clear (on=false) a breakpoint of the caught app at a function, symbol+offset or 0x address inside its
        own code. Only for a build with a clean build record; at most 8 per session. The app stops there (see n3ds_catch_log)."""
        live = live_session(client)
        view = await vetted(live)
        address, size = parse_at(view, at)
        where = describe(view, address)
        if not on:
            if (0, address, size) not in live.points:
                raise Refused(Reason.BAD_ARGUMENT, f"no breakpoint is set at {address:#x}")

            async def clear() -> ToolResult:
                await live.while_halted(lambda: live.clear_point(0, address, size))
                return ok(f"breakpoint cleared at {where}", address=address)

            return await guarded(clear())
        if not view.in_text(address):
            raise Refused(Reason.BREAK_OUTSIDE_TEXT, f"{address:#x} is not inside the caught app's own code")
        if (0, address, size) in live.points:
            raise Refused(Reason.BAD_ARGUMENT, f"a breakpoint is already set at {address:#x}")
        if sum(1 for kind, _a, _s in live.points if kind in (0, 1)) >= BREAK_MAX:
            raise Refused(Reason.BAD_ARGUMENT, f"{BREAK_MAX} breakpoints are set; clear one first")

        left = max(end - address for start, end in view.text if start <= address < end)  # bytes of code from here to its section's end
        if left < 2:
            raise Refused(Reason.BREAK_OUTSIDE_TEXT, f"{address:#x} has no whole instruction left in the caught app's code")

        async def put() -> ToolResult:
            live.allow_breaks = True  # every check has passed: only now may a Z leave

            async def work() -> None:
                original = await live.read_halted(address, min(4, left))  # SO1: the instruction, read before its Z
                await live.set_point(0, address, size, at, original)

            try:
                await live.while_halted(work)
            except PointRefused as exc:
                raise _unusable(exc) from exc
            return ok(f"breakpoint set at {where}", address=address, size=size)

        return await guarded(put())

    async def n3ds_watchpoint(session: GateSession, var: str, kind: str = "write", on: bool = True) -> ToolResult:
        """Set (on=true) or clear (on=false) a watchpoint on a global (.data or .bss variable of the caught app) that holds 1, 2 or 4
        bytes inside one aligned word; kind write, read or access. One watchpoint per console. Only for a build with a clean
        build record."""
        live = live_session(client)
        view = await vetted(live)
        if kind not in WATCH_KINDS:
            raise Refused(Reason.BAD_ARGUMENT, "kind is write, read or access")
        symbol = view.symbols.symbols.get(var)
        if symbol is None or not is_global(symbol):
            raise Refused(Reason.NOT_A_GLOBAL, f"{var!r} is not a .data or .bss variable of the caught app's ELF")
        code, address, size = WATCH_KINDS[kind], symbol.value, symbol.size
        if size not in (1, 2, 4) or (address & 3) + size > 4:
            raise Refused(Reason.BAD_ARGUMENT, f"{var!r} ({size} bytes at {address:#x}) is not 1, 2 or 4 bytes inside one aligned word")
        if not on:
            if (code, address, size) not in live.points:
                raise Refused(Reason.BAD_ARGUMENT, f"no {kind} watchpoint is set on {var!r}")

            async def clear() -> ToolResult:
                await live.while_halted(lambda: live.clear_point(code, address, size))  # exactly what was set (R3, N12)
                return ok(f"watchpoint cleared on {var}", address=address)

            return await guarded(clear())
        if watches.armed(live.console_id) >= WATCH_MAX:
            raise Refused(Reason.WATCH_LIMIT, "a watchpoint is already set on this console")

        async def put() -> ToolResult:
            live.allow_breaks = True
            try:
                await live.while_halted(lambda: live.set_point(code, address, size, var))
            except PointRefused as exc:
                raise _unusable(exc, watch=True) from exc
            return ok(f"{kind} watchpoint set on {var} ({size} bytes at {address:#x})", address=address, size=size)

        return await guarded(put())

    def stopped(live: CatchSession) -> None:
        if live.state != "stopped":
            raise Refused(Reason.BAD_ARGUMENT, "the caught app is running; there is nothing to continue")

    def our_breakpoint(live: CatchSession) -> tuple[int, int, int] | None:
        """SO7, SO8: the point of ours the app is stopped on (stop kind ``breakpoint`` and the stop's PC equal to its address), else None."""
        pc = live.last_stop.registers.get("pc") if live.last_stop is not None else None
        if live.kind != "breakpoint" or pc is None:
            return None
        return next((k for k in live.points if k[0] in (0, 1) and k[1] == (pc & ~1)), None)

    async def n3ds_continue(session: GateSession) -> ToolResult:
        """Continue the caught app after a watchpoint or interrupt stop. A fault is refused: the thread would fault again; read it
        with n3ds_catch_log and end the run. Stopped on one of our breakpoints it is refused too: the trap is still there."""
        live = live_session(client)
        stopped(live)
        if live.kind == "fault":
            raise Refused(Reason.CATCH_STOPPED, "the app stopped on a fault; continuing would fault again")
        if live.kind == "breakpoint" and live.last_stop is not None and not any(key in live.last_stop.extra for key in WATCH_KEYS):
            pc = live.last_stop.registers.get("pc")
            if pc is None or (pc & ~1) not in live.break_history:  # N3, SO8: a breakpoint-class stop at a PC that was never ours (a hard-coded bkpt)
                raise Refused(Reason.BAD_ARGUMENT, "the app stopped on a breakpoint that is not one of ours (a bkpt in its code); continuing would hit it again")
        if our_breakpoint(live) is not None:
            raise Refused(Reason.BAD_ARGUMENT, f"the app is stopped on one of our breakpoints, and a continue would hit it again: {STEP_FIX}")

        async def run() -> ToolResult:
            await live.continue_()
            return ok("continued")

        return await guarded(run())

    async def n3ds_step_over_break(session: GateSession) -> ToolResult:
        """Step the caught app past the breakpoint it is stopped on, then continue (no single step exists on the pinned Luma): the
        breakpoint is cleared, a temporary breakpoint goes at the next instruction, the app runs to it, the temporary one is cleared,
        the breakpoint is set again and the app continues. Instructions that write the PC in another way than a plain B, BL or BLX
        immediate are refused with nothing sent; then clear the breakpoint and continue. Refused when it is not stopped on one of
        our breakpoints."""
        live = live_session(client)
        view = await vetted(live)
        stopped(live)
        spot = our_breakpoint(live)
        stop = live.last_stop
        if spot is None or stop is None:
            raise Refused(Reason.BAD_ARGUMENT, "the app is not stopped on one of our breakpoints")
        _kind, address, size = spot
        thumb = bool(stop.registers.get("cpsr", 0) & 0x20)
        if size != (2 if thumb else 4):
            raise Refused(Reason.BAD_ARGUMENT, f"the breakpoint's size ({size}) does not match the stop's instruction set ({'Thumb' if thumb else 'ARM'})")
        original = live.point_bytes.get(spot)
        if not original:
            raise Refused(Reason.BAD_ARGUMENT, "the instruction under the breakpoint was not read when it was set")
        step = next_after(address, stop.registers.get("cpsr", 0), original)
        if not isinstance(step, Next):
            raise Refused(Reason.BAD_ARGUMENT, f"step-over cannot follow this instruction: {step.why}; clear the breakpoint with n3ds_break(on=false) and continue")
        if step.address == address:
            raise Refused(Reason.BAD_ARGUMENT, "the next instruction is the breakpoint's own address; clear the breakpoint with n3ds_break(on=false) and continue")
        if not view.in_text(step.address):
            raise Refused(Reason.BAD_ARGUMENT, f"the next instruction ({step.address:#x}) is outside the caught app's own code; clear the breakpoint and continue")
        label, thread = live.points[spot], stop.thread
        own = any(k[0] in (0, 1) and k[1] == step.address for k in live.points)  # SO3: our own point is there already
        temp = (0, step.address, 2 if step.thumb else 4)
        placed = False

        async def lose_latched(what: str, exc: Exception) -> Unknown:
            await live.lose(f"{what} failed: {exc}", force_latch=True)
            return Unknown(Reason.CATCH_LOST, f"{what} failed; breakpoints may remain in the app: reboot the console")

        async def restore() -> None:
            """SO4, SO6: the temporary point out, the breakpoint back, on every exit path."""
            if live.ended is not None:
                return
            try:
                if placed and temp in live.points:
                    await live.clear_point(*temp)
                await live.set_point(0, address, size, label, original)
            except (RspError, Refused) as exc:  # S3: a Refused (the app was not halted) leaves the table and the stub apart: lose latched
                raise await lose_latched("restoring the breakpoints after the step", exc) from exc

        async def run() -> ToolResult:
            nonlocal placed
            try:
                await live.clear_point(0, address, size)  # the breakpoint's z goes first, so the set never passes BREAK_MAX
            except RspError as exc:
                raise await lose_latched("clearing the breakpoint before the step", exc) from exc
            outcome: tuple[Any, bytes] | None = None
            try:
                if not own:
                    try:
                        await live.set_point(*temp, STEP_LABEL)
                    except PointRefused as exc:
                        raise _unusable(exc) from exc
                    placed = True
                outcome = await live.continue_and_wait()
            except Refused as exc:
                if live.ended is not None and exc.reason is Reason.CATCH_STOPPED:
                    raise Refused(Reason.NOT_CAUGHT, f"the catch ended during the step: {live.ended.why}") from exc
                raise
            finally:
                with anyio.CancelScope(shield=True):
                    await restore()
            kind, reply = outcome
            if kind is None:
                return failed(Reason.GDB_UNAVAILABLE, f"the stub answered the continue with {reply[:8]!r}, not a stop; the app did not run and the breakpoint is set again")
            now = live.last_stop
            pc = now.registers.get("pc") if now is not None else None
            where = describe(view, pc) if pc is not None else "an unknown place"
            if kind in ("fault", "svcbreak"):
                raise Refused(Reason.CATCH_STOPPED, f"the step stopped on a {kind} at {where}; the breakpoint is set again, the app stays stopped")
            if (kind == "breakpoint" and now is not None and now.thread == thread and pc is not None and (pc & ~1) == step.address
                    and "swbreak" in now.extra and not any(key in now.extra for key in WATCH_KEYS)):  # S1: the temporary point's own trap, not a watch hit after the access
                if own:
                    return ok(f"stepped onto the breakpoint at {where}; the app is stopped there")
                await live.continue_()
                return ok("stepped over the breakpoint and continued")
            return ok(f"stopped by {kind} at {where} before the step ended; the breakpoint is set again; the app is stopped")

        return await guarded(run())

    kind = Kind.CONSOLE
    flag = "gdb_break"
    return [
        ToolSpec("n3ds_break", n3ds_break, kind, n3ds_break.__doc__ or "", budget, needs_gdb=True, requires_flag=flag,
                 reasons=BREAK_REASONS | {Reason.BREAK_OUTSIDE_TEXT}),
        ToolSpec("n3ds_watchpoint", n3ds_watchpoint, kind, n3ds_watchpoint.__doc__ or "", budget, needs_gdb=True, requires_flag=flag,
                 reasons=BREAK_REASONS | {Reason.NOT_A_GLOBAL, Reason.WATCH_LIMIT}),
        ToolSpec("n3ds_continue", n3ds_continue, kind, n3ds_continue.__doc__ or "", budget, needs_gdb=True, requires_flag=flag, reasons=BREAK_REASONS),
        ToolSpec("n3ds_step_over_break", n3ds_step_over_break, kind, n3ds_step_over_break.__doc__ or "", budget, needs_gdb=True, requires_flag=flag,
                 reasons=BREAK_REASONS),
    ]  # fmt: skip
