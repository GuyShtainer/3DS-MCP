"""The gate every console tool passes (PLAN 3.1, R2-B1). The order is the point:

1. the tool is registered;
2. the fence: an unconsumed hook ``allow`` record for this call;
3. the machine-wide lock;
4. the console mutex, held for the tool's whole run -- EVERY check below runs after it;
5. the latch is clear (guard status and both on-disk records);
6. the guard reports protocol 2, this server is its bound client, the lease covers the tool;
7. Luma version and debugger on the GDB connection (tools that use GDB).

Checking 5-7 before the mutex would let a call queued behind a macro that latches pass the
check and then send. ``n3ds_stop`` / ``n3ds_neutral`` (Kind.SAFETY) pass only 1 and 2.
Guard unreachable before a play = REFUSED, nothing sent. Guard lost during a play = one direct
neutral + ``latch_pending``. A cancel closes the guard socket (inside ``AsyncGuard``) and sends
``abort`` from a shielded cleanup. Cancellation is best effort: the guard's own keys are the
user's real stop.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
import dataclasses
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.script import ScriptError, Step, validate_script
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import GUARD_PROTOCOL, Console, GuardStatus, PlayOutcome
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.results import (
    Reason,
    Refused,
    ResultClass,
    ToolResult,
    Unknown,
    failed,
    ok,
    refused,
    unknown,
)
from threeds_mcp.server.spec import Kind, ToolSpec

LOG = logging.getLogger("threeds_mcp.gate")

CLEANUP_TIMEOUT_S = 3.0
SHIELD_LIMIT_S = 5.0  # default bound of ``GateSession.shielded``: a shield must never outlive its purpose


@dataclass(frozen=True)
class ServerIdentity:
    """What ``hello`` tells the guard: this process and a short code ``n3ds_status`` also prints."""

    pid: int
    name: str
    code: str


Body = Callable[["GateSession"], Awaitable[ToolResult]]


class GateSession:
    """Handed to a console tool's body once checks 1-7 passed; the mutex is held until it returns.

    A multi-play tool calls ``recheck()`` between plays (checks 5 and 6). All input goes through
    ``play()``, which applies the unreachable/lost rules.
    """

    def __init__(self, gate: Gate, spec: ToolSpec, budget: ToolBudget) -> None:
        self._gate = gate
        self.spec = spec
        self.budget = budget
        self._context_view = _ContextView(gate.console.context)
        self.console = dataclasses.replace(
            gate.console, guard=_GuardView(self, gate.console.guard), context=self._context_view
        )
        self.played = False  # sticky: some play of this tool reached the guard
        self.settled = False  # proven settled since the last play (menu closed / app proven running): see settle()
        self.settled_reason = ""
        self._gdb_checked = False
        self.latched = False  # this session already latched (or wrote latch-pending)
        self.latch_seen: str | None = None
        self.latch_error = ""  # why the durable latch could not be written (the in-memory latch holds)

    @asynccontextmanager
    async def shielded(self, limit_s: float = SHIELD_LIMIT_S) -> AsyncIterator[anyio.CancelScope]:
        """A span that must finish even if the call is cancelled or hits its deadline (e.g. a macro's
        closing check), but never for longer than ``limit_s`` seconds. A shield also suspends the gate's
        deadline, so it is bounded by its own scope INSIDE the shield. Yields that bound: when the body ran
        out of time ``bound.cancelled_caught`` is true afterwards and the caller must treat the state as
        unknown (raise ``Unknown``). Cancellation of the call is delivered after the span."""
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(limit_s) as bound:
                yield bound

    def settle(self, reason: str) -> None:
        """Record that the console is proven settled: the menu is closed or the app is proven running.

        This is the only way a post-play refusal, deadline or cancel is classed as "nothing sent" again
        (``played`` itself stays sticky). The next play clears it."""
        self.settled, self.settled_reason = True, reason

    @property
    def unsettled(self) -> bool:
        """True when input reached the console and nothing has proven it settled since."""
        return self.played and not self.settled

    async def require_gdb(self) -> None:
        """Gate check 7 (Luma version and debugger) for a tool that decides at run time to use GDB.
        Raises ``Refused``. Done once per call."""
        if not self._gdb_checked:
            await self._gate.check_gdb()
            self._gdb_checked = True

    async def recheck(self, lease_required_s: float | None = None) -> GuardStatus:
        """Checks 5 and 6 again. Raises Refused. ``lease_required_s`` defaults to the tool's budget."""
        required = self.budget.lease_required_s if lease_required_s is None else lease_required_s
        guard = self._gate.console.guard
        if self._gate.memory_latch is not None:
            self.latch_seen = self._gate.memory_latch
            raise Refused(Reason.LATCH_SET, "the durable latch could not be written; restart the server after c in the guard")
        status = await guard.status()
        self._check_status(status)
        if not status.bound:
            ident = self._gate.identity
            if await guard.hello(pid=ident.pid, name=ident.name, code=ident.code):
                status = await guard.status()
            if not status.reachable or not status.bound:
                raise Refused(Reason.GUARD_NOT_BOUND, f"answer the bind prompt in the guard (code {ident.code})")
            self._check_status(status)
        if status.lease_s is None or status.lease_s <= 0:
            raise Refused(Reason.LEASE_NONE, "grant a lease in the guard window")
        if status.lease_s < required:
            raise Refused(Reason.LEASE_SHORT, f"lease {status.lease_s:.1f} s < required {required:.1f} s")
        return status

    def _check_status(self, status: GuardStatus) -> None:
        """Latch (guard + both records), reachability and protocol; Raises Refused."""
        if not status.reachable:
            raise Refused(Reason.GUARD_UNREACHABLE, status.error or "the guard did not answer")
        latch = status.latch or read_latch(self._gate.directory)
        if latch is not None:
            self.latch_seen = latch
            raise Refused(Reason.LATCH_SET, "clear it with c in the guard window")
        if status.protocol < GUARD_PROTOCOL:
            raise Refused(Reason.GUARD_TOO_OLD, f"guard protocol {status.protocol}, need {GUARD_PROTOCOL}")

    async def play(self, script: Sequence[Step], lease_required_s: float | None = None) -> PlayOutcome:
        """Check 5 and 6, then play. Guard gone before = Refused; lost during = neutral + pending.

        ``lease_required_s`` replaces the tool's whole-run lease requirement for this play (a macro's later
        plays need only what they still use). Every step is told to the context tracker, so the context
        rules hold for input from any lane (a tool that notes the same input afterwards is not counted twice)."""
        try:
            steps = validate_script(script)
        except ScriptError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"invalid script: {exc}") from exc
        await self.recheck(lease_required_s)
        from threeds_mcp.input._rules import note_names  # noqa: PLC0415 - deferred: input imports this module

        names = note_names(steps)  # buttons / TOUCH / analog directions of the whole play: keeps() reads a set
        self._gate.console.context.note_input(names)
        self._context_view.expect_duplicate(names)
        was_played, was_settled = self.played, self.settled
        self.played = True
        self.settled = False
        outcome = await self._gate.console.guard.play(steps)
        if not outcome.reached:
            self.played, self.settled = was_played, was_settled  # never left the process; an earlier play still counts
            raise Refused(Reason.GUARD_UNREACHABLE, outcome.error)
        if outcome.lost:
            await self._gate.guard_lost(self, outcome.error)
            raise Unknown(Reason.GUARD_LOST, "the guard went away during a play; neutral sent directly")
        return outcome


class _ContextView:
    """The context as a tool body sees it: ``play`` already told it about the input, so the same names noted again
    by the tool right after the play (lane I's ``play_checked``) are swallowed once. Everything else passes through."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._duplicate: tuple[str, ...] | None = None

    def expect_duplicate(self, names: Sequence[str]) -> None:
        """The play just noted ``names``; the next identical ``note_input`` is that same input."""
        self._duplicate = tuple(names)

    def note_input(self, buttons: Sequence[str]) -> None:
        if self._duplicate is not None and tuple(buttons) == self._duplicate:
            self._duplicate = None
            return
        self._duplicate = None
        self._context.note_input(buttons)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)


class _GuardView:
    """The guard as a tool body sees it: ``play`` is ``GateSession.play`` (rechecks, ``played`` bookkeeping,
    unreachable/lost rules); every other op goes straight to the real guard."""

    def __init__(self, session: GateSession, guard: Any) -> None:
        self._session = session
        self._guard = guard

    async def play(self, script: Sequence[Step], lease_required_s: float | None = None) -> PlayOutcome:
        return await self._session.play(script, lease_required_s)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._guard, name)


class Gate:
    """Owns the console mutex and the machine lock; runs tools through the seven checks."""

    def __init__(
        self,
        console: Console,
        *,
        registered: Callable[[], Collection[str]],
        identity: ServerIdentity,
        lock: MachineLock | None = None,
        directory: Path | None = None,
    ) -> None:
        self.console = console
        self.identity = identity
        self.directory = directory or state_dir()
        self._registered = registered
        self._lock = lock or MachineLock(self.directory)
        self._mutex = anyio.Lock()
        self.memory_latch: str | None = None  # set only when the durable latch could not be written

    @property
    def lock(self) -> MachineLock:
        """The machine-wide lock."""
        return self._lock

    @property
    def busy(self) -> bool:
        """True while a console tool holds the mutex."""
        return self._mutex.locked()

    def peek_latch(self) -> str | None:
        """The on-disk latch reason (no network); used to name the latch on early refusals."""
        return read_latch(self.directory)

    # ---- the entry points ---------------------------------------------------------------
    async def run(
        self, spec: ToolSpec, args: Mapping[str, Any], body: Body, tool_use_id: str | None = None
    ) -> ToolResult:
        """Run a CONSOLE or SAFETY tool through the gate and return its (recorded) result."""
        if spec.kind is Kind.LOCAL:
            raise TypeError(f"{spec.name} is a local tool; it does not pass the gate")
        result = await self._run(spec, args, body, tool_use_id)
        self._record(spec, args, result)
        return result

    async def _run(self, spec: ToolSpec, args: Mapping[str, Any], body: Body, tool_use_id: str | None) -> ToolResult:
        if spec.name not in self._registered():
            return self._finish(refused(Reason.NOT_REGISTERED, spec.name))
        try:
            budget = spec.budget_for(args)
        except ValueError as exc:
            return self._finish(refused(Reason.BAD_ARGUMENT, str(exc)))
        try:
            verdict = await self.console.fence.consume(spec.name, tool_use_id)
        except Exception as exc:  # noqa: BLE001 - fail closed: a broken fence is a refusal, not a pass
            LOG.exception("fence raised")
            return self._finish(refused(Reason.FENCE_UNAVAILABLE, type(exc).__name__))
        if not verdict.allowed:
            return self._finish(refused(Reason.FENCE_NO_RECORD, verdict.reason))
        if spec.kind is Kind.SAFETY:
            return await self._guarded(GateSession(self, spec, budget), body, checks=False)
        try:
            holder = self._lock.acquire()
        except OSError as exc:
            return self._finish(refused(Reason.STATE_DIR_UNUSABLE, f"{type(exc).__name__}: {exc}"))
        if holder is not None:
            return self._finish(refused(Reason.LOCK_HELD, f"held by pid {holder.pid} in {holder.session_dir}"))
        async with self._mutex:
            try:
                return await self._guarded(GateSession(self, spec, budget), body, checks=True)
            finally:
                self._lock.touch()

    async def _guarded(self, session: GateSession, body: Body, *, checks: bool) -> ToolResult:
        spec = session.spec
        try:
            with anyio.fail_after(session.budget.deadline_s) as scope:
                if checks:
                    await session.recheck()
                    if spec.needs_gdb:
                        await self.check_gdb()
                result = await body(session)
        except Refused as exc:
            if session.unsettled:  # a packet already went out in this call: the state is not "nothing sent"
                if exc.reason is Reason.LATCH_SET:
                    self._invalidate_context()  # someone else holds the latch; keep their reason
                else:
                    await self._ensure_latched(session, f"{spec.name}: {exc.reason.value} after a play")
                return self._finish(self._unknown(session, exc.reason, f"{exc.text} (after a play was sent)"), session)
            return self._finish(refused(exc.reason, exc.text), session)
        except Unknown as exc:
            await self._ensure_latched(session, exc.text or exc.reason.value)
            return self._finish(self._unknown(session, exc.reason, exc.text), session)
        except TimeoutError as exc:
            if scope.cancelled_caught:
                return await self._deadline(session)
            return await self._unexpected(session, exc)  # an inner timeout, not our deadline
        except anyio.get_cancelled_exc_class():
            await self._cancelled(session)
            raise
        except Exception as exc:  # noqa: BLE001 - tool boundary: log, classify, never leak a traceback to the model
            return await self._unexpected(session, exc)
        return self._finish(result, session)

    async def _unexpected(self, session: GateSession, exc: Exception) -> ToolResult:
        LOG.error("tool %s raised %r", session.spec.name, exc, exc_info=exc)
        if session.unsettled:
            await self._ensure_latched(session, f"{session.spec.name} raised after a play")
            return self._finish(self._unknown(session, Reason.INTERNAL, type(exc).__name__), session)
        return self._finish(failed(Reason.INTERNAL, type(exc).__name__), session)

    @staticmethod
    def _unknown(session: GateSession, reason: Reason, text: str) -> ToolResult:
        if session.latch_error:
            text = f"{text}; the durable latch could not be written ({session.latch_error}); in-memory latch set"
        return unknown(reason, text)

    # ---- check 7 -------------------------------------------------------------------------
    async def check_gdb(self) -> None:
        check = await self.console.gdb.check()
        if not check.ok:
            raise Refused(Reason.GDB_UNAVAILABLE, check.error)
        if not check.debugger_on:
            raise Refused(Reason.DEBUGGER_OFF, "enable the debugger in Rosalina's menu")
        accepted = self.console.calibration.accepted_luma()
        if check.version not in accepted:
            raise Refused(Reason.LUMA_VERSION, f"Luma {check.version!r}; accepted: {', '.join(accepted)}")

    # ---- the unhappy paths -----------------------------------------------------------------
    async def guard_lost(self, session: GateSession, detail: str) -> None:
        """The guard went away during a play: one direct neutral, then the pending latch record."""
        with anyio.CancelScope(shield=True):
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    await self.console.neutral()
            except (OSError, TimeoutError, ValueError) as exc:
                LOG.error("direct neutral failed after the guard was lost: %r", exc)
            self._write_pending(session, f"guard lost during {session.spec.name}: {detail}")
        session.latched = True
        session.latch_seen = f"guard lost during {session.spec.name}"
        self._invalidate_context()

    def _write_pending(self, session: GateSession, reason: str) -> None:
        """Write latch-pending; if that fails the gate keeps the latch in memory (until restart)."""
        try:
            self.console.guard.latch_pending(reason)
        except Exception as exc:  # noqa: BLE001 - whatever the write raised, the server must stay latched
            LOG.error("latch-pending write failed: %r", exc)
            session.latch_error = f"{type(exc).__name__}: {exc}"
            self.memory_latch = self.memory_latch or reason

    def _invalidate_context(self) -> None:
        try:
            self.console.context.invalidate()
        except Exception:  # noqa: BLE001 - never let bookkeeping hide the latch
            LOG.exception("context.invalidate failed")

    async def _ensure_latched(self, session: GateSession, reason: str) -> None:
        """Set the latch once: ask the guard; if it is gone, write the pending record."""
        self._invalidate_context()
        if session.latched:
            return
        with anyio.CancelScope(shield=True):
            done = False
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    done = await self.console.guard.latch(reason)
            except (OSError, TimeoutError):
                done = False
            if not done:
                self._write_pending(session, reason)
        session.latched = True
        session.latch_seen = reason

    async def _deadline(self, session: GateSession) -> ToolResult:
        name = session.spec.name
        if not session.unsettled:
            return self._finish(failed(Reason.DEADLINE, f"{name} exceeded {session.budget.deadline_s:.1f} s"), session)
        await self._abort_shielded()
        await self._ensure_latched(session, f"{name} exceeded its deadline after a play")
        return self._finish(unknown(Reason.DEADLINE, f"{name} exceeded {session.budget.deadline_s:.1f} s"), session)

    async def _cancelled(self, session: GateSession) -> None:
        """Cancel: the play's socket is already closed; tell the guard to abort, shielded."""
        if session.unsettled:
            await self._abort_shielded()

    async def _abort_shielded(self) -> None:
        with anyio.CancelScope(shield=True):
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    await self.console.guard.abort()
            except (OSError, TimeoutError) as exc:
                LOG.error("abort after cancel failed: %r", exc)

    # ---- the lock tool, results, transcript ------------------------------------------------
    def release_lock(self) -> ToolResult:
        """``n3ds_release``: free the machine lock when idle. The latch is untouched."""
        if self.busy:
            return self._finish(refused(Reason.BUSY, "a console tool is running"))
        if not self._lock.release():
            return ok("the lock was not held")
        return ok("machine lock released")

    def _finish(self, result: ToolResult, session: GateSession | None = None) -> ToolResult:
        """Name the latch first on every non-OK result when it is set."""
        if result.cls is ResultClass.OK or result.latch is not None:
            return result
        latch = (session.latch_seen if session else None) or self.memory_latch or self.peek_latch()
        if latch is None:
            return result
        return ToolResult(result.cls, result.reason, result.text, result.data, latch)

    def _record(self, spec: ToolSpec, args: Mapping[str, Any], result: ToolResult) -> None:
        try:
            self.console.run.record({
                "tool": spec.name,
                "args": dict(args),
                "class": result.cls.value,
                "reason": result.reason.value if result.reason else "",
                "latch": result.latch or "",
            })  # fmt: skip
        except NotImplementedError:
            pass  # the transcript lane has not landed
        except Exception as exc:  # noqa: BLE001 - a transcript fault must never turn a finished call into an exception
            LOG.error("transcript record failed: %r", exc)
