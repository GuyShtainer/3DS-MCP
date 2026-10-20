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
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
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
        self.console = gate.console
        self.played = False  # a play request was written to the guard
        self.latched = False  # this session already latched (or wrote latch-pending)
        self.latch_seen: str | None = None

    async def recheck(self, lease_required_s: float | None = None) -> GuardStatus:
        """Checks 5 and 6 again. Raises Refused. ``lease_required_s`` defaults to the tool's budget."""
        required = self.budget.lease_required_s if lease_required_s is None else lease_required_s
        status = await self.console.guard.status()
        if not status.reachable:
            raise Refused(Reason.GUARD_UNREACHABLE, status.error or "the guard did not answer")
        disk = read_latch(self._gate.directory)
        latch = status.latch or disk
        if latch is not None:
            self.latch_seen = latch
            raise Refused(Reason.LATCH_SET, "clear it with c in the guard window")
        if status.protocol != GUARD_PROTOCOL:
            raise Refused(Reason.GUARD_TOO_OLD, f"guard protocol {status.protocol}, need {GUARD_PROTOCOL}")
        if not status.bound:
            ident = self._gate.identity
            if await self.console.guard.hello(pid=ident.pid, name=ident.name, code=ident.code):
                status = await self.console.guard.status()
            if not status.reachable or not status.bound:
                raise Refused(Reason.GUARD_NOT_BOUND, f"answer the bind prompt in the guard (code {ident.code})")
        if status.lease_s is None or status.lease_s <= 0:
            raise Refused(Reason.LEASE_NONE, "grant a lease in the guard window")
        if status.lease_s < required:
            raise Refused(Reason.LEASE_SHORT, f"lease {status.lease_s:.1f} s < required {required:.1f} s")
        return status

    async def play(self, script: Sequence[Step]) -> PlayOutcome:
        """Check 5 and 6, then play. Guard gone before = Refused; lost during = neutral + pending."""
        try:
            steps = validate_script(script)
        except ScriptError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"invalid script: {exc}") from exc
        await self.recheck()
        self.played = True
        outcome = await self.console.guard.play(steps)
        if not outcome.reached:
            self.played = False  # nothing left this process
            raise Refused(Reason.GUARD_UNREACHABLE, outcome.error)
        if outcome.lost:
            await self._gate.guard_lost(self, outcome.error)
            raise Unknown(Reason.GUARD_LOST, "the guard went away during a play; neutral sent directly")
        return outcome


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
    async def run(self, spec: ToolSpec, args: Mapping[str, Any], body: Body) -> ToolResult:
        """Run a CONSOLE or SAFETY tool through the gate and return its (recorded) result."""
        if spec.kind is Kind.LOCAL:
            raise TypeError(f"{spec.name} is a local tool; it does not pass the gate")
        result = await self._run(spec, args, body)
        self._record(spec, args, result)
        return result

    async def _run(self, spec: ToolSpec, args: Mapping[str, Any], body: Body) -> ToolResult:
        if spec.name not in self._registered():
            return self._finish(refused(Reason.NOT_REGISTERED, spec.name))
        try:
            verdict = await self.console.fence.consume(spec.name)
        except Exception as exc:  # noqa: BLE001 - fail closed: a broken fence is a refusal, not a pass
            LOG.exception("fence raised")
            return self._finish(refused(Reason.FENCE_UNAVAILABLE, type(exc).__name__))
        if not verdict.allowed:
            return self._finish(refused(Reason.FENCE_NO_RECORD, verdict.reason))
        budget = spec.budget_for(args)
        if spec.kind is Kind.SAFETY:
            return await self._guarded(GateSession(self, spec, budget), body, checks=False)
        holder = self._lock.acquire()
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
                        await self._check_gdb()
                result = await body(session)
        except Refused as exc:
            return self._finish(refused(exc.reason, exc.text), session)
        except Unknown as exc:
            await self._ensure_latched(session, exc.text or exc.reason.value)
            return self._finish(unknown(exc.reason, exc.text), session)
        except TimeoutError:
            if not scope.cancelled_caught:
                raise
            return await self._deadline(session)
        except anyio.get_cancelled_exc_class():
            await self._cancelled(session)
            raise
        except Exception as exc:  # noqa: BLE001 - tool boundary: log, classify, never leak a traceback to the model
            LOG.exception("tool %s raised", spec.name)
            if session.played:
                await self._ensure_latched(session, f"{spec.name} raised after a play")
                return self._finish(unknown(Reason.INTERNAL, type(exc).__name__), session)
            return self._finish(failed(Reason.INTERNAL, type(exc).__name__), session)
        return self._finish(result, session)

    # ---- check 7 -------------------------------------------------------------------------
    async def _check_gdb(self) -> None:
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
            self.console.guard.latch_pending(f"guard lost during {session.spec.name}: {detail}")
        session.latched = True
        session.latch_seen = f"guard lost during {session.spec.name}"

    async def _ensure_latched(self, session: GateSession, reason: str) -> None:
        """Set the latch once: ask the guard; if it is gone, write the pending record."""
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
                self.console.guard.latch_pending(reason)
        session.latched = True
        session.latch_seen = reason

    async def _deadline(self, session: GateSession) -> ToolResult:
        name = session.spec.name
        if not session.played:
            return self._finish(failed(Reason.DEADLINE, f"{name} exceeded {session.budget.deadline_s:.1f} s"), session)
        await self._abort_shielded()
        await self._ensure_latched(session, f"{name} exceeded its deadline after a play")
        return self._finish(unknown(Reason.DEADLINE, f"{name} exceeded {session.budget.deadline_s:.1f} s"), session)

    async def _cancelled(self, session: GateSession) -> None:
        """Cancel: the play's socket is already closed; tell the guard to abort, shielded."""
        if session.played:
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
        latch = (session.latch_seen if session else None) or self.peek_latch()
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
        except (OSError, NotImplementedError) as exc:
            LOG.error("transcript record failed: %r", exc)
