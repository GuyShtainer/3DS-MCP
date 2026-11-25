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
``abort`` from a shielded cleanup; an abort not acknowledged within 0.5 s = a direct neutral + the latch (also at the
deadline). Every call that passed the fence writes one transcript line, a cancelled one included. The tool's budget is
taken after the mutex is held. Cancellation is best effort: the guard's own keys are the
user's real stop.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import anyio
import anyio.from_thread
import anyio.lowlevel

from threeds_mcp.config import state_dir
from threeds_mcp.script import ScriptError, Step, validate_script
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.fixlines import with_fix_line
from threeds_mcp.server.facade import GUARD_PROTOCOL, Console, GuardStatus, LumaCheck, Origin, PlayOutcome
from threeds_mcp.server.latchfiles import ONE_CONSOLE_ID, check_console_id, read_latch
from threeds_mcp.server.linkwatch import HEALTH_TOOLS, LinkWatch
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.results import (
    Failed,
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
JOB_LATCH_TIMEOUT_S = 2.0  # a background job's UNKNOWN asks the guard this long before the pending record is written
JOB_PASSES = frozenset({"n3ds_tree_put"})  # CONSOLE tools that stay allowed while a folder copy runs (it refuses itself, under the mutex)
ABORT_ACK_S = 0.5  # an abort the guard does not acknowledge within this is treated as not delivered (SR-2)
RECORD_BOUND_S = 1.0  # the transcript line of an interrupted call must be written within this, else the server latches
SHIELD_LIMIT_S = 5.0  # default bound of ``GateSession.shielded``: a shield must never outlive its purpose


@dataclass(frozen=True)
class ServerIdentity:
    """What ``hello`` tells the guard: this process and a short code ``n3ds_status`` also prints."""

    pid: int
    name: str
    code: str


Body = Callable[["GateSession"], Awaitable[ToolResult]]


@dataclass(frozen=True)
class ArmOutcome:
    """What the link's ARM step said to the gate (M5-1 lane B). ``kind``: ``none`` (no link route or no ARM capability: the gate
    goes on as before), ``on`` (already on, nothing sent), ``armed`` (ARM answered OK), ``refused`` (nothing was sent),
    ``failed`` (the answer is known and it is a failure), ``unreadable`` (input only: STATUS byte 110 could not be read; nothing was
    sent and the play goes the old way) or ``unknown`` (the outcome could not be proven: the gate latches)."""

    kind: str
    text: str = ""
    started: bool = False  # ``armed`` only: the console's answer says the LINK started the service (state 1), not that it was on already


class ArmService(Protocol):
    """The link's ARM for the gate; the wiring supplies it (the gate may not import ``link/`` or ``server/linkrun``)."""

    async def arm_debugger(self, session: GateSession) -> ArmOutcome: ...

    async def arm_input(self, session: GateSession) -> ArmOutcome: ...


@dataclass
class CallInfo:
    """What the transcript line of one gated call carries besides tool/args/class/reason/latch (TRANSCRIPT.md).

    ``sent_ms`` are the send times of every play of the call, in ms after ``anchor_mono`` (the call's start)."""

    call_id: str
    anchor_wall: float
    anchor_mono: float
    lease_left_s: float | None = None
    sent_ms: list[float] = field(default_factory=list)
    fenced: bool = False  # the call passed the fence: from here on it owes the transcript one line, whatever its end
    session: GateSession | None = None  # set once the console mutex is held (the cancel path reads its flags)
    neutral: str = ""  # how a cancel / deadline / lost guard ended the input: "guard" | "direct" | "failed" | ""
    body_started: bool = False  # the tool's own code ran: a cancel from here on may have left something half done

    @classmethod
    def new(cls, console: Console, tool_use_id: str | None = None) -> CallInfo:
        """A call starting now; ``call_id`` is the MCP tool-use id when the client sent one."""
        return cls(tool_use_id or f"call-{uuid.uuid4().hex[:12]}", console.clock.wall(), console.clock.mono())

    def note_sends(self, outcome: PlayOutcome) -> None:
        """Add one play's send times, re-based on this call's anchor."""
        shift = (outcome.anchor_mono - self.anchor_mono) * 1000.0 if outcome.anchor_mono else 0.0
        self.sent_ms.extend(round(shift + ms, 1) for ms in outcome.sent_ms)


class GateSession:
    """Handed to a console tool's body once checks 1-7 passed; the mutex is held until it returns.

    A multi-play tool calls ``recheck()`` between plays (checks 5 and 6). All input goes through
    ``play()``, which applies the unreachable/lost rules.
    """

    def __init__(self, gate: Gate, spec: ToolSpec, budget: ToolBudget, call: CallInfo | None = None) -> None:
        self._gate = gate
        self.spec = spec
        self.budget = budget
        self.call = call or CallInfo.new(gate.console)
        self.console = dataclasses.replace(gate.console, guard=_GuardView(self, gate.console.guard))
        self.played = False  # sticky: some play of this tool reached the guard
        self.settled = False  # proven settled since the last play (menu closed / app proven running): see settle()
        self.settled_reason = ""
        self._gdb_checked = False
        self.input_arm_checked = False  # the link's input ARM step ran once in this call
        self.arm_byte: str | None = None  # "unreadable": STATUS byte 110 could not be read on a console with ARM; the play went the old way (N4)
        self.debugger_arm_sent = False  # check 7's ARM of the debugger was answered OK in this call: a later refusal is FAILED (S1)
        self.debugger_started_by_link = False  # ... and the console said the link started it: the launch hook owes the DISARM (S2)
        self.latched = False  # this session already latched (or wrote latch-pending)
        self.latch_seen: str | None = None
        self.latch_error = ""  # why the durable latch could not be written (the in-memory latch holds)
        self.effect_pending: str | None = None  # PLAN 3.4/7.1: an effect may be under way that this call cannot undo
        self.effect_reason: Reason = Reason.PROBE_MARKER_UNSURE  # the reason every marked exit answers with (A1 6.8)
        self.state_sent = False  # sticky: a state-changing send went out; with no mark, a late REFUSED is FAILED (A1 6.8)
        self._scope: anyio.CancelScope | None = None  # the deadline scope of the body (``time_left_s``)

    def mark_effect_pending(self, text: str, reason: Reason = Reason.PROBE_MARKER_UNSURE) -> None:
        """Mark that something was sent whose effect this call can no longer take back (the probe's commit marker, from
        its open packet on). While the mark is set the call can only end UNKNOWN + latch: a deadline, an unexpected error, a
        GDB failure, a refusal, a cancel, or a body that returns any result. ``text`` says what may be under way.

        ``reason`` is the reason every marked exit answers with (AMENDMENT-1 6.8, review 2 B1); the default keeps the
        probe's ``PROBE_MARKER_UNSURE``. Marking again replaces text and reason (a call may re-mark, never clear, as its
        step changes). A plain pair of attribute writes, so a worker thread may call it (``put_new``'s ``on_sent``): the
        reason is written first, because ``effect_pending`` is what the loop thread tests. Nothing here sends input, and
        no exit of a marked call goes through ``_stop_input``."""
        self.effect_reason = reason
        self.effect_pending = text or "an effect may be under way"

    def clear_effect_pending(self) -> None:
        """Clear the mark: the transport reached its verdict (what happened is known). A cancel never calls this.
        ``state_sent`` stays (it is sticky for the call)."""
        self.effect_pending = None

    def mark_state_sent(self) -> None:
        """Record that a state-changing send is about to go out (or went out): the console state may differ from the one
        the call started with. Sticky, never cleared in the call; a plain attribute write, so a worker thread may call it.

        While it is set and no effect mark is out, the gate answers FAILED instead of REFUSED for a ``Refused`` a helper
        raises or a body returns ("nothing was sent" is no longer true), and a cancel is FAILED ``CANCELLED`` (the caller
        guarantees the end state was proven: with no mark out, the last send's verdict is in). ``_deadline`` stays FAILED
        ``DEADLINE``. A mark always wins over this flag (UNKNOWN + latch), and so does a played, unsettled input."""
        self.state_sent = True

    def time_left_s(self) -> float:
        """Seconds left of this call's deadline (``fail_after`` scope's deadline minus now); the tool's whole budget
        before the body started. The probe's pre-marker budget check reads it: a stopwatch started in the body would be too high."""
        scope = self._scope
        if scope is None:
            return self.budget.deadline_s
        return scope.deadline - anyio.current_time()

    @asynccontextmanager
    async def extra_time(self, limit_s: float) -> AsyncIterator[None]:
        """Room in this call's deadline for a step that has its own time (the link's ARM step, B1): the deadline moves out by
        ``limit_s`` at once and, when the step ends, back by what it did not use, so the tool's own budget is untouched.
        With no deadline scope (a body called directly) nothing changes."""
        scope = self._scope
        if scope is None:
            yield
            return
        started = anyio.current_time()
        scope.deadline += limit_s
        try:
            yield
        finally:
            scope.deadline -= max(limit_s - (anyio.current_time() - started), 0.0)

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
            await self._gate.check_gdb(self)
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
        if self.call.lease_left_s is None:
            self.call.lease_left_s = status.lease_s  # the lease when the call started (transcript)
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

    async def play(
        self, script: Sequence[Step], lease_required_s: float | None = None, *, origin: Origin = "tool"
    ) -> PlayOutcome:
        """Check 5 and 6, then play. Guard gone before = Refused; lost during = neutral + pending.

        ``lease_required_s`` replaces the tool's whole-run lease requirement for this play (a macro's later
        plays need only what they still use). Every step is told to the context tracker here, once, so the
        context rules hold for input from any lane (no tool notes its input itself).

        ``origin`` (``macro`` / ``a_probe`` / ``tool``) tells the context tracker whose input this is: while the
        Rosalina menu is deferred ``admit`` refuses what PLAN 3.1 does not allow, before any packet. Inside a call
        that already played, that refusal is classed UNKNOWN + latch by ``_classified`` (input was already sent)."""
        try:
            steps = validate_script(script)
        except ScriptError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"invalid script: {exc}") from exc
        await self._gate.ensure_input_armed(self)
        link = self._gate.link
        if link.due and self.spec.name not in HEALTH_TOOLS:
            raise Refused(Reason.HEALTH_DUE, f"{link.due}; run n3ds_ir_health (test app) or n3ds_screenshot first")
        await self.recheck(lease_required_s)
        from threeds_mcp.input._rules import note_names  # noqa: PLC0415 - deferred: input imports this module

        names = note_names(steps)  # buttons / TOUCH / analog directions of the whole play: keeps() reads a set
        self._gate.console.context.admit(names, origin)  # Refused(MENU_UNPROVEN) before any packet
        self._gate.console.context.note_input(names, origin)
        was_played, was_settled = self.played, self.settled
        self.played = True
        self.settled = False
        outcome = await self._gate.console.guard.play(steps)
        if not outcome.reached:
            self.played, self.settled = was_played, was_settled  # never left the process; an earlier play still counts
            raise Refused(Reason.GUARD_UNREACHABLE, outcome.error)
        self.call.note_sends(outcome)
        if outcome.lost:
            await self._gate.guard_lost(self, outcome.error)
            raise Unknown(Reason.GUARD_LOST, "the guard went away during a play; neutral sent directly")
        return outcome


class _GuardView:
    """The guard as a tool body sees it: ``play`` is ``GateSession.play`` (rechecks, ``played`` bookkeeping,
    unreachable/lost rules); every other op goes straight to the real guard."""

    def __init__(self, session: GateSession, guard: Any) -> None:
        self._session = session
        self._guard = guard

    async def play(
        self, script: Sequence[Step], lease_required_s: float | None = None, *, origin: Origin = "tool"
    ) -> PlayOutcome:
        return await self._session.play(script, lease_required_s, origin=origin)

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
        link: LinkWatch | None = None,
        not_registered_hint: Callable[[str], str | None] | None = None,
    ) -> None:
        self.console = console
        self.link = link or LinkWatch()
        self.identity = identity
        self.directory = directory or state_dir()
        self._registered = registered
        self._not_registered_hint = not_registered_hint  # step 1: why a tool is missing (the tool group), or None
        self._lock = lock or MachineLock(self.directory)
        self._mutex = anyio.Lock()
        self.memory_latch: str | None = None  # set only when the durable latch could not be written
        self._catch_probe: Callable[[], bool] = lambda: False  # True while a catch session is live (R1.5)
        self._job_probe: Callable[[], str | None] = lambda: None  # the id of the running background job, or None
        self._token: anyio.lowlevel.EventLoopToken | None = None  # the event loop, for a job thread that must latch
        self.radio: Any = None  # the "off until" record's reader (``radiorecord.RadioGate``); None: no record is looked for
        self.arm_link: ArmService | None = None  # set by the wiring where the link route has ARM (M5-1); None: ARM never sent from here
        self.in_flight = 0  # CONSOLE calls between entering the gate and their transcript line (W2: PASS waits for 0)
        self.owed_arm_bits: dict[str, int] = {}  # console id -> link-armed bits a killed server left owing a DISARM (R1.13; LaunchArming loads them)
        self.recovered_catches: list[str] = []  # the latch texts written at start from stale catch records (for the status line)
        self.recover_catch_records()

    def recover_catch_records(self) -> None:
        """Before any tool is served (KIT-PLAN R1.13): for each catch record whose server pid is dead, latch UNKNOWN
        ``catch_lost_stopped`` (stopped, or any ``Z`` set) or ``catch_lost`` (running) on its console id, keep its armed bits owed
        for the first ``n3ds_catch_end``/``n3ds_kill`` after the clear, and remove the record. Synchronous: the pending record
        is written before the first gate check. A record whose server is alive is left alone."""
        from threeds_mcp.gdb import catchrecord  # noqa: PLC0415 - deferred: the gdb package imports this module through the input tools

        # S10 / S-K1-1: a live server pid counts only while it holds the machine lock. The file's pid is trusted only when the
        # flock is really held; after a kill -9 the file still names the dead server and its pid may have been reused.
        holder = None if self._lock.unheld() else self._lock.holder()
        for record in catchrecord.stale_at_start(self.directory, holder.pid if holder is not None else None):
            reason = Reason.CATCH_LOST_STOPPED if record.stopped_like else Reason.CATCH_LOST
            fix = with_fix_line(reason, "", ResultClass.UNKNOWN)
            text = f"{reason.value}: the server that held this catch ended without closing it. {fix}"
            self._invalidate_context()
            self._write_pending(None, text)
            self._note_run_latch(text)
            self.recovered_catches.append(text)
            if record.armed_bits:
                self.owed_arm_bits[record.console_id] = self.owed_arm_bits.get(record.console_id, 0) | record.armed_bits
            catchrecord.remove(record.console_id, self.directory)

    @property
    def console_id(self) -> str:
        """The one console's id (``n1``) until MULTI-CONSOLE's slots land (KIT-PLAN R1.14)."""
        return ONE_CONSOLE_ID

    @property
    def lock(self) -> MachineLock:
        """The machine-wide lock."""
        return self._lock

    @property
    def busy(self) -> bool:
        """True while a console tool holds the mutex or a background job (a folder copy) runs or a catch session is live: the machine lock is never
        released under one (``release_if_idle``, ``n3ds_release``)."""
        return self._mutex.locked() or self._job_probe() is not None or self._catch_probe()

    @asynccontextmanager
    async def idle_catch_guard(self) -> AsyncIterator[bool]:
        """The idle end of a running catch (R1.6) runs inside this: it yields True holding the gate's mutex, or False at once when a tool
        holds it (the tick never waits on a tool). The one place outside the gate that takes the mutex, so none reads ``_mutex``."""
        if self._mutex.locked():
            yield False
            return
        async with self._mutex:
            yield True

    def set_catch_probe(self, probe: Callable[[], bool]) -> None:
        """Tell the gate how to see a live catch session: ``probe()`` is True while one holds the console (R1.5)."""
        self._catch_probe = probe

    def set_job_probe(self, probe: Callable[[], str | None]) -> None:
        """Tell the gate how to see a background job: ``probe()`` is the running job's id, or None."""
        self._job_probe = probe

    def latch_reason(self) -> str | None:
        """The reason of any latch (the in-memory one, then the two on-disk records), or None. No network; any thread."""
        return self.memory_latch or self.peek_latch()

    def latch_from_thread(self, reason: str) -> None:
        """Latch for a background job's UNKNOWN, from the job's thread: what ``_ensure_latched`` does for a foreground UNKNOWN
        (the guard's durable latch with a short timeout, else the pending record, then the run's note and the context). It runs
        on the server's event loop; with no loop to reach it writes the pending record and the run's note directly."""
        token = self._token
        if token is not None:
            try:
                anyio.from_thread.run(self._latch_for_job, reason, token=token)
                return
            except Exception as exc:  # noqa: BLE001 - a stopped loop, a cancelled task, a guard error: the latch must still land
                LOG.error("job latch could not go through the event loop: %r", exc)
        self._invalidate_context()
        self._write_pending(None, reason)
        self._note_run_latch(reason)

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
        call = CallInfo.new(self.console, tool_use_id)
        counted = spec.kind is Kind.CONSOLE
        if counted:
            self.in_flight += 1
        try:
            try:
                result = await self._run(spec, args, body, tool_use_id, call)
            except anyio.get_cancelled_exc_class():
                if call.fenced:  # SR-1: a call that passed the fence leaves one line, whatever its end
                    await self._record_cancelled(spec, args, call)
                raise
            if result.cls is ResultClass.OK:
                self.link.healthy(spec.name)
            return await self._record(spec, args, result, call)
        finally:
            if counted:
                self.in_flight -= 1

    def _not_registered_text(self, name: str) -> str:
        """The step 1 refusal text: the tool name, plus the hook's hint when it has one. A hook that raises adds nothing."""
        if self._not_registered_hint is None:
            return name
        try:
            hint = self._not_registered_hint(name)
        except Exception:  # noqa: BLE001 - a hint must never turn a refusal into a crash
            LOG.exception("not-registered hint raised")
            return name
        return f"{name}: {hint}" if hint else name

    async def _run(
        self, spec: ToolSpec, args: Mapping[str, Any], body: Body, tool_use_id: str | None, call: CallInfo
    ) -> ToolResult:
        if spec.name not in self._registered():
            return self._finish(refused(Reason.NOT_REGISTERED, self._not_registered_text(spec.name)))
        try:
            budget = spec.budget_for(args)  # argument validation; a CONSOLE tool's budget is taken again below
        except ValueError as exc:
            return self._finish(refused(Reason.BAD_ARGUMENT, str(exc)))
        try:
            verdict = await self.console.fence.consume(spec.name, tool_use_id)
        except Exception as exc:  # noqa: BLE001 - fail closed: a broken fence is a refusal, not a pass
            LOG.exception("fence raised")
            return self._finish(refused(Reason.FENCE_UNAVAILABLE, type(exc).__name__))
        if not verdict.allowed:
            return self._finish(refused(Reason.FENCE_NO_RECORD, verdict.reason))
        call.fenced = True
        if spec.kind is Kind.SAFETY:
            call.session = GateSession(self, spec, budget, call)
            return await self._guarded(call.session, body, args, checks=False)
        try:
            holder = self._lock.acquire()
        except OSError as exc:
            return self._finish(refused(Reason.STATE_DIR_UNUSABLE, f"{type(exc).__name__}: {exc}"))
        if holder is not None:
            return self._finish(refused(Reason.LOCK_HELD, f"held by pid {holder.pid} in {holder.session_dir}"))
        async with self._mutex:
            self._token = anyio.lowlevel.current_token()
            if (job := self._job_probe()) is not None and spec.name not in JOB_PASSES:
                return self._finish(refused(Reason.BUSY, f"folder copy {job} is running; n3ds_job_cancel or wait"))
            try:
                try:
                    budget = spec.budget_for(args)  # SR-3: the budget of the console as it is NOW, not as it was queued
                except ValueError as exc:
                    return self._finish(refused(Reason.BAD_ARGUMENT, str(exc)))
                call.session = GateSession(self, spec, budget, call)
                return await self._guarded(call.session, body, args, checks=True)
            finally:
                self._lock.touch()

    async def _guarded(self, session: GateSession, body: Body, args: Mapping[str, Any], *, checks: bool) -> ToolResult:
        """Run the body with checks 5-7 and classify every exit; then the unconfirmed-halt rule.

        A cancel inside a GDB halt cannot raise ``Unknown`` (lane G): the client counts it in
        ``unconfirmed_halts`` instead. When the count grew during this call the gate latches, whatever the
        body returned or however it ended (a cancel included), and a non-UNKNOWN result becomes UNKNOWN."""
        halts_before = self.console.gdb.unconfirmed_halts
        try:
            result = await self._classified(session, body, args, checks=checks)
        except anyio.get_cancelled_exc_class():
            if self.console.gdb.unconfirmed_halts != halts_before:
                await self._ensure_latched(session, self._halt_note(session))
            raise
        if self.console.gdb.unconfirmed_halts == halts_before:
            return result
        note = self._halt_note(session)
        await self._ensure_latched(session, note)
        if result.cls is ResultClass.UNKNOWN:
            return result
        reason = result.reason or Reason.INTERNAL
        text = f"{result.text}; {note}" if result.text else note
        return self._finish(self._unknown(session, reason, text), session)

    def _halt_note(self, session: GateSession) -> str:
        detail = self.console.gdb.unconfirmed_halt or "a halt was not confirmed as resumed"
        return f"{session.spec.name}: {detail}"

    async def _classified(self, session: GateSession, body: Body, args: Mapping[str, Any], *, checks: bool) -> ToolResult:
        spec = session.spec
        try:
            with anyio.fail_after(session.budget.deadline_s) as scope:
                session._scope = scope
                if checks:
                    await session.recheck()
                    if spec.precheck is not None:
                        spec.precheck(args)  # everything decidable without the console: Refused, zero packets (PLAN 5)
                    if self.radio is not None:  # WIRELESS-OFF.md 26.4, after checks 5 and 6 and before any packet (recheck N S-A)
                        gone = await self.radio.check(session.time_left_s())
                        if self.radio.settled is not None:  # the settle sent frames to the console: they get their own transcript line (B1)
                            await self._record_radio_settle(session.call, self.radio.settled)
                        if gone is not None:
                            if self.radio.latch_text:  # an UNKNOWN settle latches like an UNKNOWN console tool (every UNKNOWN latches)
                                await self._ensure_latched(session, self.radio.latch_text)
                                self.radio.end_record()  # the record ends only after the latch is down (N-2)
                            return self._finish(gone, session)
                    if spec.needs_gdb:
                        await self.check_gdb(session)
                session.call.body_started = True
                result = await body(session)
        except Refused as exc:
            if session.effect_pending is not None:  # a marker is out: whatever refused, its effect is not known
                return await self._pending_unknown(session, session.effect_reason, f"{exc.reason.value}: {exc.text}")
            if session.unsettled:  # a packet already went out in this call: the state is not "nothing sent"
                if exc.reason is Reason.LATCH_SET:
                    self._invalidate_context()  # someone else holds the latch; keep their reason
                else:
                    await self._ensure_latched(session, f"{spec.name}: {exc.reason.value} after a play")
                return self._finish(self._unknown(session, exc.reason, f"{exc.text} (after a play was sent)"), session)
            if session.state_sent:  # a state change went out and nothing is pending: the state is known, it is not "nothing sent"
                return self._finish(failed(exc.reason, f"{exc.text} (after a state change was sent)"), session)
            return self._finish(refused(exc.reason, exc.text), session)
        except Unknown as exc:
            await self._ensure_latched(session, exc.text or exc.reason.value)
            return self._finish(self._unknown(session, exc.reason, exc.text), session)
        except Failed as exc:
            if session.effect_pending is not None:
                return await self._pending_unknown(session, session.effect_reason, f"{exc.reason.value}: {exc.text}")
            if session.unsettled:
                await self._ensure_latched(session, f"{spec.name}: {exc.reason.value} after a play")
                return self._finish(self._unknown(session, exc.reason, f"{exc.text} (after a play was sent)"), session)
            return self._finish(failed(exc.reason, exc.text), session)
        except TimeoutError as exc:
            if scope.cancelled_caught:
                return await self._deadline(session)
            return await self._unexpected(session, exc)  # an inner timeout, not our deadline
        except anyio.get_cancelled_exc_class():
            await self._cancelled(session)
            raise
        except Exception as exc:  # noqa: BLE001 - tool boundary: log, classify, never leak a traceback to the model
            return await self._unexpected(session, exc)
        if session.effect_pending is not None and spec.kind is Kind.CONSOLE:
            # The body returned while its marker's effect is still unsettled (the transport clears the mark only at a
            # verdict): no result can be believed, not even an OK. UNKNOWN + latch, never weaker.
            return await self._pending_unknown(session, session.effect_reason, f"the tool returned {result.cls.value} while an effect was pending")
        if result.cls is ResultClass.UNKNOWN and spec.kind is Kind.CONSOLE:
            await self._ensure_latched(session, f"{spec.name}: {result.text or 'UNKNOWN'}")  # UNKNOWN means latched
        if result.cls is ResultClass.REFUSED and session.state_sent:  # "nothing was sent" is false: same reason, FAILED
            text = f"{result.text} (after a state change was sent)" if result.text else "after a state change was sent"
            result = ToolResult(ResultClass.FAILED, result.reason, text, result.data, result.latch)
        if session.arm_byte is not None:
            result = dataclasses.replace(result, data={**result.data, "arm_byte": session.arm_byte})
        return self._finish(result, session)

    async def _pending_unknown(self, session: GateSession, reason: Reason, text: str) -> ToolResult:
        """UNKNOWN + latch for a call that ended with an effect pending. Never calls ``_stop_input`` (no input was sent)."""
        pending = session.effect_pending or "an effect may be under way"
        await self._ensure_latched(session, f"{session.spec.name}: {reason.value} with an effect pending: {pending}")
        detail = f"{text}; {pending}" if text else pending
        return self._finish(self._unknown(session, reason, detail), session)

    async def _gdb_failure(self, session: GateSession, exc: Any) -> ToolResult:
        """A raw ``GdbError`` keeps its reason and text. A raw ``HaltExpired`` is UNKNOWN + latch: being listed in
        ``osdata`` after the reconnect does not prove the process runs again, and only the GDB tools (which run the
        g_frame proof) may class an expiry as FAILED."""
        from threeds_mcp.gdb.client import HaltExpired  # noqa: PLC0415 - deferred: the gdb package imports this module

        name = session.spec.name
        if session.effect_pending is not None:
            return await self._pending_unknown(session, session.effect_reason, str(exc))  # the original reason is in the text
        if isinstance(exc, HaltExpired):
            await self._ensure_latched(session, f"{name}: {exc}")
            return self._finish(self._unknown(session, Reason.DEADLINE, f"{exc}; not proven running again"), session)
        if session.unsettled:
            await self._ensure_latched(session, f"{name}: {exc.reason.value} after a play")
            return self._finish(self._unknown(session, exc.reason, f"{exc} (after a play was sent)"), session)
        return self._finish(failed(exc.reason, str(exc)), session)

    async def _unexpected(self, session: GateSession, exc: Exception) -> ToolResult:
        from threeds_mcp.gdb.client import GdbError  # noqa: PLC0415 - deferred: the gdb package imports this module
        from threeds_mcp.run import RecordError  # noqa: PLC0415 - deferred: the run package imports this module

        if isinstance(exc, RecordError):
            return await self._body_record_failure(session, exc)
        if isinstance(exc, GdbError):  # a GDB failure a tool body did not map itself (e.g. through a facade caller)
            return await self._gdb_failure(session, exc)
        LOG.error("tool %s raised %r", session.spec.name, exc, exc_info=exc)
        if session.effect_pending is not None:
            return await self._pending_unknown(session, session.effect_reason, f"internal: {type(exc).__name__}")
        if session.unsettled:
            await self._ensure_latched(session, f"{session.spec.name} raised after a play")
            return self._finish(self._unknown(session, Reason.INTERNAL, type(exc).__name__), session)
        return self._finish(failed(Reason.INTERNAL, type(exc).__name__), session)

    async def _body_record_failure(self, session: GateSession, exc: Exception) -> ToolResult:
        """SR-5: a transcript line a tool body wrote (get, put, own-file) could not be made durable. That is the same
        missing evidence as the gate's own record failing, so it latches; the reply says what is known."""
        name = session.spec.name
        reason = f"transcript write failed inside {name}: {exc}"
        LOG.error("%s", reason)
        if session.effect_pending is not None:  # a marker is out (m1's rule): the effect is not known, so this is the marked exit
            pending = session.effect_pending
            await self._ensure_latched(session, f"{reason}; with an effect pending: {pending}")
            return self._finish(self._unknown(session, session.effect_reason, f"{reason}; {pending}"), session)
        await self._ensure_latched(session, reason)
        if name == "n3ds_put":
            known = "the file was written; its record was not, so the server latched"
        else:
            known = "a record of what the tool did could not be written, so the server latched"
        return self._finish(self._unknown(session, Reason.INTERNAL, f"{reason}; {known}"), session)

    @staticmethod
    def _unknown(session: GateSession, reason: Reason, text: str) -> ToolResult:
        if session.latch_error:
            text = f"{text}; the durable latch could not be written ({session.latch_error}); in-memory latch set"
        return unknown(reason, text)

    # ---- check 7 -------------------------------------------------------------------------
    async def check_gdb(self, session: GateSession | None = None) -> None:
        check = await self.console.gdb.check()
        if not check.ok:
            raise Refused(Reason.GDB_UNAVAILABLE, check.error)
        if not check.debugger_on:
            check = await self._arm_debugger(session, check)
        if not check.debugger_on:
            raise Refused(Reason.DEBUGGER_OFF, "enable the debugger in Rosalina's menu")
        accepted = self.console.calibration.accepted_luma()
        if check.version not in accepted:
            text = f"Luma {check.version!r}; accepted: {', '.join(accepted)}"
            if session is not None and session.debugger_arm_sent:  # the version is part of check 7's proof: an OK ARM was sent before it (S1)
                on = "the debugger the link started is on" if session.debugger_started_by_link else "the debugger is on"  # N-2: an ARM answered "already on" did not start it
                raise Failed(Reason.LUMA_VERSION, f"{text}; {on}")
            raise Refused(Reason.LUMA_VERSION, text)

    async def _arm_debugger(self, session: GateSession | None, check: LumaCheck) -> LumaCheck:
        """Check 7 on the link route (PLAN 9.2): port 4000 did not answer, so send ``ARM`` bit 2, then the same proof again. With
        no link route or no ARM capability the check is unchanged (REFUSED ``DEBUGGER_OFF`` by the caller). An OK ``ARM`` followed
        by a failed proof is FAILED, not REFUSED: a service was started and the debugger may be on."""
        if self.arm_link is None or session is None:
            return check
        out = await self.arm_link.arm_debugger(session)
        if out.kind == "none":
            return check
        if out.kind == "unknown":
            raise Unknown(Reason.LINK_UNSETTLED, f"ARM of the debugger could not be proven: {out.text}")
        if out.kind == "refused":
            raise Refused(Reason.DEBUGGER_OFF, f"ARM of the debugger was not sent: {out.text}")
        if out.kind == "failed":
            raise Failed(Reason.LINK_ERROR, f"ARM of the debugger failed: {out.text}")
        session.debugger_arm_sent = True
        session.debugger_started_by_link = out.started
        try:
            await session.recheck()  # N-3: the ARM took up to ARM_STEP_S of extra time; the lease the human gave may be over
        except Refused as exc:
            raise Failed(exc.reason, f"{exc.text}; the debugger is on (the link's ARM turned it on)") from exc
        proof = await self.console.gdb.check()
        if not proof.ok:
            raise Failed(Reason.GDB_UNAVAILABLE, f"ARM of the debugger was answered, then the debugger check failed: {proof.error}; the debugger may be on")
        if not proof.debugger_on:
            raise Failed(Reason.DEBUGGER_OFF, "ARM of the debugger was answered OK, but port 4000 still does not answer; the debugger may be on")
        return proof

    async def ensure_input_armed(self, session: GateSession) -> None:
        """The "input on" step of the link route (PLAN 9.2, ruling Q10): at the first play of a call, when STATUS byte 110 reads
        0, send ``ARM`` bit 1 and owe a health check. No input is sent in that call: the play then ends REFUSED ``HEALTH_DUE`` for
        any tool but the health tools. No link route, no capability or an unreadable byte: nothing changes."""
        if self.arm_link is None or session.input_arm_checked:
            return
        session.input_arm_checked = True
        out = await self.arm_link.arm_input(session)
        if out.kind == "unreadable":  # N4: no ARM on a guess, no refusal on one bad byte; the anomaly is not silent
            session.arm_byte = "unreadable"
            LOG.warning("STATUS byte 110 (input) is unreadable on a console with ARM: no ARM sent, input goes the old way")
        elif out.kind == "armed":
            self.link.owe(out.text)
        elif out.kind == "unknown":
            raise Unknown(Reason.LINK_UNSETTLED, f"ARM of input could not be proven: {out.text}")
        elif out.kind == "failed":
            raise Failed(Reason.LINK_ERROR, f"ARM of input failed: {out.text}")
        elif out.kind == "refused":
            raise Refused(Reason.LINK_ERROR, f"ARM of input was not sent: {out.text}")

    # ---- the unhappy paths -----------------------------------------------------------------
    async def guard_lost(self, session: GateSession, detail: str) -> None:
        """The guard went away during a play: one direct neutral, then the pending latch record."""
        with anyio.CancelScope(shield=True):
            sent = await self._direct_neutral("after the guard was lost")
            session.call.neutral = "direct" if sent else "failed"
            self._write_pending(session, f"guard lost during {session.spec.name}: {detail}")
        self._note_run_latch(f"guard lost during {session.spec.name}: {detail}")
        session.latched = True
        session.latch_seen = f"guard lost during {session.spec.name}"
        self._invalidate_context()

    async def latch_from_task(self, console_id: str, reason: Reason | str, text: str = "") -> None:
        """Latch ``console_id`` for a loss found outside a tool call (a catch session's reader, its idle end, the shutdown,
        the start-up read; KIT-PLAN R1.14): the guard's durable latch, else the pending record, then the run's note.
        ``reason`` is the result reason (``catch_lost_stopped``) and ``text`` the line a human reads in the latch."""
        check_console_id(console_id)
        name = reason.value if isinstance(reason, Reason) else reason
        await self._latch_for_job(f"{name}: {text}" if text else name)

    async def _latch_for_job(self, reason: str) -> None:
        self._invalidate_context()
        done = False
        with anyio.CancelScope(shield=True):
            try:
                with anyio.fail_after(JOB_LATCH_TIMEOUT_S):
                    done = await self.console.guard.latch(self.console_id, reason)
            except Exception as exc:  # noqa: BLE001 - S8: any failure of the durable write falls back to the pending record, then memory
                LOG.error("latch write failed: %r", exc)
                done = False
            if not done:
                self._write_pending(None, reason)
        self._note_run_latch(reason)

    def _write_pending(self, session: GateSession | None, reason: str) -> None:
        """Write latch-pending; if that fails the gate keeps the latch in memory (until restart)."""
        try:
            self.console.guard.latch_pending(self.console_id, reason)
        except Exception as exc:  # noqa: BLE001 - whatever the write raised, the server must stay latched
            LOG.error("latch-pending write failed: %r", exc)
            if session is not None:
                session.latch_error = f"{type(exc).__name__}: {exc}"
            self.memory_latch = self.memory_latch or reason

    def _invalidate_context(self) -> None:
        try:
            self.console.context.invalidate()
        except Exception:  # noqa: BLE001 - never let bookkeeping hide the latch
            LOG.exception("context.invalidate failed")
        try:
            self.console.context.defer("latch")  # a cleared latch leaves the menu deferred (PLAN 3.1 rule 3)
        except Exception:  # noqa: BLE001 - same: bookkeeping never hides the latch
            LOG.exception("context.defer failed")

    async def _ensure_latched(self, session: GateSession, reason: str) -> None:
        """Set the latch once: ask the guard; if it is gone, write the pending record."""
        self._invalidate_context()
        if session.latched:
            return
        with anyio.CancelScope(shield=True):
            done = False
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    done = await self.console.guard.latch(self.console_id, reason)
            except (OSError, TimeoutError):
                done = False
            if not done:
                self._write_pending(session, reason)
        self._note_run_latch(reason)
        session.latched = True
        session.latch_seen = reason

    async def _deadline(self, session: GateSession) -> ToolResult:
        name = session.spec.name
        if session.effect_pending is not None:  # PLAN 3.4: no FAILED DEADLINE after a marker; no input to stop either
            return await self._pending_unknown(session, session.effect_reason, f"{name} exceeded {session.budget.deadline_s:.1f} s")
        if not session.unsettled:
            return self._finish(failed(Reason.DEADLINE, f"{name} exceeded {session.budget.deadline_s:.1f} s"), session)
        await self._stop_input(session, "its deadline", latch_when_acknowledged=True)
        text = f"{name} exceeded {session.budget.deadline_s:.1f} s"
        if session.call.neutral == "failed":
            text += "; the guard did not acknowledge the abort and the direct neutral failed: the console may still hold input"
        return self._finish(self._unknown(session, Reason.DEADLINE, text), session)

    async def _cancelled(self, session: GateSession) -> None:
        """Cancel: the play's socket is already closed; stop the input, shielded (an unacknowledged abort = direct
        neutral + latch, SR-2). A call with an effect pending latches instead, the write shielded, and stops no input
        (it sent none); the mark stays set."""
        if session.effect_pending is not None:
            with anyio.CancelScope(shield=True):
                await self._ensure_latched(session, f"{session.spec.name}: cancelled with an effect pending: {session.effect_pending}")
            return
        if session.unsettled:
            await self._stop_input(session, "a cancel", latch_when_acknowledged=False)

    async def _stop_input(self, session: GateSession, why: str, *, latch_when_acknowledged: bool) -> None:
        """After a play, at a cancel or the deadline: ask the guard to abort. An abort it did not acknowledge within
        ``ABORT_ACK_S`` (dead, wedged, error) may never have reached Luma, which keeps the last injected input: send
        the direct neutral and latch. Records which happened in ``call.neutral``."""
        name = session.spec.name
        if await self._abort_shielded():
            session.call.neutral = "guard"
            if latch_when_acknowledged:
                await self._ensure_latched(session, f"{name} exceeded its deadline after a play")
            return
        with anyio.CancelScope(shield=True):
            sent = await self._direct_neutral(f"after {why} (abort not acknowledged)")
        session.call.neutral = "direct" if sent else "failed"
        outcome = "direct neutral sent" if sent else "the direct neutral failed, the console may still hold input"
        await self._ensure_latched(session, f"{name}: abort not acknowledged after {why}; {outcome}")

    async def _abort_shielded(self) -> bool:
        """Ask the guard to abort; True only when it acknowledged within ``ABORT_ACK_S``."""
        with anyio.CancelScope(shield=True):
            try:
                with anyio.fail_after(ABORT_ACK_S):
                    return bool(await self.console.guard.abort())
            except Exception as exc:  # noqa: BLE001 - any failure of the abort means "not acknowledged": fail closed
                LOG.error("abort was not acknowledged: %r", exc)
                return False

    async def _direct_neutral(self, context: str) -> bool:
        """One direct neutral to the console host (bounded); True when it was sent. Call inside a shield."""
        try:
            with anyio.fail_after(CLEANUP_TIMEOUT_S):
                await self.console.neutral()
        except (OSError, TimeoutError, ValueError) as exc:
            LOG.error("direct neutral failed %s: %r", context, exc)
            return False
        return True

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

    async def _record_cancelled(self, spec: ToolSpec, args: Mapping[str, Any], call: CallInfo) -> None:
        """SR-1: the transcript line of a call that was cancelled after it passed the fence. The write is shielded and
        bounded; one that cannot be written latches. The class says what may have happened:

        * the tool's code never ran: REFUSED ``cancelled`` (nothing was sent);
        * latched, or input sent and not settled: UNKNOWN;
        * input that had settled, and nothing else under way: FAILED ``cancelled`` (the console state is known);
        * a state change sent (``mark_state_sent``) and no effect mark out: FAILED ``cancelled`` (the end state was
          proven; a marked call is UNKNOWN with the mark's reason, through ``_cancelled``'s latch);
        * any other cancel while the tool's code ran (a transfer or a read cut off midway): UNKNOWN. Strict for a read,
          but a cancelled body cannot prove what it left behind, so it fails closed.
        """
        session = call.session
        if session is None or not (call.body_started or session.latched or session.effect_pending is not None or session.debugger_arm_sent):
            result = self._finish(refused(Reason.CANCELLED, "cancelled before anything was sent"), session)  # check 7's ARM sets a mark before body_started
        elif session.latched or session.unsettled or session.effect_pending is not None:
            if session.effect_pending is not None and not session.latched:
                # a mark is out but the latch was not written (``_cancelled`` always writes it; this fails closed): latch now
                with anyio.CancelScope(shield=True):
                    await self._ensure_latched(session, f"{spec.name}: cancelled with an effect pending: {session.effect_pending}")
            result = self._unknown_cancel(session)
        elif session.state_sent:
            # review 3 M1: a state change went out, no mark is out, so the last send's verdict (or a proven abort path) is in
            result = self._finish(failed(Reason.CANCELLED, "cancelled after a state change; the end state was proven"), session)
        elif session.played:
            result = self._finish(failed(Reason.CANCELLED, "cancelled; nothing was left half done"), session)
        elif session.debugger_arm_sent and not call.body_started:  # check 7's ARM was answered OK, then the cancel came
            result = self._finish(failed(Reason.CANCELLED, "cancelled after the link's ARM turned the debugger on; it is on now"), session)
        else:
            text = "cancelled while the tool ran; it may be half done"
            with anyio.CancelScope(shield=True):
                await self._ensure_latched(session, f"{spec.name}: {text}")
            result = self._finish(self._unknown(session, Reason.CANCELLED, text), session)
        with anyio.CancelScope(shield=True):
            await self._record(spec, args, result, call, bounded=True)

    def _unknown_cancel(self, session: GateSession) -> ToolResult:
        if session.effect_pending is not None:
            return self._finish(self._unknown(session, session.effect_reason, f"cancelled; {session.effect_pending}"), session)
        return self._finish(self._unknown(session, Reason.CANCELLED, "cancelled after input or a halt may have been sent"), session)

    async def _record(
        self, spec: ToolSpec, args: Mapping[str, Any], result: ToolResult, call: CallInfo, *, bounded: bool = False
    ) -> ToolResult:
        """Write the call's transcript line. A line that cannot be made durable (``RecordError``) LATCHES: a
        console call without its line is missing evidence; the reply then names the latch. Other faults are
        logged only (a transcript bug must never turn a finished call into an exception). ``bounded``: the write
        of an interrupted call must finish within ``RECORD_BOUND_S`` or the server latches."""
        from threeds_mcp.run import RecordError  # noqa: PLC0415 - deferred: the run package imports this module

        luma = self.console.gdb.last_luma()
        entry: dict[str, Any] = {
            "tool": spec.name,
            "args": dict(args),
            "class": result.cls.value,
            "reason": result.reason.value if result.reason else "",
            "latch": result.latch or "",
            "call_id": call.call_id,
            "anchor_wall": call.anchor_wall,
            "anchor_mono": call.anchor_mono,
            "sent_ms": list(call.sent_ms),
            "lease_left_s": call.lease_left_s,
            "luma": luma.version if luma is not None else "",
        }
        if call.neutral:
            entry["neutral"] = call.neutral
        artifacts = _artifacts(result)
        if artifacts:
            entry["artifacts"] = artifacts
        if spec.kind is not Kind.CONSOLE:
            entry["console"] = False  # W2: PASS needs at least one real console call
        try:
            with anyio.move_on_after(RECORD_BOUND_S if bounded else math.inf) as bound:
                self.console.run.record(entry)
                if bounded:
                    await anyio.sleep(0)  # a checkpoint, so an overrun of the bound is noticed
            if bound.cancelled_caught:
                raise RecordError(f"not written within {RECORD_BOUND_S:.0f} s")
        except NotImplementedError:
            return result  # the transcript lane is not wired (tests with UnbuiltRun)
        except RecordError as exc:
            reason = f"transcript write failed: {exc}"
            LOG.error("%s (%s)", reason, spec.name)
            await self._latch_outside_session(reason)
            return ToolResult(result.cls, result.reason, result.text, result.data, result.latch or reason)
        except Exception as exc:  # noqa: BLE001 - a transcript fault must never turn a finished call into an exception
            LOG.error("transcript record failed: %r", exc)
        return result

    async def _record_radio_settle(self, call: CallInfo, settle: Any) -> None:
        """The transcript line of the frames a settle of an earlier ``wait=false`` Wi-Fi off sent (its own line, before the call's)."""
        from threeds_mcp.run import RecordError  # noqa: PLC0415 - deferred: the run package imports this module

        entry: dict[str, Any] = {
            "tool": "radio_settle", "args": {}, "class": settle.cls, "reason": settle.code, "latch": "",
            "call_id": f"{call.call_id}-radio", "anchor_wall": call.anchor_wall, "anchor_mono": call.anchor_mono, "sent_ms": [],
            "lease_left_s": call.lease_left_s, "luma": "",
        }
        try:
            self.console.run.record(entry)
        except NotImplementedError:
            return  # the transcript lane is not wired (tests with UnbuiltRun)
        except RecordError as exc:
            reason = f"transcript write failed: {exc}"
            LOG.error("%s (radio settle)", reason)
            await self._latch_outside_session(reason)
        except Exception as exc:  # noqa: BLE001 - a transcript fault must never turn a finished call into an exception
            LOG.error("transcript record failed: %r", exc)

    async def _latch_outside_session(self, reason: str) -> None:
        """Latch when no tool session is left (the transcript path): the guard, else latch-pending, else memory."""
        with anyio.CancelScope(shield=True):
            done = False
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    done = await self.console.guard.latch(self.console_id, reason)
            except (OSError, TimeoutError):
                done = False
            if not done:
                try:
                    self.console.guard.latch_pending(self.console_id, reason)
                except Exception as exc:  # noqa: BLE001 - whatever the write raised, the server must stay latched
                    LOG.error("latch-pending write failed: %r", exc)
                    self.memory_latch = self.memory_latch or reason
        self._note_run_latch(reason)
        self._invalidate_context()

    def _note_run_latch(self, reason: str) -> None:
        """Tell the open run a latch was set (W2: PASS is then refused even after the latch is cleared)."""
        try:
            self.console.run.note_latch(reason)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never hide the latch itself
            LOG.error("run.note_latch failed: %r", exc)


ARTIFACT_KEYS = ("paths", "saved")  # result data keys that name host files this call wrote


def _artifacts(result: ToolResult) -> list[dict[str, str]]:
    """``[{"path", "sha1"}]`` for the host files a result names (screenshot PNGs, a fetched file)."""
    found: list[str] = []
    for key in ARTIFACT_KEYS:
        value = result.data.get(key)
        if isinstance(value, str) and value:
            found.append(value)
        elif isinstance(value, Mapping):
            found.extend(v for v in value.values() if isinstance(v, str) and v)
    out = []
    for path in found:
        try:
            digest = hashlib.sha1(Path(path).read_bytes()).hexdigest()  # noqa: S324 - an identity checksum, not security
        except OSError:
            digest = ""
        out.append({"path": path, "sha1": digest})
    return out
