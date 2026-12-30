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

import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import logging
import math
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import anyio
import anyio.from_thread
import anyio.lowlevel

from threeds_mcp.config import state_dir
from threeds_mcp.guardapp import words
from threeds_mcp.link.livefiles import FOLDER_NAME, showing
from threeds_mcp.link.timing import CONNECT_TIMES
from threeds_mcp.rosalina.ledger import LedgerError, LedgerStore
from threeds_mcp.script import ScriptError, Step, validate_script
from threeds_mcp.server import switches
from threeds_mcp.server.deadlines import ABORT_ACK_S, CLEANUP_TIMEOUT_S, LOCK_IDLE_RELEASE_S, RECORD_BOUND_S, ToolBudget  # the three bounds moved to deadlines.py (K7-1), same values
from threeds_mcp.server.fixlines import with_fix_line
from threeds_mcp.server.facade import GUARD_PROTOCOL, Console, GuardStatus, LumaCheck, Origin, PlayOutcome
from threeds_mcp.server.latchfiles import CATCH_STOPPED, NET_FIX_CLASS, ONE_CONSOLE_ID, OTHER_CLASS, POWER_CLASS, check_console_id, read_latch, stricter_class
from threeds_mcp.server.linkwatch import HEALTH_TOOLS, LinkWatch
from threeds_mcp.server.machinelock import LockHolder, MachineLock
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
from threeds_mcp.unattended import seats
from threeds_mcp.unattended.policy import Policy
from threeds_mcp.unattended.toolswitch import TOOL_SWITCH, Refusal, SwitchBoard

if TYPE_CHECKING:
    from threeds_mcp.screens.image import Pixels
    from threeds_mcp.unattended.oneway import OneWay  # it imports this module

LOG = logging.getLogger("threeds_mcp.gate")
LET_GO_DISARM_S = 5.0  # the time ``let_go`` gives the DISARM before the lock is freed

JOB_LATCH_TIMEOUT_S = 2.0  # a background job's UNKNOWN asks the guard this long before the pending record is written
LAUNCH_TOOLS = frozenset({"n3ds_launch", "n3ds_restart", "n3ds_home_and_back"})  # an OK one opened an app (``OneWay``)
LOOK_TOOLS = frozenset({"n3ds_screen", "n3ds_screenshot"})  # their pictures are what the agent was shown
# CONSOLE tools that only send input: the screens window's live view stays on through them. Every other one takes the link for itself.
INPUT_TOOLS = frozenset({"n3ds_press", "n3ds_touch", "n3ds_swipe", "n3ds_circle", "n3ds_cstick", "n3ds_sequence"})
VIEW_STAYS = INPUT_TOOLS | {"n3ds_screen"}  # these leave the window's live view running
VIEW_WAIT_S = 1.5  # a tool waits at most this long for the live view to step aside, then goes on
VIEW_POLL_S = 0.05
JOB_PASSES = frozenset({"n3ds_tree_put"})  # CONSOLE tools that stay allowed while a folder copy runs (it refuses itself, under the mutex)
SHIELD_LIMIT_S = 5.0  # default bound of ``GateSession.shielded``: a shield must never outlive its purpose
# Every lost catch is a person's. The lighter ``catch_lost`` would let a check restart the console, and a restart froze it once while the app
# stood still. "running" in the session is no proof: a read halts the app too, and a late ``+`` can be another packet's. It costs little: a
# link lost while the app runs is first put to the proof that the app still moves, and only a proof that fails latches.
LOST_CATCH = frozenset({Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED})
# The network fixture's latches: a listener on this Mac may still be up, or its log cannot be read. No automatic check looks at
# either, so their class has none and a person clears them; as ``other`` a recovery could clear one after checks of the console.
NET_FIX_LATCH = frozenset({Reason.NET_STOP_UNCONFIRMED, Reason.NET_LOG_UNREADABLE})
TOOL_CLASSES = {  # the latch class of a tool whose effect mark was out (``Gate._class_for``); a tool that is not here is ``other``
    "n3ds_title_install": "install", "n3ds_title_delete": "install",
    "n3ds_put": "link_write", "n3ds_rm": "link_write", "n3ds_mkdir": "link_write", "n3ds_rename": "link_write", "n3ds_tree_put": "link_write",
    "n3ds_wireless_off": "wireless",
    "n3ds_power_off": "power",
}  # fmt: skip


@dataclass(frozen=True)
class StepTag:
    """Names one tool call of a recipe step (Phase 4 PLAN 8). The transcript line of the call carries ``parent_call`` and
    ``step`` built from it."""

    run_id: str
    index: int  # 0-based over main then finally
    step_id: str
    call: int  # 0-based tool call within the step (pull, mark, advances)
    final: bool
    acts: bool  # review 2 B1: the step's kind is A or I (passed to ``absorb``)
    retry: bool = False  # v6 (review 4 B2): a drops_link link-back try; point 9 calls ``absorb_try``, not ``absorb``
    soft: bool = False  # B2 (M4): an expected-failure child (a shot, a hang check); a FAILED one does not raise the parent's worst class


class StepToken:
    """Opaque. One per CONSOLE call, made under the mutex (review m21): ``Gate.run_step`` takes a parent only while the
    parent's token is the gate's current one, i.e. while the parent's call still holds the mutex."""

    __slots__ = ("serial",)
    _counter = 0

    def __init__(self) -> None:
        StepToken._counter += 1
        self.serial = StepToken._counter

    def __repr__(self) -> str:
        return f"StepToken({self.serial})"


@dataclass(frozen=True)
class StepOutcome:
    """What ``Gate.run_step`` returns for one tool call of a step."""

    result: ToolResult  # as recorded (its latch named)
    call_id: str
    record_failed: bool  # m20: the step's line could not be written (the gate latched)
    cancelled: bool  # the step ended with the ``CANCELLED`` reason (a cancel that reached the parent is re-raised, not returned)


Observer = Callable[[str, Kind, str], None]  # (tool name, kind, call_id), called at fence pass


def step_sent_state(cls: ResultClass, *, acts: bool, played: bool, marked: bool) -> bool:
    """Review 2 B1, pure: did a step's child call send state? ``(cls in {OK, FAILED, UNKNOWN} and (acts or played or marked))
    or cls is FAILED``. So an OK ``launch`` (``vRun``) or ``close`` (``k``), which play no input, count; a REFUSED child never
    does; FAILED means "something was sent" whatever the step's kind. Used by ``absorb``, by the runner's call-kind rule and by
    the tracker's ``launch`` transition."""
    if cls is ResultClass.FAILED:
        return True
    return cls in (ResultClass.OK, ResultClass.UNKNOWN) and (acts or played or marked)


_SEVERITY = {ResultClass.OK: 0, ResultClass.REFUSED: 1, ResultClass.FAILED: 2, ResultClass.UNKNOWN: 3}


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
    sent and the play goes the old way) ``unknown`` (the outcome could not be proven: the gate latches) or ``unproven`` (strict only, R2-B1: no authenticated STATUS from this link)."""

    kind: str
    text: str = ""
    started: bool = False  # ``armed`` only: the console's answer says the LINK started the service (state 1), not that it was on already


@dataclass(frozen=True)
class MenuProof:
    """What one ``ARM`` of input said about the Rosalina menu (the console refuses ``ARM`` with BUSY while the menu is open, also
    when input is already on). ``kind``: ``closed`` (the console itself answered started or already on), ``open_or_busy``,
    ``unproven`` (no ARM capability, no answer, an answer settled from STATUS, any other answer) or ``unknown`` (the outcome
    could not be proven: the gate latches). ``started``: ``closed`` only, this ARM started input."""

    kind: str
    text: str = ""
    started: bool = False


@dataclass(frozen=True)
class Look:
    """One look at the console: the running title (0: none, None: the build does not say) and, when a picture was asked for and
    is whole, the pixels by "top" and "bottom"."""

    title: int | None
    pixels: dict[str, Pixels] | None


class LookRefused(Refused):
    """A ``Refused`` that hands the agent the pictures it has to look at: ``(name, png)`` pairs."""

    def __init__(self, reason: Reason, text: str, images: tuple[tuple[str, bytes], ...]) -> None:
        super().__init__(reason, text)
        self.images = images


class ArmService(Protocol):
    """The link's ARM for the gate; the wiring supplies it (the gate may not import ``link/`` or ``server/linkrun``)."""

    async def arm_debugger(self, session: GateSession) -> ArmOutcome: ...

    async def arm_input(self, session: GateSession, *, strict: bool = False) -> ArmOutcome: ...

    async def prove_menu_closed(self, session: GateSession) -> MenuProof: ...

    async def delete_setting(self, session: GateSession) -> str | None: ...

    async def menu_config(self, session: GateSession) -> str | None: ...

    async def look(self, session: GateSession, wants_picture: Callable[[int | None], bool]) -> Look | None: ...


@dataclass
class CallInfo:
    """What the transcript line of one gated call carries besides tool/args/class/reason/latch (TRANSCRIPT.md).

    ``sent_ms`` are the send times of every play of the call, in ms after ``anchor_mono`` (the call's start). ``places`` are
    the words for where each script of an unattended call started, in the order played."""

    call_id: str
    anchor_wall: float
    anchor_mono: float
    lease_left_s: float | None = None
    sent_ms: list[float] = field(default_factory=list)
    places: list[str] = field(default_factory=list)
    fenced: bool = False  # the call passed the fence: from here on it owes the transcript one line, whatever its end
    session: GateSession | None = None  # set once the console mutex is held (the cancel path reads its flags)
    neutral: str = ""  # how a cancel / deadline / lost guard ended the input: "guard" | "direct" | "failed" | ""
    body_started: bool = False  # the tool's own code ran: a cancel from here on may have left something half done
    parent_call_id: str = ""  # a recipe step's call: the ``n3ds_recipe_next`` call it ran inside (Phase 4)
    tag: StepTag | None = None  # a recipe step's call: which step (the transcript line carries it)
    record_failed: bool = False  # the transcript line of this call could not be written (``_record`` latched)
    parts_ms: dict[str, float] = field(default_factory=dict)  # the first play: when it reached the guard, when the guard answered, the send
    connects_ms: list[float] = field(default_factory=list)  # each link connect made while the call's body ran
    by_client: bool = False  # the client called this tool itself (its fence token says so); False for a step, a recipe, a runner (CLOSE-SWITCH part B)
    joint: JointCall | None = None  # a step of ``n3ds_together``

    @classmethod
    def new(cls, console: Console, tool_use_id: str | None = None) -> CallInfo:
        """A call starting now; ``call_id`` is the MCP tool-use id when the client sent one."""
        return cls(tool_use_id or f"call-{uuid.uuid4().hex[:12]}", console.clock.wall(), console.clock.mono())

    def note_sends(self, outcome: PlayOutcome) -> None:
        """Add one play's send times. The guard's are monotonic ms; the line's are ms after this call's anchor."""
        self.sent_ms.extend(round(ms - self.anchor_mono * 1000.0, 1) for ms in outcome.sent_ms)

    def since_anchor_ms(self, mono: float) -> float:
        """``mono`` (the console clock) as ms after this call's anchor."""
        return round((mono - self.anchor_mono) * 1000.0, 1)


async def keeper_now(guard: Any) -> bool:
    """True when nobody is at the window now: the guard is asked. Only one that does not answer is taken by the mode it said
    last, so a guard that is gone does not read as a window."""
    status = await guard.status()
    if status.reachable:
        return status.unattended
    return getattr(guard, "last_mode", None) == "unattended"


_GATES: weakref.WeakSet[Gate] = weakref.WeakSet()  # the gates of this process, which is one chat


def held_consoles() -> list[str]:
    """The consoles this chat holds now."""
    return sorted(gate.console_id for gate in tuple(_GATES) if gate.lock.held)


def chat_running() -> str:
    """``still_runs`` of any console of this chat."""
    return next((text for gate in tuple(_GATES) if (text := gate.still_runs())), "")


def note_seat(running: str | None = None) -> None:
    """Write into this chat's seat what it holds and what still runs. Raises ``OSError``."""
    seats.note(consoles=held_consoles(), running=running)


def _lock_held_text(holder: LockHolder) -> str:
    """Who holds the machine lock and, when the holder's last use is known, about when it frees by itself."""
    text = f"held by pid {holder.pid} in {holder.session_dir}"
    if holder.last_used_wall is None:
        return text
    minutes = max(1, math.ceil((LOCK_IDLE_RELEASE_S - (time.time() - holder.last_used_wall)) / 60))
    return f"{text}; frees by itself in about {minutes} min unless a run or a catch keeps it"


def _job_words(job: str) -> str:
    """The running background job as a refusal names it: a module update's id starts ``update-``, an install's ``install-``."""
    kind = "module update" if job.startswith("update-") else "title install" if job.startswith("install-") else "folder copy"
    return f"{kind} {job}"


def module_update_latch(directory: Path) -> str | None:
    """The latch an open module update stands for, or None. It reads the console's update ledger and changes nothing; no file is
    "no open update". A run that died between the apply and its end leaves only this row (``kill -9``, a restart left owed), and
    the console may be in the middle of a trial. It is not part of ``latchfiles.read_latch``: ``--apply`` reads that and must still
    be able to settle the row."""
    try:
        opened = LedgerStore(directory).read().open
    except LedgerError as exc:
        return str(exc)
    return None if opened is None else "a module update is open; run `3ds-mcp rosalina update --settle`"


class GateSession:
    """Handed to a console tool's body once checks 1-7 passed; the mutex is held until it returns.

    A multi-play tool calls ``recheck()`` between plays (checks 5 and 6). All input goes through
    ``play()``, which applies the unreachable/lost rules.
    """

    # Phase 4 (PLAN 5.3). Class-level defaults, so a session built by hand (tests) has them too.
    step_token: StepToken | None = None  # set by ``Gate._run`` under the mutex for a CONSOLE call; ``run_step`` checks it
    at_boundary: bool = False  # a recipe parent is between steps (the runner clears it before each step, ``absorb`` sets it)
    worst_child: ResultClass | None = None  # the worst class a step ended with (UNKNOWN > FAILED > REFUSED > OK)
    worst_reason: Reason | None = None  # ... and its reason
    unattended: bool | None = None  # what the last ``recheck`` of this session read from the guard; None: not asked yet
    effect_seen: bool = False  # sticky: an effect mark was out in this call, cleared or not (the latch class reads it)
    halts_before: int | None = None  # the client's ``unconfirmed_halts`` when this call started; None: not counted
    guard_free: bool = False  # this call of this tool is a read that needs no guard (``ToolSpec.guard_free``)
    guard_waived: bool = False  # the last ``recheck`` found no guard or no lease and let a guard-free read go on

    def __init__(self, gate: Gate, spec: ToolSpec, budget: ToolBudget, call: CallInfo | None = None) -> None:
        self._gate = gate
        self.spec = spec
        self.budget = budget
        self.call = call or CallInfo.new(gate.console)
        self.call_switches: switches.CallSwitches | None = None  # what the guard app's switches said of this call (None: free)
        self.parent_switches: switches.CallSwitches | None = None  # a step: those of the judged call that runs it
        self.console = dataclasses.replace(gate.console, guard=_GuardView(self, gate.console.guard))
        self.played = False  # sticky: some play of this tool reached the guard
        self.settled = False  # proven settled since the last play (menu closed / app proven running): see settle()
        self.settled_reason = ""
        self.abort_acked = False  # the guard acknowledged the abort of this call's last play (set only by ``_stop_input``)
        self._gdb_checked = False
        self.gdb_skipped = False  # this call's tool needs no debugger this time (``ToolSpec.gdb_skip``): check 7 was not asked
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
        self.effect_seen = True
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

    async def fresh_neutral(self) -> bool:
        """Ask the guard for one abort: it answers by sending neutral at once and starting its neutral tail again, also when
        nothing plays. True only when it acknowledged within ``ABORT_ACK_S``. It latches nothing and sends no direct neutral:
        the caller decides what a False means (``n3ds_hold`` raises UNKNOWN)."""
        return await self._gate._abort_shielded()  # noqa: SLF001 - the gate's own shielded abort

    def _note_worst(self, cls: ResultClass, reason: Reason | None) -> None:
        if self.worst_child is None or _SEVERITY[cls] > _SEVERITY[self.worst_child]:
            self.worst_child, self.worst_reason = cls, reason

    def absorb(self, child: GateSession, result: ToolResult, *, acts: bool) -> None:
        """Take a step's child call into this (the recipe parent's) classification (PLAN 4 section 5.3 rule 1). Pure
        bookkeeping, no ``await``, so it is safe in a ``finally``. ``acts`` is the step's kind being A or I.

        * B1 first, for every class: when ``step_sent_state`` holds, ``mark_state_sent()`` (so an OK ``vRun`` / ``k`` marks);
        * OK or FAILED (the end state is proven): ``played |= child.played``, then ``settle`` (between steps the parent is
          never ``unsettled``, as two direct calls are not);
        * REFUSED (nothing sent by it): only ``latch_seen`` is copied, and only for ``LATCH_SET``;
        * UNKNOWN: ``latched``, ``latch_seen``, ``latch_error`` and ``played`` are copied and ``settled`` is cleared
          (review 2 m3: the previous step's settle must not stand over an unproven step);
        * always: ``worst_child`` / ``worst_reason`` (a tie keeps the first), ``at_boundary = True``. The child's
          ``effect_pending`` never leaks.

        B2 (M4): a FAILED child whose tag is ``soft`` does everything above except ``_note_worst``. UNKNOWN and REFUSED are
        unchanged for a soft child (an UNKNOWN still latches and raises the parent to UNKNOWN)."""
        cls = result.cls
        if step_sent_state(cls, acts=acts, played=child.played, marked=child.state_sent):
            self.mark_state_sent()
        tag = child.call.tag
        where = f"step {tag.index}" if tag is not None else "a step"
        if cls is ResultClass.OK or cls is ResultClass.FAILED:
            self.played = self.played or child.played
            self.settle(f"{where} ended {cls.value}")
        elif cls is ResultClass.REFUSED:
            if result.reason is Reason.LATCH_SET and child.latch_seen is not None:
                self.latch_seen = child.latch_seen
        else:
            self._copy_unknown_latch(child)
            self.played = self.played or child.played
        if not (cls is ResultClass.FAILED and tag is not None and tag.soft):
            self._note_worst(cls, result.reason)
        self.at_boundary = True

    def _copy_unknown_latch(self, child: GateSession) -> None:
        self.latched = self.latched or child.latched
        self.latch_seen = child.latch_seen or self.latch_seen
        self.latch_error = child.latch_error or self.latch_error
        self.settled = False

    def absorb_try(self, child: GateSession, result: ToolResult) -> None:
        """A link-back try of a ``drops_link`` step (v6, review 4 B2; PLAN 5.2.2): the child is a retry inside the step's
        window, so only what must never be lost is copied. On UNKNOWN: ``latched``, ``latch_seen`` and ``latch_error``, and
        ``settled`` is cleared. On a REFUSED ``LATCH_SET``: ``latch_seen``. Never ``mark_state_sent``, never ``worst_child``,
        never ``settle`` (a try does not make the parent FAILED by itself), and ``played`` is not copied (a try plays no
        input). No ``await``."""
        if result.cls is ResultClass.UNKNOWN:
            self._copy_unknown_latch(child)
        elif result.cls is ResultClass.REFUSED and result.reason is Reason.LATCH_SET and child.latch_seen is not None:
            self.latch_seen = child.latch_seen
        self.at_boundary = True

    def absorb_class(self, cls: ResultClass, reason: Reason, *, acts: bool) -> None:
        """``absorb``'s class rules (PLAN 5.3 rule 1) for a class the runner derived itself, with no child (v6, review 4 B2):
        the tries ended and the step has its one class. ``played`` is not copied (the tries played no input). An UNKNOWN
        raises ``worst_child`` and, by rule 3, is latched in ``_classified`` even when no try returned UNKNOWN. No ``await``."""
        if step_sent_state(cls, acts=acts, played=False, marked=False):
            self.mark_state_sent()
        if cls is ResultClass.OK or cls is ResultClass.FAILED:
            self.settle(f"a step ended {cls.value}")
        elif cls is ResultClass.UNKNOWN:
            self.settled = False
        self._note_worst(cls, reason)
        self.at_boundary = True

    @property
    def unsettled(self) -> bool:
        """True when input reached the console and nothing has proven it settled since."""
        return self.played and not self.settled

    async def require_gdb(self) -> None:
        """Gate check 7 (Luma version and debugger) for a tool that decides at run time to use GDB.
        Raises ``Refused``. Done once per call."""
        if self.guard_waived:
            raise Refused(Reason.GUARD_UNREACHABLE, "a read that goes on without the guard never uses the debugger")
        if not self._gdb_checked:
            await self._gate.check_gdb(self)
            self._gdb_checked = True

    def full_control_open(self, app: str, title_id: str) -> bool:
        """True when the keeper's rules give full control of this console and list the app ``app`` with ``title_id``."""
        board = self._gate.switches
        return bool(self.unattended) and board is not None and board.full_control_open(self._gate.console_id, app, title_id)

    async def running_title(self) -> int | None:
        """The running title from one STATUS over the link (0: none); None when it cannot be read. No picture, no debugger."""
        if self._gate.arm_link is None:
            return None
        seen = await self._gate.arm_link.look(self, lambda _title: False)
        return None if seen is None else seen.title

    def debugger_was_released(self) -> None:
        """The link stopped the debugger in this call: the next :meth:`require_gdb` asks the gate again."""
        self._gdb_checked = False

    async def recheck(self, lease_required_s: float | None = None) -> GuardStatus:
        """Checks 5 and 6 again. Raises Refused. ``lease_required_s`` defaults to the tool's budget. A step of
        ``n3ds_together`` is also refused here once a stop came: this runs before the step and again before each play."""
        status = await self._recheck(lease_required_s)
        if self.call.joint is not None:
            self.call.joint.check(self._gate.console_id, status.person_stops if status.reachable else None)
        return status

    async def _recheck(self, lease_required_s: float | None) -> GuardStatus:
        required = self.budget.lease_required_s if lease_required_s is None else lease_required_s
        guard = self._gate.console.guard
        if self._gate.memory_latch is not None:
            self.latch_seen = self._gate.memory_latch
            raise Refused(Reason.LATCH_SET, self._gate.latch_how((await guard.status()).unattended))
        status = await guard.status()
        self.guard_waived = False
        # A guard-free read goes on without three findings only: the guard does not answer, does not admit this server, or gives
        # no lease. A keeper (also a dead one) waives nothing, and every latch this Mac holds is asked before anything is waived.
        waivable = self.guard_free and not await keeper_now(guard)
        if waivable:
            self._check_local_latches()
            if not status.reachable:
                return self._waive(status)
        self._check_status(status)
        if not status.bound:
            keeper = status.unattended  # read before the hello: a status that goes unreadable after it names no mode
            ident = self._gate.identity
            if await guard.hello(pid=ident.pid, name=ident.name, code=ident.code):
                status = await guard.status()
            if not status.reachable or not status.bound:
                if keeper or status.unattended:  # nobody can press b: say why the keeper did not take us
                    why = getattr(guard, "last_hello_error", None)
                    if why is None and not status.reachable:
                        raise Refused(Reason.GUARD_UNREACHABLE, status.error or "the guard did not answer")
                    raise Refused(Reason.POLICY_REFUSED, why or "the guard did not admit this server")
                if waivable:
                    if status.reachable:
                        self._check_status(status)
                    return self._waive(status)
                raise Refused(Reason.GUARD_NOT_BOUND, f"click \"Allow 2 hours\" in the guard app, or press b in the guard window (code {ident.code}); with two or more waiting it lists them")
            self._check_status(status)
        self._gate._after_new_hello(status.unattended)  # noqa: SLF001 - here, not at the hello: another console's gate may have said it
        self.unattended = status.unattended
        if status.unattended:  # a keeper grants no minutes: no lease to check, and ``lease_left_s`` stays None
            return status
        if status.lease_s is None or status.lease_s <= 0:
            if waivable:
                return self._waive(status)
            raise Refused(Reason.LEASE_NONE, words.GIVE_LEASE)
        if self.call.lease_left_s is None:
            self.call.lease_left_s = status.lease_s  # the lease when the call started (transcript)
        if status.lease_s < required:
            if waivable:
                return self._waive(status)
            raise Refused(Reason.LEASE_SHORT, f"lease {status.lease_s:.1f} s < required {required:.1f} s")
        return status

    def _waive(self, status: GuardStatus) -> GuardStatus:
        """A guard-free read goes on: nobody is taken to be a keeper, and the call is marked (no preview, no debugger)."""
        self.unattended, self.guard_waived = False, True
        return status

    def _check_local_latches(self) -> None:
        """The latches this Mac holds itself (memory, the latch files, the group, an open module update), asked with no guard."""
        latch = self._gate.latch_reason() or module_update_latch(self._gate.directory)
        if latch is not None:
            self.latch_seen = latch
            raise Refused(Reason.LATCH_SET, "this Mac holds a latch; a read without the guard is refused too. A person looks at the console and clears it")

    def _check_status(self, status: GuardStatus) -> None:
        """Latch (guard + both records), reachability and protocol; Raises Refused."""
        if not status.reachable:
            raise Refused(Reason.GUARD_UNREACHABLE, status.error or "the guard did not answer")
        latch = self._gate.status_latch(status) or read_latch(self._gate.directory) or self._gate.group_latch_reason()
        if latch is not None:
            self.latch_seen = latch
            raise Refused(Reason.LATCH_SET, self._gate.latch_how(status.unattended))
        update = module_update_latch(self._gate.directory)
        if update is not None:
            self.latch_seen = update
            how = ("a person settles the update on this Mac; nothing is pressed until then" if status.unattended else
                   "nothing is pressed until the update is settled on this Mac; an unlock in the guard does not clear it")
            raise Refused(Reason.LATCH_SET, how)
        need = 3 if getattr(self._gate.console.guard, "needs_protocol_3", False) else GUARD_PROTOCOL  # protocol 2 serves one console, n1 (B1)
        if status.protocol < need:
            raise Refused(Reason.GUARD_TOO_OLD, f"guard protocol {status.protocol}, need {need}")
        mismatch = getattr(self._gate.console.guard, "host_mismatch", None)
        text = mismatch(self._gate.console_id) if mismatch is not None else None
        if text is not None:
            raise Refused(Reason.GUARD_HOST_MISMATCH, text)
        self._check_keeper(status)

    def _check_keeper(self, status: GuardStatus) -> None:
        """What a keeper's status says of this console: parked, or refused by its policy; Raises Refused. Parks and policy
        refusals come from the guard's status only: the gate opens no park file and no policy."""
        if status.mode == "window":
            return
        if not status.unattended:
            raise Refused(Reason.POLICY_REFUSED, "the guard names a mode this server does not know")
        console_id = self._gate.console_id
        park = (status.parks or {}).get(console_id)
        if park is not None and park.get("parked") is not False:
            raise Refused(Reason.PARKED, f"{park.get('reason')}: {park.get('hand_step')}")
        refusal = status.refusal_of(console_id)
        if refusal:
            raise Refused(Reason.POLICY_REFUSED, refusal)

    async def is_unattended(self) -> bool:
        """The mode the last ``recheck`` read; with none yet, the guard's status is asked."""
        if self.unattended is None:
            self.unattended = (await self._gate.console.guard.status()).unattended
        return self.unattended

    async def play(
        self, script: Sequence[Step], lease_required_s: float | None = None, *, origin: Origin = "tool"
    ) -> PlayOutcome:
        """Check 5 and 6, then play. Guard gone before = Refused; lost during = neutral + pending.

        ``lease_required_s`` replaces the tool's whole-run lease requirement for this play (a macro's later
        plays need only what they still use). Every step is told to the context tracker here, once, so the
        context rules hold for input from any lane (no tool notes its input itself).

        ``origin`` (``macro`` / ``a_probe`` / ``tool``) tells the context tracker whose input this is: while the
        Rosalina menu is deferred ``admit`` refuses what PLAN 3.1 does not allow, before any packet. Inside a call
        that already played, that refusal is classed UNKNOWN + latch by ``_classified`` (input was already sent).
        A ``tool`` play under a deferred menu first asks the link for a proof that the menu is closed (``MenuProof``);
        the proof covers this one play, and the menu is deferred again when it is over."""
        try:
            steps = validate_script(script)
        except ScriptError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"invalid script: {exc}") from exc
        if await self.is_unattended():
            await self._gate.check_input(self)  # before the ARM: input that is switched off is never armed either
        self._gate.check_in_call(self, "press")  # the guard app's switch, as it is at this play
        await self._gate.ensure_input_armed(self)
        link = self._gate.link
        if link.due and self.spec.name not in HEALTH_TOOLS:
            raise Refused(Reason.HEALTH_DUE, f"{link.due}; run n3ds_screenshot first (n3ds_ir_health settles it too, but only in the test app with the debugger on or a person at the window)")
        await self.recheck(lease_required_s)
        place = await self._gate.check_one_way(self, steps)  # under a keeper a touch or an A needs a look; before any input
        listed = getattr(self._gate.console.guard, "lists_console", None)
        if listed is not None and not listed(self._gate.console_id):  # R2-N10/§2.2: a console the guard does not list fails closed
            raise Refused(Reason.GUARD_NO_CONSOLE, f"the guard does not list {self._gate.console_id}")  # before ``played``: nothing was sent
        from threeds_mcp.input._rules import note_names  # noqa: PLC0415 - deferred: input imports this module

        names = note_names(steps)  # buttons / TOUCH / analog directions of the whole play: keeps() reads a set
        proof = await self._prove_menu(names, origin, lease_required_s)
        try:
            return await self._admit_and_send(steps, names, origin, place, listed is not None, proof)
        finally:
            if proof is not None and proof.kind == "closed":
                self._drop_menu_proof()

    async def _prove_menu(self, names: Sequence[str], origin: Origin, lease_required_s: float | None) -> MenuProof | None:
        """For a ``tool`` input under a deferred menu on the link route: ask for the proof, and on ``closed`` settle the menu.
        None when nothing is asked. A keeper's play asks as a window's does: the proof is the console's own answer. Raises ``Unknown`` (the ARM's outcome is unproven) or ``Refused`` (the ARM itself started
        input, so a health check is owed and nothing is sent in this call)."""
        context, arm_link = self._gate.console.context, self._gate.arm_link
        if origin != "tool" or not names or arm_link is None or context.menu().state != "deferred":
            return None
        proof = await arm_link.prove_menu_closed(self)
        if proof.kind == "unknown":
            raise Unknown(Reason.LINK_UNSETTLED, f"ARM of input could not be proven: {proof.text}")
        if proof.kind != "closed":
            return proof
        if proof.started:
            link = self._gate.link
            link.owe(proof.text)
            if self.spec.name not in HEALTH_TOOLS:
                raise Refused(Reason.HEALTH_DUE, f"{link.due}; no input was sent; run n3ds_screenshot first, then ask again")
        await self.recheck(lease_required_s)  # the ARM took time of its own: the lease may be over (as after check 7's ARM)
        context.settle_menu("arm")
        return proof

    def _drop_menu_proof(self) -> None:
        """An ARM proof speaks for one play only: that input, or a hand, may open the menu afterwards."""
        context = self._gate.console.context
        menu = context.menu()
        if menu.state == "closed" and menu.reason == "arm":  # a latch during the play has already deferred with its own reason
            context.defer("the last proof of a closed menu covered one input only")

    async def _admit_and_send(
        self, steps: Sequence[Step], names: Sequence[str], origin: Origin, place: str | None, listed: bool, proof: MenuProof | None
    ) -> PlayOutcome:
        try:
            self._gate.console.context.admit(names, origin)  # Refused(MENU_UNPROVEN) before any packet
        except Refused as exc:
            if proof is None:
                raise
            raise Refused(exc.reason, f"{exc.text}. No proof from the link: {proof.text}") from exc
        self._gate.console.context.note_input(names, origin)
        was_played, was_settled = self.played, self.settled
        self.played = True
        self.settled = False
        self.abort_acked = False  # a new play: an earlier acknowledgement does not cover it
        if place is not None:  # noted before the send: a call cut in the middle of its script still has it
            self.call.places.append(place)
        asked = self._gate.console.clock.mono()
        if listed:  # the real guard client names the console; a protocol-2 guard ignores the id
            outcome = await self._gate.console.guard.play(steps, console_id=self._gate.console_id)
        else:
            outcome = await self._gate.console.guard.play(steps)
        if not outcome.reached:
            self.played, self.settled = was_played, was_settled  # never left the process; an earlier play still counts
            if place is not None:
                self.call.places.pop()  # this script ran nowhere
            raise Refused(Reason.GUARD_UNREACHABLE, outcome.error)
        if not outcome.started and self.unattended:  # the keeper refused the script: it ran nowhere, and its words say why
            self.played, self.settled = was_played, was_settled
            if place is not None:
                self.call.places.pop()
            raise Refused(Reason.POLICY_REFUSED, outcome.error)
        answered = self._gate.console.clock.mono()
        self.call.note_sends(outcome)
        if not self.call.parts_ms and self.call.sent_ms:
            self.call.parts_ms = {"gate": self.call.since_anchor_ms(asked), "guard": self.call.since_anchor_ms(answered),
                                  "send": self.call.sent_ms[0]}  # fmt: skip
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


@dataclass
class JointCall:
    """What the steps of one ``n3ds_together`` call share. A step that carries it cannot look (the one-way rule treats it as
    a recipe step) and is refused once a stop came."""

    stopped_by: str = ""  # "" until something stopped the call
    person_stops: dict[str, int] = field(default_factory=dict)  # per console id: the guard's count when the call started

    def check(self, console_id: str, person_stops: int | None = None) -> None:
        """``Refused`` when a stop came. ``person_stops`` is the guard's count now, when the caller has just read it."""
        if not self.stopped_by and person_stops is not None and person_stops != self.person_stops.get(console_id, person_stops):
            self.stopped_by = "a person at the guard"
        if self.stopped_by:
            raise Refused(Reason.CANCELLED, f"{self.stopped_by} ended this n3ds_together call; this step sent nothing")


@dataclass
class FenceToken:
    """The dispatcher's proof that one call's hook record was consumed (MULTI-CONSOLE 2.2, R2-N2). Good for one call and the
    one fan-out of it: ``take`` checks the tool name and tool-use id and counts the gates that took it; it is never stored."""

    tool: str
    tool_use_id: str | None
    taken: int = 0
    by_client: bool = False  # set True only by ``Dispatcher.call(by_client=True)``; ``for_step`` tokens are always False
    entered: float = 0.0  # ``time.monotonic`` when the gate that took it had its console's mutex (``n3ds_together``'s timing)
    joint: JointCall | None = None  # set on a step of ``n3ds_together``

    def take(self, tool: str, tool_use_id: str | None) -> bool:
        """True when this token is for ``tool`` and ``tool_use_id``. A fan-out (one gate per console) takes it once each."""
        if tool != self.tool or tool_use_id != self.tool_use_id:
            return False
        self.taken += 1
        return True

    def for_step(self, tool: str) -> FenceToken:
        """MC-3: the token for one step (a tool body) of the call this token proves. It carries the same tool-use id, so a gate that took
        the call's token can run the tools of ``n3ds_group`` without a second hook record; the parent counts it as taken. Only the group's
        step tools get one (MC-23 m3-4); any other name is a ``ValueError`` and nothing is counted."""
        if tool not in GROUP_STEP_TOOLS:
            raise ValueError(f"{tool} is not a step of n3ds_group")
        self.taken += 1
        return FenceToken(tool, self.tool_use_id)

    def for_together_step(self, tool: str, joint: JointCall) -> FenceToken:
        """``for_step`` for a step of ``n3ds_together``, which has its own frozen list."""
        if tool not in TOGETHER_STEP_TOOLS:
            raise ValueError(f"{tool} is not a step of n3ds_together")
        self.taken += 1
        return FenceToken(tool, self.tool_use_id, joint=joint)


GROUP_STEP_TOOLS = frozenset({"n3ds_put", "n3ds_launch", "n3ds_kill", "n3ds_keep_awake", "n3ds_net_release", "n3ds_get", "n3ds_rm", "n3ds_preflight"})
# mc-together: nothing here removes, installs, restarts, launches or nests another call
TOGETHER_STEP_TOOLS = frozenset({"n3ds_screenshot", "n3ds_screen", "n3ds_ls", "n3ds_exists", "n3ds_hash", "n3ds_get", "n3ds_put",
                                 "n3ds_title_list", "n3ds_press", "n3ds_circle", "n3ds_cstick", "n3ds_wait_for_change"})  # fmt: skip


class GateBusy(Exception):
    """``Gate.hold`` found the console's mutex taken within its short try (MC-3: ``n3ds_group`` takes every member's gate or none)."""


#: The gates (by ``id``) whose mutex the current task holds through ``Gate.hold``: a call run inside it passes the gate's other checks and
#: skips only the mutex it already holds (``n3ds_group`` runs each member's tool bodies one after another inside one hold). It is a contextvar,
#: so a task spawned inside the hold inherits the mark and would skip the mutex too; no group step spawns a task today (MC-23 n3-1), and one
#: that does must clear ``_HELD`` first.
_HELD: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar("threeds_mcp_held_gates", default=frozenset())
HOLD_TRY_S = 0.5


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
        console_id: str = ONE_CONSOLE_ID,
    ) -> None:
        self.console = console
        self._console_id = check_console_id(console_id)
        self.token_only = False  # a slot gate under a dispatcher (MULTI-CONSOLE 2.2, R2-N2): a SAFETY or CONSOLE call needs the dispatcher's token
        self.tag_lines = False  # two or more consoles configured: every transcript line carries ``console_id`` (MULTI-CONSOLE 2.3)
        self.require_link_proof = False  # two or more consoles configured (R2-B1): a play first needs an authenticated STATUS from this slot's link
        self.link = link or LinkWatch()
        self.identity = identity
        self.directory = directory or state_dir()
        self._registered = registered
        self._not_registered_hint = not_registered_hint  # step 1: why a tool is missing (the tool group), or None
        self._lock = lock or MachineLock(self.directory)
        self._lock_generation = self._lock.generation  # another value later: the lock was away (``_after_new_lock``)
        self._hello_count = 0  # the guard's ``hello_count`` this gate saw last (``_after_new_hello``)
        self._mutex = anyio.Lock()
        _GATES.add(self)  # this chat's seat names the consoles its gates hold
        self.recipe_probe: Callable[[], bool] = lambda: False  # True while a recipe run is open on this console
        self.memory_latch: str | None = None  # set only when the durable latch could not be written
        self.group_latch: Callable[[str], str | None] | None = None  # the derived group latch of this console (L2); bound by the dispatcher
        self._catch_probe: Callable[[], bool] = lambda: False  # True while a catch session is live (R1.5)
        self._job_probe: Callable[[], str | None] = lambda: None  # the id of the running background job, or None
        self.view_probe: Callable[[], bool] = lambda: False  # True while this server's own stream runs
        self._token: anyio.lowlevel.EventLoopToken | None = None  # the event loop, for a job thread that must latch
        self.group_mirror: Callable[[str, str], None] | None = None  # L2: a latch here is mirrored into the open group's other members
        self.release: Any = None  # L5 (``releaserecord.ReleaseWatch``): a console away on a release; None: none is looked for
        self.power: Any = None  # ``poweroff.PowerWatch``: a console switched off on purpose; None: none is looked for
        self.radio: Any = None  # the "off until" record's reader (``radiorecord.RadioGate``); None: no record is looked for
        self.arm_link: ArmService | None = None  # set by the wiring where the link route has ARM (M5-1); None: ARM never sent from here
        self.switches: SwitchBoard | None = None  # the unattended policy's switches, set by the wiring; None refuses every listed tool
        self.oneway: OneWay | None = None  # the look before a press under a keeper, set by the wiring; None refuses like ``switches``
        self.disarm: Callable[[float], str | None] | None = None  # ``let_go``'s DISARM of what the link armed (blocking); None: none wired
        self.renew: Callable[[], None] | None = None  # drop what was kept of the console after the lock was away, set by the wiring
        self.in_flight = 0  # CONSOLE calls between entering the gate and their transcript line (W2: PASS waits for 0)
        self._current_token: StepToken | None = None  # the token of the CONSOLE call that holds the mutex now (run_step)
        self._observers: list[Observer] = []
        self._latch_listeners: list[Callable[[str], None]] = []  # told of every latch (``add_latch_listener``)
        self.observer_faults = 0  # observers that raised; a taint source for the runner (fail closed)
        self._validate: Callable[[ToolSpec, Mapping[str, Any]], dict[str, Any]] | None = None
        self._health_picture: ToolSpec | None = None
        self.owed_arm_bits: dict[str, int] = {}  # console id -> link-armed bits a killed server left owing a DISARM (R1.13; LaunchArming loads them)
        self.recovered_catches: list[str] = []  # the latch texts written at start from stale catch records (for the status line)
        self.recover_catch_records()
        self.ftp_left: list[str] = []  # uploads an earlier server left half sent (for the status)
        self.recover_ftp_records()
        self.recover_install_record()
        self.add_latch_listener(self._drop_put_record)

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
            self._write_pending(None, text, cls=CATCH_STOPPED)  # both reasons: the file cannot know that the app ran (``LOST_CATCH``)
            self._note_run_latch(text)
            self.recovered_catches.append(text)
            if record.armed_bits:
                self.owed_arm_bits[record.console_id] = self.owed_arm_bits.get(record.console_id, 0) | record.armed_bits
            catchrecord.remove(record.console_id, self.directory)

    def recover_ftp_records(self) -> None:
        """Before any tool is served (FULL-FTP-PLAN 4.3): an FTP step an ended server left open. A rename (or a record nobody can
        read) latches ``ftp_unsettled`` with the names to look at, and its record goes once the latch is on disk. A ``STOR``
        touched no real name: it is a note in the status, and its record stays until the next put settles."""
        from threeds_mcp.files import ftprecord  # noqa: PLC0415 - deferred: the files package imports this module
        from threeds_mcp.files.ftpjob import TITLE_ID  # noqa: PLC0415
        from threeds_mcp.files.paths import strip_unprintable  # noqa: PLC0415

        holder = None if self._lock.unheld() else self._lock.holder()
        for step in ftprecord.stale_at_start(self.directory, holder.pid if holder is not None else None):
            path, temp = (TITLE_ID.sub("<id>", strip_unprintable(name)) for name in (step.path, step.temp))
            if step.op == "stor":
                self.ftp_left.append(f"an upload over FTP was cut while its bytes were sent: {temp} may be left on the card beside "
                                     f"{path}, which was not touched")
                continue
            what = f"the server ended during a change over FTP of {path}" if path else "the record of a change over FTP cannot be read"
            if temp:
                what += f" (the new bytes may be at {temp}, the old file at {path}.mcp-ftp-old)"
            reason = Reason.FTP_UNSETTLED
            text = f"{reason.value}: {what}; look at the card. {with_fix_line(reason, '', ResultClass.UNKNOWN)}"
            self._invalidate_context()
            self._write_pending(None, text)
            self._note_run_latch(text)
            if self.memory_latch is None:  # a latch that lives only in memory: the record must latch the next start too
                ftprecord.clear_open(self.directory, step.console_id)

    def recover_install_record(self) -> None:
        """At the start and each time the lock is taken (SPEED S5): an install job an ended server left open latches, and its
        record goes only once the latch is on disk. A server can die while this one already runs."""
        from threeds_mcp.install import job as installjob  # noqa: PLC0415 - deferred: the install package imports this module

        if self.memory_latch is not None or not (self.directory / installjob.RECORD).exists():
            return  # a latch in memory already stands for it; the record stays for the next start
        holder = None if self._lock.unheld() else self._lock.holder()
        if not installjob.stale_record(self.directory, holder.pid if holder is not None else None):
            return
        reason = Reason.LINK_UNSETTLED
        what = "the server ended while a title install was being sent; look at the console's titles"
        text = f"{reason.value}: {what}. {with_fix_line(reason, '', ResultClass.UNKNOWN)}"
        self._invalidate_context()
        self._write_pending(None, text, cls="install")
        self._note_run_latch(text)
        if self.memory_latch is None:  # a latch that lives only in memory: the record must latch the next start too
            try:
                installjob.clear_record(self.directory)
            except OSError as exc:  # it latches again at the next look: the safe side
                LOG.error("the open-install record could not be removed: %s", type(exc).__name__)

    def _drop_put_record(self, reason: str) -> None:
        """A small put that ends UNKNOWN keeps its open record until the latch is written: then it goes, or a cleared latch
        would come back at the next start. No folder copy runs beside an ``n3ds_put`` (the gate refuses it)."""
        if reason.startswith("n3ds_put:") and self.memory_latch is None:
            from threeds_mcp.files.ftprecord import clear_open  # noqa: PLC0415

            clear_open(self.directory, self._console_id)

    @property
    def console_id(self) -> str:
        """The id of the console this gate serves (``n1`` for the one-console server; a slot's id under the dispatcher)."""
        return self._console_id

    @property
    def lock(self) -> MachineLock:
        """The machine-wide lock."""
        return self._lock

    @property
    def busy(self) -> bool:
        """True while a console tool holds the mutex or a background job (a folder copy) runs or a catch session is live: the machine lock is never
        released under one (the idle release, ``n3ds_release``)."""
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

    def add_latch_listener(self, listener: Callable[[str], None]) -> None:
        """Call ``listener(reason)`` after every latch this gate sets. It is called on the event loop or on a worker thread, so it
        must not block, take the run lock or the mutex, or latch by ``latch_from_thread``. What it raises is logged only."""
        self._latch_listeners.append(listener)

    def latch_reason(self) -> str | None:
        """The reason of any latch (the in-memory one, then the two on-disk records of this console, then the group's derived
        latch), or None. No network; any thread."""
        return self.own_latch_reason() or self.group_latch_reason()

    def own_latch_reason(self) -> str | None:
        """This console's own latch (memory, then the on-disk records), without the group's derived one. The group book reads the OTHER
        members through this, so two members never ask each other in a circle."""
        return self.memory_latch or self.peek_latch()

    def group_latch_reason(self) -> str | None:
        """The derived latch of an open group this console is in (L2): another member latched or away past due. None outside a group
        or with no group source bound (one console)."""
        source = self.group_latch
        return None if source is None else source(self._console_id)

    def status_latch(self, status: GuardStatus) -> str | None:
        """What the guard's status says about THIS console's latch (R2-S1): a protocol-3 guard lists one per id (``latches``); a
        protocol-2 guard has one latch, which is ``n1``'s. Another console's latch is never read as this one's."""
        if status.latches is not None:
            return status.latches.get(self._console_id)
        return status.latch if self._console_id == ONE_CONSOLE_ID else None

    def latch_from_thread(self, reason: str, *, cls: str = OTHER_CLASS) -> bool:
        """Latch for a background job's UNKNOWN, from the job's thread: what ``_ensure_latched`` does for a foreground UNKNOWN
        (the guard's durable latch with a short timeout, else the pending record, then the run's note and the context). It runs
        on the server's event loop; with no loop to reach it writes the pending record and the run's note directly.
        False: neither write worked and the latch lives in memory only, so the caller's own record must stay."""
        token = self._token
        if token is not None:
            try:
                anyio.from_thread.run(functools.partial(self._latch_for_job, reason, cls=cls), token=token)
                return self.memory_latch is None
            except Exception as exc:  # noqa: BLE001 - a stopped loop, a cancelled task, a guard error: the latch must still land
                LOG.error("job latch could not go through the event loop: %r", exc)
        self._invalidate_context()
        self._write_pending(None, reason, cls=cls)
        self._note_run_latch(reason)
        return self.memory_latch is None

    def peek_latch(self) -> str | None:
        """The on-disk latch reason (no network), an open module update included; used to name the latch on early refusals."""
        return read_latch(self.directory) or module_update_latch(self.directory)

    def latch_how(self, unattended: bool) -> str:
        """The words of a ``latch_set`` refusal: what a person does about it. A latch that missed the disk needs a restart too."""
        if self.memory_latch is not None:
            after = "a person clears the latch" if unattended else "a person unlocks in the guard"
            return f"the durable latch could not be written; restart the server after {after}"
        return "look at the console, then unlock in the guard app, or open 3ds-mcp guard and press c" if unattended else words.UNLOCK

    def _keeper(self) -> bool:
        """True when the guard's last mode is ``unattended``: nobody is at the window. It asks nothing."""
        return getattr(self.console.guard, "last_mode", None) == "unattended"

    def _standing_latch(self) -> bool:
        """True while this console's own latch stands. An open module update is not a latch (so not ``peek_latch``)."""
        return self.memory_latch is not None or read_latch(self.directory) is not None

    def _free_if_latched(self) -> None:
        """Under a keeper a latched console's lock goes to whoever checks it, also when the console is pinned. It never takes the
        lock from a call, a folder copy or a live catch, and it sends nothing: what stands on the console is evidence. It has no
        ``await``, so nothing slips in between the look and the release."""
        if not self._keeper() or not self._standing_latch() or self.in_flight or self.busy or not self._lock.held:
            return
        try:
            self._lock.release()
        except OSError as exc:  # the descriptor is closed either way; the call's own result must not be lost to it
            LOG.error("console %s: the lock of the latched console was not unlocked cleanly: %r", self.console_id, exc)
        LOG.warning("console %s: latched, the machine lock is free for its check", self.console_id)

    # ---- the entry points ---------------------------------------------------------------
    async def fence_check(self, spec: ToolSpec, tool_use_id: str | None) -> FenceToken | ToolResult:
        """Gate step 2 on its own: consume this call's hook record. Returns the one-call ``FenceToken`` when it allows, else the
        REFUSED result. The dispatcher calls it once per call (MULTI-CONSOLE 2.2) and hands the token to every slot gate it runs."""
        try:
            verdict = await self.console.fence.consume(spec.name, tool_use_id)
        except Exception as exc:  # noqa: BLE001 - fail closed: a broken fence is a refusal, not a pass
            LOG.exception("fence raised")
            return self._finish(refused(Reason.FENCE_UNAVAILABLE, type(exc).__name__))
        if not verdict.allowed:
            return self._finish(refused(Reason.FENCE_NO_RECORD, verdict.reason))
        return FenceToken(spec.name, tool_use_id)

    @asynccontextmanager
    async def hold(self, token: FenceToken, tool: str, tool_use_id: str | None, try_s: float = HOLD_TRY_S) -> AsyncIterator[None]:
        """Take this console's mutex for a whole group action (MULTI-CONSOLE 3.1, MC-3). The dispatcher's one ``token`` must be for ``tool``
        and ``tool_use_id`` (else ``PermissionError``; the caller refuses ``FENCE_NO_RECORD``). The mutex is tried for ``try_s`` only: taken,
        ``GateBusy``. Inside the ``with``, calls of this task through ``run`` skip the mutex they already hold."""
        if not token.take(tool, tool_use_id):
            raise PermissionError("the dispatcher's fence token does not match this call")
        with anyio.move_on_after(try_s) as scope:
            await self._mutex.acquire()
        if scope.cancelled_caught:
            raise GateBusy
        mark = _HELD.set(_HELD.get() | {id(self)})
        try:
            yield
        finally:
            _HELD.reset(mark)
            self._mutex.release()
            self._free_if_latched()

    async def run(
        self, spec: ToolSpec, args: Mapping[str, Any], body: Body, tool_use_id: str | None = None,
        fence_token: FenceToken | None = None,
    ) -> ToolResult:
        """Run a CONSOLE or SAFETY tool through the gate and return its (recorded) result. ``fence_token`` is the dispatcher's
        proof that this call's record was consumed; the gate then does not consume it again."""
        if spec.kind is Kind.LOCAL:
            raise TypeError(f"{spec.name} is a local tool; it does not pass the gate")
        call = CallInfo.new(self.console, tool_use_id)
        counted = spec.kind is Kind.CONSOLE
        if counted:
            self.in_flight += 1
        try:
            try:
                result = await self._run(spec, args, body, tool_use_id, call, fence_token)
            except anyio.get_cancelled_exc_class():
                if call.fenced:  # SR-1: a call that passed the fence leaves one line, whatever its end
                    await self._record_cancelled(spec, args, call)
                raise
            if result.cls is ResultClass.OK:
                self.link.healthy(spec.name)
            result = await self._record(spec, args, result, call)
            self._give_back(call.session, result)
        finally:
            if counted:
                self.in_flight -= 1
            self._free_if_latched()
        await self._after_call(result)
        return result

    # ---- observers and the step entry (Phase 4, lane K7-2a) --------------------------------
    def add_observer(self, fn: Observer) -> Callable[[], None]:
        """Register ``fn(tool name, kind, call_id)``: ``Gate.run`` calls it right after ``call.fenced = True``, at entry,
        before the lock and the mutex, for every CONSOLE and SAFETY call (also one refused later at the lock or ``BUSY``).
        A step of ``run_step`` is not an agent call and is never announced. Returns the remover (idempotent).

        An observer must not raise; one that does is logged, counted in ``observer_faults`` (the runner reads that count as a
        taint: fail closed) and never turns the call into a crash. The remaining observers still run."""
        self._observers.append(fn)

        def remove() -> None:
            try:
                self._observers.remove(fn)
            except ValueError:
                pass

        return remove

    def _notify_observers(self, spec: ToolSpec, call: CallInfo) -> None:
        for fn in tuple(self._observers):
            try:
                fn(spec.name, spec.kind, call.call_id)
            except Exception:  # noqa: BLE001 - an observer must never break a call; the fault is counted for the runner
                self.observer_faults += 1
                LOG.exception("gate observer raised")

    def bind_validator(self, fn: Callable[[ToolSpec, Mapping[str, Any]], dict[str, Any]]) -> None:
        """Bind the SDK argument check (``Registry.validate_args``) ``run_step`` uses. Wiring calls it once."""
        self._validate = fn

    async def run_step(self, parent: GateSession, spec: ToolSpec, args: Mapping[str, Any], *, tag: StepTag) -> StepOutcome:
        """Run one tool call of a recipe step inside the parent's call (PLAN 4 section 5.2).

        The parent must hold the mutex now (``parent.step_token is`` the gate's current token), else ``RuntimeError`` (a
        programming error: the runner's own call ends FAILED ``INTERNAL`` or worse). The step passes registration (step 1),
        the SDK's argument check (``bind_validator``) and then the same ``_guarded`` -> ``_classified`` path as a top-level
        call: checks 5 and 6 for this step's budget, ``precheck``, ``check_gdb`` when ``needs_gdb``, the body under its own
        deadline, every exit classified as today, the unconfirmed-halt rule. The fence (step 2) is not consumed again and the
        machine lock and mutex are the parent's. A SAFETY or LOCAL step takes ``checks=False`` (a LOCAL body is ``spec.fn(**args)``, PLAN 5.2.1 v4). Nothing is retried or re-routed.

        One transcript line per call (``parent_call`` and ``step`` added). A cancel is caught as ``Gate.run`` catches it
        (``_record_cancelled``, shielded and bounded) and re-raised. In every case the parent absorbs the step last, in a
        ``finally`` (``absorb`` has no ``await``, so a pending cancel cannot cut it off); a ``tag.retry`` step goes through
        ``absorb_try`` instead (PLAN 5.2.2)."""
        if parent.step_token is None or parent.step_token is not self._current_token or not self._mutex.locked():
            raise RuntimeError("run_step: the parent call does not hold the console mutex now")
        self._lock.touch()
        call = CallInfo.new(self.console)
        call.parent_call_id = parent.call.call_id
        call.tag = tag
        child = GateSession(self, spec, ToolBudget(0.0, 0.0), call)
        child.parent_switches = parent.call_switches or parent.parent_switches
        validated: dict[str, Any] = dict(args)
        result: ToolResult | None = None
        try:
            try:
                early, validated = self._admit_step(spec, args, child)
                result = early if early is not None else await self._run_child(child, spec, validated)
            except anyio.get_cancelled_exc_class():
                if call.fenced:  # SR-1: a step that was admitted leaves one line, whatever its end
                    result = await self._record_cancelled(spec, validated, call)
                raise
            if result.cls is ResultClass.OK:
                self.link.healthy(spec.name)
            result = await self._record(spec, validated, result, call)
            self._give_back(child, result)
        finally:
            self._lock.touch()
            self._absorb_step(parent, child, result, call, tag)
        return StepOutcome(result, call.call_id, call.record_failed, result.reason is Reason.CANCELLED)

    def bind_health_picture(self, spec: ToolSpec | None) -> None:
        """The ``n3ds_screenshot`` spec of this console: what a press refused "health due" takes with its refusal."""
        self._health_picture = spec

    async def _with_health_picture(self, session: GateSession, refusal: ToolResult) -> ToolResult:
        """An input call refused "health due" takes the health picture itself (SPEED-PLAN S4 point 3): the input is still not
        sent, and the reply carries the picture, so the next call may act. Only the link route is asked, which sends no
        input. A recipe step is left alone (its run has its own steps), and so is every case with no full picture at the end:
        the debt then stays and ``refusal`` is the reply."""
        spec = self._health_picture
        if spec is None or session.spec.name not in INPUT_TOOLS or session.call.tag is not None:
            return refusal
        why = self.link.due
        await self._take_view()  # an input call leaves the live view running; the picture needs the link
        call = CallInfo.new(self.console)
        call.parent_call_id, call.joint = session.call.call_id, session.call.joint
        child = GateSession(self, spec, ToolBudget(0.0, 0.0), call)
        child.parent_switches = session.call_switches or session.parent_switches
        args: dict[str, Any] = {"route": "link"}
        validated = args
        try:
            early, validated = self._admit_step(spec, args, child)
            result = early if early is not None else await self._run_child(child, spec, validated)
        except anyio.get_cancelled_exc_class():
            if call.fenced:  # SR-1: an admitted call leaves one line, whatever its end
                await self._record_cancelled(spec, validated, call)
            raise
        pictures = getattr(result, "images", ())
        full = result.cls is ResultClass.OK and bool(pictures) and result.data.get("inline_scale") == 1
        if full:
            self.link.healthy(spec.name)
        result = await self._record(spec, validated, result, call)
        self._give_back(child, result)
        from threeds_mcp.screens.tools import ImageResult  # noqa: PLC0415 - deferred: the screens import the gate

        if call.record_failed or result.cls is ResultClass.UNKNOWN:  # it latched: the reply is UNKNOWN, not the refusal
            child.latched = child.latched or call.record_failed  # ``_record`` latched outside the session
            said = "its transcript line could not be written" if call.record_failed else result.text
            unknown = ToolResult(ResultClass.UNKNOWN, result.reason or Reason.INTERNAL,
                                 f"{why}; no input was sent. The health picture this call took latched: {said}", {}, result.latch)  # fmt: skip
            session.absorb(child, unknown, acts=False)
            return self._finish(unknown, session)
        if not full:
            return refusal
        text = (f"{why}; no input was sent. This reply carries the picture a health check takes ({result.text}); "
                "look at it, then ask again if the input is still right")  # fmt: skip
        return ImageResult(refusal.cls, refusal.reason, text, refusal.data, refusal.latch or result.latch, images=pictures)

    def _admit_step(
        self, spec: ToolSpec, args: Mapping[str, Any], child: GateSession
    ) -> tuple[ToolResult | None, dict[str, Any]]:
        """Step 1 and the SDK's argument check for a step. ``(REFUSED, args)``: nothing was sent. ``(None, validated)``: the
        step is admitted (its budget is on ``child``) and from here owes the transcript one line."""
        plain = dict(args)
        if spec.name not in self._registered():
            return self._finish(refused(Reason.NOT_REGISTERED, self._not_registered_text(spec.name))), plain
        validate = self._validate
        if validate is None:
            return self._finish(refused(Reason.INTERNAL, "no argument validator is bound (fail closed)")), plain
        try:
            validated = validate(spec, args)
            budget = spec.budget_for(validated)
        except ValueError as exc:
            return self._finish(refused(Reason.BAD_ARGUMENT, str(exc))), plain
        except Exception as exc:  # noqa: BLE001 - a validator that crashes refuses, it never lets the step through
            LOG.exception("step argument check raised")
            return self._finish(refused(Reason.INTERNAL, f"argument check raised {type(exc).__name__}")), plain
        child.budget = budget
        child.call.session = child
        child.call.fenced = True  # the fence was the parent's; from here the step owes the transcript one line
        return None, validated

    async def _run_child(self, child: GateSession, spec: ToolSpec, validated: dict[str, Any]) -> ToolResult:
        async def body(session: GateSession) -> ToolResult:
            if spec.kind is Kind.LOCAL:  # PLAN 5.2.1 (v4): a LOCAL tool takes no session; checks 5-7 are skipped (below)
                return await spec.fn(**validated)
            return await spec.fn(session, **validated)

        if spec.kind is not Kind.CONSOLE and (turned_away := await self._check_other(child, spec, validated)) is not None:
            return turned_away
        return await self._guarded(child, body, validated, checks=spec.kind is Kind.CONSOLE)

    def _absorb_step(
        self, parent: GateSession, child: GateSession, result: ToolResult | None, call: CallInfo, tag: StepTag
    ) -> None:
        """Point 9: take the step into the parent, whatever its end. A step whose line could not be written, or that ended
        with no result at all (an unexpected failure of this code), is absorbed as UNKNOWN (fail closed, m20)."""
        if result is None or call.record_failed:
            reason = (result.reason if result is not None else None) or Reason.INTERNAL
            text = "the step's transcript line could not be written" if call.record_failed else "the step ended without a result"
            if not child.latched:
                child.latched = call.record_failed  # ``_record`` latched outside the session
            effective = ToolResult(ResultClass.UNKNOWN, reason, text, {}, result.latch if result is not None else None)
        else:
            effective = result
        if tag.retry:
            parent.absorb_try(child, effective)
        else:
            parent.absorb(child, effective, acts=tag.acts)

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
        self, spec: ToolSpec, args: Mapping[str, Any], body: Body, tool_use_id: str | None, call: CallInfo,
        fence_token: FenceToken | None = None,
    ) -> ToolResult:
        if spec.name not in self._registered():
            return self._finish(refused(Reason.NOT_REGISTERED, self._not_registered_text(spec.name)))
        try:
            budget = spec.budget_for(args)  # argument validation; a CONSOLE tool's budget is taken again below
        except ValueError as exc:
            return self._finish(refused(Reason.BAD_ARGUMENT, str(exc)))
        if fence_token is not None:
            if not fence_token.take(spec.name, tool_use_id):  # one call, one fan-out; a token for another call or a used-up one is nothing
                return self._finish(refused(Reason.FENCE_NO_RECORD, "the dispatcher's fence token does not match this call"))
            call.by_client = fence_token.by_client
            call.joint = fence_token.joint
        elif self.token_only:  # R2-N2: under a dispatcher a SAFETY or CONSOLE call without its token never reaches the fence
            return self._finish(refused(Reason.FENCE_NO_RECORD, "no fence token from the dispatcher"))
        else:
            checked = await self.fence_check(spec, tool_use_id)
            if isinstance(checked, ToolResult):
                return checked
        call.fenced = True
        self._notify_observers(spec, call)
        if spec.kind is Kind.SAFETY:
            call.session = GateSession(self, spec, budget, call)
            if (turned_away := await self._check_other(call.session, spec, args)) is not None:
                return turned_away
            return await self._guarded(call.session, body, args, checks=False)
        had_it = self._lock.held
        if (turned_away := self._take_lock()) is not None:
            return await self._queue(spec, turned_away)
        async with (contextlib.nullcontext() if id(self) in _HELD.get() else self._mutex):  # MC-3: a group action holds it already
            if (turned_away := self._take_lock()) is not None:  # a ``let_go`` ahead of this call in the queue has freed it
                return await self._queue(spec, turned_away)
            if (turned_away := await self._give_turn(spec, had_it)) is not None:
                return turned_away
            if (turned_away := self._after_new_lock()) is not None:
                return turned_away
            self._token = anyio.lowlevel.current_token()
            if fence_token is not None:
                fence_token.entered = time.monotonic()
            if (job := self._job_probe()) is not None and spec.name not in JOB_PASSES:
                return self._finish(refused(Reason.BUSY, f"{_job_words(job)} is running; n3ds_job_cancel or wait"))
            try:
                if spec.name not in VIEW_STAYS:
                    await self._take_view()
                try:
                    budget = spec.budget_for(args)  # SR-3: the budget of the console as it is NOW, not as it was queued
                except ValueError as exc:
                    return self._finish(refused(Reason.BAD_ARGUMENT, str(exc)))
                call.session = GateSession(self, spec, budget, call)
                token = call.session.step_token = self._current_token = StepToken()  # PLAN 4 5.2 point 1 (review m21)
                try:
                    return await self._guarded(call.session, body, args, checks=True)
                finally:
                    if self._current_token is token:
                        self._current_token = None  # cleared before the mutex is released
            finally:
                self._lock.mark(self._view_held())
                self._lock.touch()

    # ---- the screens window's live view ----------------------------------------------------
    async def _take_view(self) -> None:
        """Ask the live view to step aside (the lock file's ``in_use``) and wait, briefly, until its pictures are gone."""
        self._lock.mark(True)
        if self.view_probe():
            return  # the pictures are of this server's own stream
        folder = self.directory / FOLDER_NAME
        with anyio.move_on_after(VIEW_WAIT_S):
            while showing(folder):
                await anyio.sleep(VIEW_POLL_S)

    def _view_held(self) -> bool:
        """True while the link stays taken between calls: a background job or this server's own stream."""
        return self._job_probe() is not None or self.view_probe()

    def refresh_view(self) -> None:
        """Bring ``in_use`` up to date after a job or a stream ended by itself; a running tool says so itself."""
        if not self._mutex.locked():
            self._lock.mark(self._view_held())

    def _take_lock(self) -> ToolResult | None:
        """Take the machine lock, or refresh it when it is held. None on success, else the refusal. Under a keeper a latched
        console's lock is not taken again: it stays free for the check."""
        if not self._lock.held and self._keeper() and self._standing_latch():
            return self._finish(refused(Reason.LATCH_SET, self.latch_how(True)))
        try:
            holder = self._lock.acquire()
        except OSError as exc:
            return self._finish(refused(Reason.STATE_DIR_UNUSABLE, f"{type(exc).__name__}: {exc}"))
        if holder is not None:
            return self._finish(refused(Reason.LOCK_HELD, _lock_held_text(holder)))
        self.recover_install_record()  # one stat when there is no record
        return None

    def _after_new_lock(self) -> ToolResult | None:
        """Run with the lock and the mutex held, before anything else. A release since the last call means another session may
        have held the console in between (it may have pressed HOME, or restarted it): what this server saw on it no longer
        counts and its kept logins are dropped. The plan says "pings its open logins"; there is one kept login (the probe's),
        and closing it gives the same, as the next use connects and logs in again: no ping is sent. None on success, else the
        refusal: a half renewal must not press, so it is tried again at the next call."""
        generation = self._lock.generation
        if generation == self._lock_generation:
            return None
        if self.oneway is not None:
            self.oneway.forget()
        if self._keeper():  # with a person's window open nothing changes: it is what the person sees
            self._invalidate_context()
        if self.renew is not None:
            try:
                self.renew()
            except Exception as exc:  # noqa: BLE001 - whatever it raised, nothing may go out on a connection of before
                LOG.exception("console %s: the kept connections could not be renewed", self.console_id)
                text = f"the kept connections could not be renewed after the lock was away ({type(exc).__name__}); nothing was sent"
                return self._finish(refused(Reason.INTERNAL, text))
        self._lock_generation = generation
        return None

    def _after_new_hello(self, unattended: bool) -> None:
        """Run with the status bound, before the call's one-way check. A hello since this gate last looked means the guard took
        this server anew: a keeper came back, so a person may have been at the window (and pressed HOME): what this server saw
        on the console no longer counts. Under a keeper that came back the screen context goes too (``last_mode``, which
        ``_after_new_lock`` trusts, may still have been that of the person's window there; here it is fresh); the first hello
        drops no context. Under any keeper a menu settled as closed while a person watched goes as well: the next press asks the
        console (``_prove_menu``). A guard without a count (a stand-in) counts as 0."""
        count = getattr(self.console.guard, "hello_count", 0)
        if count == self._hello_count:
            return
        came_back = self._hello_count != 0
        self._hello_count = count
        if self.oneway is not None:
            self.oneway.forget()
        if not unattended:
            return
        if came_back:
            self.console.context.invalidate()
        if self.console.context.menu().state == "closed":
            self.console.context.defer("a keeper took this server anew: what a person saw of the menu no longer counts")

    async def _guarded(self, session: GateSession, body: Body, args: Mapping[str, Any], *, checks: bool) -> ToolResult:
        """Run the body with checks 5-7 and classify every exit; then the unconfirmed-halt rule.

        A cancel inside a GDB halt cannot raise ``Unknown`` (lane G): the client counts it in
        ``unconfirmed_halts`` instead. When the count grew during this call the gate latches, whatever the
        body returned or however it ended (a cancel included), and a non-UNKNOWN result becomes UNKNOWN."""
        halts_before = session.halts_before = self.console.gdb.unconfirmed_halts
        try:
            result = await self._classified(session, body, args, checks=checks)
        except anyio.get_cancelled_exc_class():
            if self.console.gdb.unconfirmed_halts != halts_before:
                await self._ensure_latched(session, self._halt_note(session))
            raise
        if self.console.gdb.unconfirmed_halts == halts_before:
            self._note_look(session, result)
            return result
        note = self._halt_note(session)
        await self._ensure_latched(session, note)
        if result.cls is ResultClass.UNKNOWN:
            return result
        reason = result.reason or Reason.INTERNAL
        text = f"{result.text}; {note}" if result.text else note
        return self._finish(self._unknown(session, reason, text), session)

    def _note_look(self, session: GateSession, result: ToolResult) -> None:
        """Tell ``oneway`` what this call did: an app it opened (also from a step) and, for a call of the agent's own, the lower
        screen it was handed. It never raises: the call's result stands."""
        oneway = self.oneway
        if oneway is None:
            return
        name = session.spec.name
        try:
            if result.cls is ResultClass.OK and name in LAUNCH_TOOLS:
                oneway.note_launch()
            shown = (result.cls is ResultClass.OK and name in LOOK_TOOLS) or result.reason is Reason.LOOK_FIRST
            png = dict(getattr(result, "images", ())).get("bottom")
            # a joint call's picture reaches the agent only with the reply, after its later steps: never a look
            if session.call.tag is None and session.call.joint is None and shown and png is not None:
                from threeds_mcp.screens.image import decode_png  # noqa: PLC0415 - deferred: the screens import the gate

                oneway.note_shown(decode_png(png))
        except Exception:  # noqa: BLE001 - a note that fails only means the next press is asked to look again
            LOG.exception("the one-way note failed")

    def _halt_note(self, session: GateSession) -> str:
        detail = self.console.gdb.unconfirmed_halt or "a halt was not confirmed as resumed"
        return f"{session.spec.name}: {detail}"

    async def _classified(self, session: GateSession, body: Body, args: Mapping[str, Any], *, checks: bool) -> ToolResult:
        """``_classify`` plus PLAN 4 5.3 rule 3, for every exit: a call is never better than its worst step. For a session
        with no children (every call but a recipe parent's) it is a no-op."""
        result = await self._classify(session, body, args, checks=checks)
        if session.worst_child is None:
            return result
        raised = self._raise_to_worst(session, result)
        if raised.cls is ResultClass.UNKNOWN and not session.latched and session.spec.kind is Kind.CONSOLE:
            await self._ensure_latched(session, f"{session.spec.name}: {raised.reason.value if raised.reason else 'UNKNOWN'} (a step ended UNKNOWN)",
                                       cls=NET_FIX_CLASS if raised.reason in NET_FIX_LATCH else OTHER_CLASS)
            raised = self._finish(self._unknown(session, raised.reason or Reason.INTERNAL, raised.text), session)
        return raised

    def _raise_to_worst(self, session: GateSession, result: ToolResult) -> ToolResult:
        """An UNKNOWN child makes any exit UNKNOWN with that child's reason; a FAILED child makes an OK or REFUSED exit FAILED
        (a REFUSED keeps its own reason, an OK takes the child's). A pure function of the two classes: it latches nothing, the
        caller does (``_classify`` before its returned-UNKNOWN latch check; ``_classified`` for the other exits)."""
        worst, reason = session.worst_child, session.worst_reason
        if worst is ResultClass.UNKNOWN and result.cls is not ResultClass.UNKNOWN:
            text = f"a step of this call ended UNKNOWN; this call's own end was {result.cls.value}"
            return self._finish(self._unknown(session, reason or result.reason or Reason.INTERNAL, text), session)
        if worst is ResultClass.FAILED and result.cls in (ResultClass.OK, ResultClass.REFUSED):
            text = "a step of this call ended FAILED"
            if result.text:
                text = f"{result.text}; {text}"
            return self._finish(ToolResult(ResultClass.FAILED, result.reason or reason, text, result.data, result.latch), session)
        return result

    async def _classify(self, session: GateSession, body: Body, args: Mapping[str, Any], *, checks: bool) -> ToolResult:
        spec = session.spec
        try:
            with anyio.fail_after(session.budget.deadline_s) as scope:
                session._scope = scope
                if checks:
                    session.guard_free = spec.guard_free is not None and spec.guard_free(args)
                    await session.recheck()
                    await self._check_positions(session, args)  # End, the chat limit, the time, Off: zero packets
                    if session.unattended:
                        self._check_tool(session, args)  # zero packets; recipe steps and group members come through here too
                    if spec.precheck is not None:
                        spec.precheck(args)  # everything decidable without the console: Refused, zero packets (PLAN 5)
                    if self.radio is not None:  # WIRELESS-OFF.md 26.4, after checks 5 and 6 and before any packet (recheck N S-A)
                        gone = await self.radio.check(session.time_left_s())
                        if self.radio.settled is not None:  # the settle sent frames to the console: they get their own transcript line (B1)
                            await self._record_radio_settle(session.call, self.radio.settled)
                        if gone is not None:
                            if self.radio.latch_text:  # an UNKNOWN settle latches like an UNKNOWN console tool (every UNKNOWN latches)
                                await self._ensure_latched(session, self.radio.latch_text, cls="wireless")
                                self.radio.end_record()  # the record ends only after the latch is down (N-2)
                            return self._finish(gone, session)
                    if self.release is not None:  # L5: before any packet, a console on a release is REFUSED released (or UNKNOWN, latched)
                        gone = await self.release.gate_check()
                        if gone is not None:
                            if gone.cls is ResultClass.UNKNOWN:
                                await self._ensure_latched(session, gone.latch or gone.text)
                                self.release.end_record()  # the record ends only after the latch is down
                            return self._finish(gone, session)
                    if self.power is not None:  # POWER-OFF-PLAN 6: a console switched off on purpose is REFUSED powered_off (or UNKNOWN, latched)
                        gone = await self.power.gate_check()
                        if gone is not None:
                            if gone.cls is ResultClass.UNKNOWN:
                                await self._ensure_latched(session, gone.latch or gone.text, cls=POWER_CLASS)
                                self.power.latched()  # the record says ``sent`` only once the latch is down
                            return self._finish(gone, session)
                    if spec.before_ask is not None:  # everything that can refuse, before a person is asked
                        gone = await spec.before_ask(session)
                        if gone is not None:
                            return self._finish(gone, session)
                    await self._ask_switches(session.call_switches)
                    if session.unattended:
                        await self._check_first_setup(session)
                    if spec.needs_gdb:
                        if spec.gdb_skip is not None and spec.gdb_skip(session, args):
                            session.gdb_skipped = True
                        else:
                            await self.check_gdb(session)
                session.call.body_started = True
                current = switches.CURRENT.set(session.call_switches)
                timed = CONNECT_TIMES.set(session.call.connects_ms)
                try:
                    result = await body(session)
                finally:
                    CONNECT_TIMES.reset(timed)
                    switches.CURRENT.reset(current)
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
            done = self._finish(refused(exc.reason, exc.text), session)
            if exc.reason is Reason.HEALTH_DUE:
                return await self._with_health_picture(session, done)
            if isinstance(exc, LookRefused):
                from threeds_mcp.screens.tools import ImageResult  # noqa: PLC0415 - deferred: the screens import the gate

                return ImageResult(done.cls, done.reason, done.text, done.data, done.latch, images=exc.images)
            return done
        except Unknown as exc:
            await self._ensure_latched(session, exc.text or exc.reason.value, cls=self._raised_class(session, exc.reason))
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
        result = self._raise_to_worst(session, result)  # PLAN 4 5.3 rule 3 (m3): BEFORE the latch check below, so a raised UNKNOWN latches
        if result.cls is ResultClass.UNKNOWN and spec.kind is Kind.CONSOLE:
            await self._ensure_latched(session, f"{spec.name}: {result.text or 'UNKNOWN'}",  # UNKNOWN means latched
                                       cls=self._raised_class(session, result.reason))
        if result.cls is ResultClass.REFUSED and session.state_sent:  # "nothing was sent" is false: same reason, FAILED
            text = f"{result.text} (after a state change was sent)" if result.text else "after a state change was sent"
            result = ToolResult(ResultClass.FAILED, result.reason, text, result.data, result.latch)
        if session.arm_byte is not None:
            result = dataclasses.replace(result, data={**result.data, "arm_byte": session.arm_byte})
        return self._finish(result, session)

    async def _pending_unknown(self, session: GateSession, reason: Reason, text: str, *, cls: str | None = None) -> ToolResult:
        """UNKNOWN + latch for a call that ended with an effect pending. Never calls ``_stop_input`` (no input was sent)."""
        pending = session.effect_pending or "an effect may be under way"
        await self._ensure_latched(session, f"{session.spec.name}: {reason.value} with an effect pending: {pending}", cls=cls)
        detail = f"{text}; {pending}" if text else pending
        return self._finish(self._unknown(session, reason, detail), session)

    async def _gdb_failure(self, session: GateSession, exc: Any) -> ToolResult:
        """A raw ``GdbError`` keeps its reason and text. A raw ``HaltExpired`` is UNKNOWN + latch: being listed in
        ``osdata`` after the reconnect does not prove the process runs again, and only the GDB tools (which run the
        g_frame proof) may class an expiry as FAILED."""
        from threeds_mcp.gdb.client import HaltExpired  # noqa: PLC0415 - deferred: the gdb package imports this module

        name = session.spec.name
        if session.effect_pending is not None:
            stopped = CATCH_STOPPED if isinstance(exc, HaltExpired) else None
            return await self._pending_unknown(session, session.effect_reason, str(exc), cls=stopped)  # the original reason is in the text
        if isinstance(exc, HaltExpired):
            await self._ensure_latched(session, f"{name}: {exc}", cls=CATCH_STOPPED)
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
            await self._ensure_latched(session, f"{reason}; with an effect pending: {pending}", cls=OTHER_CLASS)
            return self._finish(self._unknown(session, session.effect_reason, f"{reason}; {pending}"), session)
        await self._ensure_latched(session, reason, cls=OTHER_CLASS)  # missing evidence: the strictest check, whatever the tool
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

    # ---- the unattended policy's switches --------------------------------------------------
    def _board(self, tool: str) -> SwitchBoard | None:
        """The switch board. With none, every tool of the table is refused (fail closed); a name the table does not hold is
        no tool of a real server (tests/test_unattended_switches.py) and only a test registers one."""
        if self.switches is None and tool in TOOL_SWITCH:
            raise Refused(Reason.POLICY_REFUSED, "this server holds no switch table for the policy")
        return self.switches

    @staticmethod
    def _obey(refusal: Refusal | None) -> None:
        if refusal is not None:
            raise Refused(refusal.reason, refusal.text)

    def _check_tool(self, session: GateSession, args: Mapping[str, Any]) -> None:
        board = self._board(session.spec.name)
        if board is not None:
            state = session.call_switches
            asked = state is not None and state.active and bool({"kit", "clock", "power_off"} & set(state.keys))  # that yes is the person
            self._obey(board.check(self._console_id, session.spec.name, args, **({"asked": True} if asked else {})))

    # ---- the guard app's switches (TOGGLES-PLAN 3 to 5) -------------------------------------
    def _switches_of(self, session: GateSession, args: Mapping[str, Any], unattended: bool) -> switches.CallSwitches:
        """Judge one call of a tool that is not free: the time, unless it is a step of a judged call, and Off. A window
        never has the rules loaded for this. Sets ``session.call_switches``; raises ``Refused``."""
        policy = self.rules() if unattended else None
        state = switches.begin(session.spec.name, args, self._console_id, unattended=unattended, policy=policy,
                               manifests=getattr(self.console, "manifests", None))
        if session.parent_switches is not None:
            state.covered.update(session.parent_switches.covered)  # a call's steps take its yes
        self._obey(switches.judge(state, budget_s=session.budget.deadline_s, timed=session.parent_switches is None))
        session.call_switches = state
        return state

    def rules(self) -> Policy | None:
        """The installed rules for the switches' ceiling, or None (also with a board that holds none)."""
        load = getattr(self.switches, "policy", None)
        policy = load() if load is not None else None
        return policy if isinstance(policy, Policy) else None

    async def _check_positions(self, session: GateSession, args: Mapping[str, Any]) -> None:
        if switches.is_free(session.spec.name):
            return
        self._obey(switches.refuse_ended())
        self._obey(await switches.take_place(session.unattended))
        self._switches_of(session, args, session.unattended)

    async def _ask_switches(self, state: switches.CallSwitches | None) -> None:
        if state is None or not state.active:
            return
        if switches.waits(state, state.keys):
            await anyio.to_thread.run_sync(switches.name_call, state)  # it reads a file that is sent
        self._obey(switches.require(state, state.keys))

    def check_in_call(self, session: GateSession, key: str) -> None:
        """A switch a running call comes to (a play, the debugger): End and Off act at once; Ask me asks only a call
        that got no yes. Raises ``Refused``."""
        state = session.call_switches
        if state is None or not state.active:
            return
        self._obey(switches.refuse_ended())
        self._obey(switches.require_in_call(state, key))

    async def _switches_for(self, session: GateSession, args: Mapping[str, Any]) -> None:
        """The same checks for a safety or local tool, which passes none of the console's: End, the time, Off, Ask me."""
        if switches.is_free(session.spec.name):
            return
        self._obey(switches.refuse_ended())
        state = self._switches_of(session, args, await keeper_now(self.console.guard))
        await self._ask_switches(state)

    async def _check_other(self, session: GateSession, spec: ToolSpec, args: Mapping[str, Any]) -> ToolResult | None:
        try:
            await self._switches_for(session, args)
        except Refused as exc:
            return self._finish(refused(exc.reason, exc.text), session)
        return None

    async def run_local(self, spec: ToolSpec, args: Mapping[str, Any], fn: Callable[[], Awaitable[Any]]) -> Any:
        """Run a LOCAL tool behind the switches. It takes no lock and leaves no line, as before."""
        if switches.is_free(spec.name):
            return await fn()
        try:
            budget = spec.budget_for(args)
        except ValueError as exc:
            return self._finish(refused(Reason.BAD_ARGUMENT, str(exc)))
        session = GateSession(self, spec, budget)
        if (turned_away := await self._check_other(session, spec, args)) is not None:
            return turned_away
        current = switches.CURRENT.set(session.call_switches)
        try:
            result = await fn()
        finally:
            switches.CURRENT.reset(current)
        self._give_back(session, result)
        return result

    @staticmethod
    def _give_back(session: GateSession | None, result: Any) -> None:
        """A call that ended REFUSED sent nothing: its yes is not spent."""
        if session is not None and getattr(result, "cls", None) is ResultClass.REFUSED:
            switches.give_back(session.call_switches)

    # ---- chats: their turns and their end (TOGGLES-PLAN 5) ----------------------------------
    async def _queue(self, spec: ToolSpec, turned_away: ToolResult) -> ToolResult:
        """``_take_lock`` refused. Under a keeper a chat that may have a seat waits for its turn and hears so."""
        if (turned_away.reason is not Reason.LOCK_HELD or switches.is_free(spec.name) or switches.ended()
                or not await keeper_now(self.console.guard)):
            return turned_away
        if (refusal := await switches.take_place(True)) is not None:
            return self._finish(refused(refusal.reason, refusal.text))
        return self._wait_turn()

    def _wait_turn(self) -> ToolResult:
        try:
            seats.wait_mark(self._console_id)
            first = seats.next_waiting(self._console_id)
        except OSError as exc:
            return self._finish(refused(Reason.STATE_DIR_UNUSABLE, f"{type(exc).__name__}: {exc}"))
        place = "You are next." if first is None or first["chat"] == seats.chat_id() else "Another chat waits before you."
        return self._finish(refused(Reason.LOCK_HELD,
                                    f"Another chat uses {self._console_id}. {place} Call again in 3 minutes."))

    async def _give_turn(self, spec: ToolSpec, had_it: bool) -> ToolResult | None:
        """A chat that newly took a console while an older mark of another chat stands frees it and queues behind."""
        if switches.is_free(spec.name):
            return None
        first = seats.next_waiting(self._console_id)
        if (not had_it and first is not None and first["chat"] != seats.chat_id() and not switches.ended()
                and await keeper_now(self.console.guard) and await switches.take_place(True) is None):
            if self.pin() is None:  # a console that was not held has no job or catch of ours
                self._lock.release()
                return self._wait_turn()
        seats.clear_mark(self._console_id)
        return None

    async def _after_call(self, result: ToolResult) -> None:
        """Free the console of an ended chat, and keep in the seat which consoles this chat holds."""
        try:
            if result.reason is Reason.CHAT_ENDED and self._lock.held:
                await self.let_go()
            note_seat()
            if result.reason is Reason.CHAT_ENDED and not held_consoles() and not chat_running():
                seats.leave()
        except OSError:
            LOG.warning("the chat's seat could not be updated")

    async def _check_first_setup(self, session: GateSession) -> None:
        board = self._board(session.spec.name)
        if board is None:
            return

        async def read() -> str | None:
            return None if self.arm_link is None else await self.arm_link.delete_setting(session)

        self._obey(await board.first_setup(self._console_id, session.spec.name, read, self.console.clock.mono()))

    async def check_input(self, session: GateSession) -> None:
        """Before a play in unattended mode: the ``input`` switch, then this console's own menu combo. Raises ``Refused``."""
        board = self._board(session.spec.name)
        if board is None:
            return
        self._obey(board.check_switch(self._console_id, "input"))

        async def read() -> str | None:
            return None if self.arm_link is None else await self.arm_link.menu_config(session)

        self._obey(await board.check_combo(self._console_id, read, self.console.clock.mono()))

    async def check_one_way(self, session: GateSession, steps: Sequence[Step]) -> str | None:
        """A script about to be played: under a keeper ``oneway`` judges it (``Refused`` before any input) and says where it
        starts; under a window everything known is forgotten, so nothing from then counts later, and there is no word (None)."""
        oneway = self.oneway
        if not session.unattended:
            if oneway is not None:
                oneway.forget()
            return None
        if oneway is None:  # the rule of ``_board``: only a test registers a tool the table does not hold
            if session.spec.name in TOOL_SWITCH:
                raise Refused(Reason.POLICY_REFUSED, "this server holds no record of the one-way screens")
            return None

        async def look(wants_picture: Callable[[int | None], bool]) -> Look | None:
            return None if self.arm_link is None else await self.arm_link.look(session, wants_picture)

        place = await oneway.before_play(session, steps, look)
        if session.call.joint is not None:
            session.call.joint.check(self._console_id)  # a stop may have come while the title was read
        return place

    # ---- check 7 -------------------------------------------------------------------------
    async def check_gdb(self, session: GateSession | None = None) -> None:
        if session is not None:
            self.check_in_call(session, "debugger")
        if session is not None and await session.is_unattended() and (board := self._board(session.spec.name)) is not None:
            self._obey(board.check_switch(self._console_id, "debugger_own"))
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
        if self.arm_link is None:
            if self.require_link_proof:  # R2-B1: no link route, so no proof of which console sits at this address
                raise Refused(Reason.LINK_NOT_PROVEN, f"{self.console_id}'s link is not available; nothing was sent")
            return
        if session.input_arm_checked:
            return
        session.input_arm_checked = True
        out = await (self.arm_link.arm_input(session, strict=True) if self.require_link_proof else self.arm_link.arm_input(session))
        if out.kind == "unproven":  # R2-B1: the STATUS did not come back authenticated from this slot's host
            raise Refused(Reason.LINK_NOT_PROVEN, f"{self.console_id}'s link did not answer with {self.console_id}'s key: {out.text}")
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
            self._write_pending(session, f"guard lost during {session.spec.name}: {detail}", cls=self._halted(session, self._class_for(session)))
        self._note_run_latch(f"guard lost during {session.spec.name}: {detail}")
        session.latched = True
        session.latch_seen = f"guard lost during {session.spec.name}"
        self._invalidate_context()

    async def latch_from_task(self, console_id: str, reason: Reason | str, text: str = "", *, cls: str = OTHER_CLASS) -> None:
        """Latch ``console_id`` for a loss found outside a tool call (a catch session's reader, its idle end, the shutdown,
        the start-up read; KIT-PLAN R1.14): the guard's durable latch, else the pending record, then the run's note.
        ``reason`` is the result reason (``catch_lost_stopped``), ``text`` the line a human reads in the latch, ``cls`` its class."""
        if check_console_id(console_id) != self._console_id:
            raise ValueError(f"this gate serves {self._console_id!r}, not {console_id!r}")
        name = reason.value if isinstance(reason, Reason) else reason
        if name in LOST_CATCH:  # whoever latches it, and whatever class it asked for
            cls = CATCH_STOPPED
        elif name in NET_FIX_LATCH:
            cls = NET_FIX_CLASS
        await self._latch_for_job(f"{name}: {text}" if text else name, cls=cls)

    async def _latch_for_job(self, reason: str, *, cls: str = OTHER_CLASS) -> None:
        self._invalidate_context()
        done = False
        with anyio.CancelScope(shield=True):
            try:
                with anyio.fail_after(JOB_LATCH_TIMEOUT_S):
                    done = await self.console.guard.latch(self.console_id, reason, cls=cls)
            except Exception as exc:  # noqa: BLE001 - S8: any failure of the durable write falls back to the pending record, then memory
                LOG.error("latch write failed: %r", exc)
                done = False
            if not done:
                self._write_pending(None, reason, cls=cls)
        self._note_run_latch(reason)
        self._mirror(reason)

    def _mirror(self, reason: str) -> None:
        if self.group_mirror is not None:
            try:
                self.group_mirror(self._console_id, reason)
            except Exception:  # noqa: BLE001 - a mirror is a convenience; the derived latch holds without it
                LOG.exception("group latch mirror failed")

    def still_runs(self) -> str:
        """What still runs on the console between two calls, for this chat's seat; "" for nothing."""
        if self._job_probe() is not None:
            return "a folder copy"
        if self._catch_probe():
            return "a catch"
        return "a stream" if self.view_probe() else ""

    def pin(self) -> tuple[str, str] | None:
        """Why this console's lock is pinned (an open group, a release record, a wireless-off in force), or None (S4, R2-N8)."""
        from threeds_mcp.server.groupfiles import pin_of  # noqa: PLC0415 - groupfiles imports the latch files this module also uses

        return pin_of(self._console_id, self.directory)

    def _write_pending(self, session: GateSession | None, reason: str, *, cls: str = OTHER_CLASS) -> None:
        """Write latch-pending; if that fails the gate keeps the latch in memory (until restart)."""
        try:
            self.console.guard.latch_pending(self.console_id, reason, cls=cls)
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

    @staticmethod
    def _class_for(session: GateSession) -> str:
        """The latch class of what this call did: ``input`` while input is unsettled, the tool's class (``TOOL_CLASSES``) once
        its effect mark was out, ``other`` when both or neither (two kinds of harm get the strictest check)."""
        own = TOOL_CLASSES.get(session.spec.name, OTHER_CLASS) if session.effect_seen else None
        if not session.unsettled:
            return own or OTHER_CLASS
        return "input" if own is None else stricter_class("input", own)

    def _raised_class(self, session: GateSession, reason: Reason | None) -> str:
        """The class of an UNKNOWN the tool itself raised or returned: a lost catch is a person's (``LOST_CATCH``); else the tool's
        own once its effect mark was out, else ``other``. Unsettled input does not make it ``input``."""
        if reason in LOST_CATCH:
            return CATCH_STOPPED
        if reason in NET_FIX_LATCH:
            return NET_FIX_CLASS
        if session.unsettled:
            return OTHER_CLASS
        return self._class_for(session)

    def _halted(self, session: GateSession, cls: str) -> str:
        """``catch_lost_stopped`` for a call in which a halt was not confirmed as resumed, whatever latches it: the app may
        stand still, and only a person may clear that."""
        if session.halts_before is not None and self.console.gdb.unconfirmed_halts != session.halts_before:
            return CATCH_STOPPED
        return cls

    async def _ensure_latched(self, session: GateSession, reason: str, *, cls: str | None = None) -> None:
        """Set the latch once: ask the guard; if it is gone, write the pending record. ``cls`` None: ``_class_for``."""
        self._invalidate_context()
        if session.latched:
            return
        cls = self._halted(session, self._class_for(session) if cls is None else cls)
        with anyio.CancelScope(shield=True):
            done = False
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    done = await self.console.guard.latch(self.console_id, reason, cls=cls)
            except (OSError, TimeoutError):
                done = False
            if not done:
                self._write_pending(session, reason, cls=cls)
        self._note_run_latch(reason)
        self._mirror(reason)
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
            session.abort_acked = True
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
                    named = getattr(self.console.guard, "lists_console", None) is not None  # R2-N1: this console's play only
                    return bool(await (self.console.guard.abort(console_id=self.console_id) if named else self.console.guard.abort()))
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
            return self._busy_refusal()
        return self._release_unless_pinned()

    def _busy_refusal(self) -> ToolResult:
        return self._finish(refused(Reason.BUSY, "a console tool is running"))

    def _pin_refusal(self) -> ToolResult | None:
        """The refusal of a release while the lock is pinned (it stays until the group's run_end or the console's return), or None."""
        pinned = self.pin()
        if pinned is None:
            return None
        return self._finish(refused(Reason.GROUP_OPEN if pinned[0] == "group_open" else Reason.RELEASED, pinned[1]))

    def _release_unless_pinned(self) -> ToolResult:
        """``release_lock`` without its busy check, for a caller that holds the mutex itself."""
        if (refusal := self._pin_refusal()) is not None:
            return refusal
        if not self._lock.release():
            return ok("the lock was not held")
        return ok("machine lock released")

    async def let_go(self) -> ToolResult:
        """Free the machine lock the one way: with nobody at the window (``keeper_now``: the guard is asked), first stop what
        the link armed, so a console this server leaves does not listen on. Answers as ``release_lock`` does; it is OK also when
        the DISARM failed (its text joins the answer). With a latch nothing is sent. It never waits for a tool."""
        keeper = False
        if self.disarm is not None and self._lock.held:  # asked first: nothing awaited lies between the checks below and the guard
            keeper = await keeper_now(self.console.guard)
        if self.busy or self.pin() is not None or self.disarm is None or not keeper or not self._lock.held:
            return self.release_lock()
        async with self.idle_catch_guard() as free:
            if not free:
                return self._busy_refusal()
            if self._job_probe() is not None or self._catch_probe():  # not ``busy``: it counts the mutex held right here
                return self._busy_refusal()
            if (refusal := self._pin_refusal()) is not None:
                return refusal
            if not self._lock.held:  # gone while the mutex was taken: no DISARM for a console that is no longer ours
                return self._release_unless_pinned()
            did = await self._disarm_before_release(self.disarm)
            released = self._release_unless_pinned()
        if did is None or released.cls is not ResultClass.OK:
            return released
        return ok(f"{released.text}; {did}")

    async def _disarm_before_release(self, disarm: Callable[[float], str | None]) -> str | None:
        """What the DISARM did (None: nothing to do). At a latch nothing is sent: what stands there is evidence. A DISARM that
        raises is logged, and the lock is still freed."""
        if self.latch_reason() is not None:
            return None
        try:
            return await anyio.to_thread.run_sync(disarm, LET_GO_DISARM_S)
        except Exception as exc:  # noqa: BLE001 - a console that cannot be switched off must not keep the lock from others
            LOG.error("console %s: DISARM before the lock was freed raised: %r", self.console_id, exc)
            return f"DISARM not done ({type(exc).__name__})"

    def _finish(self, result: ToolResult, session: GateSession | None = None) -> ToolResult:
        """Name the latch first on every non-OK result when it is set."""
        if (
            session is not None
            and session.worst_child is ResultClass.UNKNOWN
            and result.cls is ResultClass.UNKNOWN
            and not session.latched
            and self.memory_latch is None
        ):
            # PLAN 4 5.3 rule 3: a parent whose step ended UNKNOWN never answers UNKNOWN unlatched. ``_classified`` and
            # ``_record_cancelled`` latch before they get here; reaching this line is a gate bug, so it is logged loudly.
            LOG.error("%s: an UNKNOWN exit of a call with an UNKNOWN step is not latched", session.spec.name)
        if result.cls is ResultClass.OK or result.latch is not None:
            return result
        latch = (session.latch_seen if session else None) or self.latch_reason()
        if latch is None:
            return result
        return ToolResult(result.cls, result.reason, result.text, result.data, latch)

    async def _record_cancelled(self, spec: ToolSpec, args: Mapping[str, Any], call: CallInfo) -> ToolResult:
        """SR-1: the transcript line of a call that was cancelled after it passed the fence. The write is shielded and
        bounded; one that cannot be written latches. The class says what may have happened:

        * the tool's code never ran: REFUSED ``cancelled`` (nothing was sent);
        * latched, an effect mark out, or input sent and not settled whose abort the guard did not acknowledge: UNKNOWN;
        * input sent and not settled, the guard acknowledged the abort (``abort_acked``), nothing latched, no mark out:
          FAILED ``cancelled``, NO latch (Guy 2026-11-26, "no lock on cancel", item mcp-307; undoes N5 of 5422e615 and
          changes PLAN-REVIEW-1 B3's pinned UNKNOWN unlatched into FAILED unlatched);
        * input that had settled, and nothing else under way: FAILED ``cancelled`` (the console state is known);
        * a state change sent (``mark_state_sent``) and no effect mark out: FAILED ``cancelled`` (the end state was
          proven; a marked call is UNKNOWN with the mark's reason, through ``_cancelled``'s latch);
        * a recipe parent (``at_boundary``) with nothing latched and no state sent in this call: REFUSED ``cancelled``
          (PLAN 4 5.3 rule 2: "cancelled between steps; no step of this call changed state"), never "may be half done";
        * any other cancel while the tool's code ran (a transfer or a read cut off midway): UNKNOWN. Strict for a read,
          but a cancelled body cannot prove what it left behind, so it fails closed.

        Returns the result it recorded (``run_step`` hands it to ``absorb``).
        """
        session = call.session
        if session is not None and session.worst_child is ResultClass.UNKNOWN and not session.latched:
            # a recipe parent whose step ended UNKNOWN is UNKNOWN and latched, whatever else is true (rule 3)
            with anyio.CancelScope(shield=True):
                await self._ensure_latched(session, f"{spec.name}: cancelled after a step ended UNKNOWN", cls=OTHER_CLASS)
        if session is None or not (call.body_started or session.latched or session.effect_pending is not None or session.debugger_arm_sent):
            result = self._finish(refused(Reason.CANCELLED, "cancelled before anything was sent"), session)  # check 7's ARM sets a mark before body_started
        elif session.latched or session.effect_pending is not None or (session.unsettled and not session.abort_acked):
            if not session.latched:
                # every UNKNOWN latches (Guy's rule): a mark with no latch written, or input whose abort was not acknowledged
                # and never reached ``_stop_input``'s own latch: latch now, shielded
                why = (f"cancelled with an effect pending: {session.effect_pending}" if session.effect_pending is not None
                       else "cancelled after input was sent (the abort was not acknowledged)")  # fmt: skip
                with anyio.CancelScope(shield=True):
                    await self._ensure_latched(session, f"{spec.name}: {why}")
            result = self._unknown_cancel(session)
        elif session.unsettled:
            # input sent, the guard acknowledged the abort, nothing latched, no mark out: no lock on cancel (Guy 2026-11-26)
            result = self._finish(failed(Reason.CANCELLED, "cancelled after input was sent; the guard acknowledged the abort"), session)
        elif session.state_sent:
            # review 3 M1: a state change went out, no mark is out, so the last send's verdict (or a proven abort path) is in
            result = self._finish(failed(Reason.CANCELLED, "cancelled after a state change; the end state was proven"), session)
        elif session.played:
            result = self._finish(failed(Reason.CANCELLED, "cancelled; nothing was left half done"), session)
        elif session.at_boundary:
            result = self._finish(refused(Reason.CANCELLED, "cancelled between steps; no step of this call changed state"), session)
        elif session.debugger_arm_sent and not call.body_started:  # check 7's ARM was answered OK, then the cancel came
            result = self._finish(failed(Reason.CANCELLED, "cancelled after the link's ARM turned the debugger on; it is on now"), session)
        else:
            text = "cancelled while the tool ran; it may be half done"
            with anyio.CancelScope(shield=True):
                await self._ensure_latched(session, f"{spec.name}: {text}", cls=OTHER_CLASS)
            result = self._finish(self._unknown(session, Reason.CANCELLED, text), session)
        with anyio.CancelScope(shield=True):
            return await self._record(spec, args, result, call, bounded=True)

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
        if call.parts_ms:
            entry["parts_ms"] = dict(call.parts_ms)
        if call.connects_ms:
            entry["connect_ms"] = round(sum(call.connects_ms), 1)
        if call.neutral:
            entry["neutral"] = call.neutral
        if call.places:  # only an unattended call has them
            entry["place"] = list(call.places)
        if call.tag is not None:  # a recipe step's call: which parent call and which step (PLAN 4 5.2 point 7)
            entry["parent_call"] = call.parent_call_id
            entry["step"] = {
                "run": call.tag.run_id, "index": call.tag.index, "id": call.tag.step_id,
                "call": call.tag.call, "final": call.tag.final,
            }  # fmt: skip
        artifacts = _artifacts(result)
        if artifacts:
            entry["artifacts"] = artifacts
        if spec.kind is not Kind.CONSOLE:
            entry["console"] = False  # W2: PASS needs at least one real console call
        if self.tag_lines:
            entry["console_id"] = self.console_id  # evidence never mixes consoles (MULTI-CONSOLE 2.3)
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
            call.record_failed = True
            await self._latch_outside_session(reason)
            return ToolResult(result.cls, result.reason, result.text, result.data, result.latch or reason)
        except Exception as exc:  # noqa: BLE001 - a transcript fault must never turn a finished call into an exception
            LOG.error("transcript record failed: %r", exc)
        return result

    def note_job_end(self, job: str, cls: str, reason: str, call_id: str) -> None:
        """The transcript line of a background job's end (SPEED S5): the call that started it answered OK long before. Runs on
        the job's thread; raises ``RecordError``."""
        from threeds_mcp.run.transcript import JOB_END_EVENT  # noqa: PLC0415 - deferred: the run package imports this module

        entry: dict[str, Any] = {
            "event": JOB_END_EVENT, "tool": "title_install_job", "args": {"job_id": job}, "class": cls, "reason": reason, "latch": "",
            "call_id": f"{call_id}-job", "anchor_wall": time.time(), "anchor_mono": time.monotonic(), "sent_ms": [],
            "lease_left_s": None, "luma": "", "console": False,
        }  # fmt: skip
        if self.tag_lines:
            entry["console_id"] = self.console_id
        try:
            self.console.run.record(entry)
        except NotImplementedError:
            pass  # the transcript lane is not wired (tests with UnbuiltRun)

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

    async def _latch_outside_session(self, reason: str, *, cls: str = OTHER_CLASS) -> None:
        """Latch when no tool session is left (the transcript path): the guard, else latch-pending, else memory."""
        with anyio.CancelScope(shield=True):
            done = False
            try:
                with anyio.fail_after(CLEANUP_TIMEOUT_S):
                    done = await self.console.guard.latch(self.console_id, reason, cls=cls)
            except (OSError, TimeoutError):
                done = False
            if not done:
                try:
                    self.console.guard.latch_pending(self.console_id, reason, cls=cls)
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
        for listener in tuple(self._latch_listeners):
            try:
                listener(reason)
            except Exception as exc:  # noqa: BLE001 - a listener never breaks the latch path
                LOG.error("a latch listener failed: %s", type(exc).__name__)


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
