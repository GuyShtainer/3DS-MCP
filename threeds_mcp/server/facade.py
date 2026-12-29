"""The ``Console`` facade: every protocol a lane codes against (PLAN 3.1).

Each area is a ``typing.Protocol``. A lane implements its own area for real and tests
against the fake in ``tests/fakes/<area>.py``; nobody reaches past the facade. Calls that
do I/O are ``async``. See docs/phase1/FACADE.md for who builds and who consumes each one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from threeds_mcp.script import Step

if TYPE_CHECKING:
    from threeds_mcp.server.gate import GateSession

GUARD_PROTOCOL = 2  # the guard protocol this server speaks (lane K's guard reports it in status)

Which = Literal["top", "bottom", "both"]
Verdict = Literal["PASS", "FAIL", "UNPROVEN"]


# ---------------------------------------------------------------- guard
@dataclass(frozen=True)
class GuardStatus:
    """The guard's state. ``reachable=False`` means nothing answered; the rest is then default.

    Wire keys (lane K's contract): ``protocol`` (int), ``bound`` (this client is the bound one),
    ``lease_s`` (seconds left or null), ``latched`` (bool) + ``latch_reason``, ``playing``.
    """

    reachable: bool
    protocol: int = 0
    bound: bool = False
    lease_s: float | None = None
    latch: str | None = None
    playing: bool = False
    error: str = ""
    digests: Mapping[str, str] | None = field(default=None, repr=False)  # a protocol-3 guard's host digest per id (B1, R2-N4): repr=False so a log or a repr of the status never prints a value derived from a host
    latches: Mapping[str, str] | None = None  # a protocol-3 guard's latch per console id (R2-S1); None: a protocol-2 guard, whose one latch is n1's
    mode: str = "window"  # "unattended": a keeper with no window answers; any other text than these two is refused
    policy: dict[str, Any] | None = None  # keeper only: {code, days_left, warn}
    refused: dict[str, str] | None = None  # keeper only, per console id: "" or "<code>: <text>"
    parks: dict[str, dict[str, Any]] | None = None  # keeper only, per console id: the park summary (absent: it could not be read)
    person_stops: int = 0  # the e, n and q keys pressed in the guard window so far; a guard that does not say reads 0

    @property
    def unattended(self) -> bool:
        """True when a keeper answers: there is no person, no bind and no lease."""
        return self.mode == "unattended"

    def refusal_of(self, console_id: str) -> str:
        """The keeper's refusal of ``console_id``, "" when served. A console it said nothing about is refused (fail closed)."""
        text = (self.refused or {}).get(console_id)
        return "policy_unreadable: the guard said nothing about this console" if text is None else text


@dataclass(frozen=True)
class PlayOutcome:
    """The outcome of ``guard.play``.

    ``reached`` is False when nothing was sent (the guard could not be connected); ``lost`` is
    True when the request went out but the answer never came (the guard or the link died, or
    the reply timed out): the console's input state is then unknown. ``started`` is False only when the
    guard said that it refused the script before it played any of it.
    """

    ok: bool
    error: str = ""
    sent_ms: Sequence[float] = ()
    anchor_wall: float = 0.0
    anchor_mono: float = 0.0
    reached: bool = True
    lost: bool = False
    started: bool = True


@dataclass(frozen=True)
class ConfirmResult:
    """A guard confirmation: ``yes`` only on an explicit ``y``; ``reason`` says why not."""

    yes: bool
    reason: str = ""


class GuardFacade(Protocol):
    """The guard: the only path to the console's input. Built by lane K (client side: S0)."""

    async def hello(self, *, pid: int, name: str, code: str) -> bool:
        """Announce this server (and keep the connection open); True when the guard bound it."""
        ...

    async def play(self, script: Sequence[Step]) -> PlayOutcome:
        """Play a validated script on the guard's clock."""
        ...

    async def abort(self) -> bool:
        """Abort and send neutral; True when the guard acknowledged."""
        ...

    async def status(self) -> GuardStatus:
        """Return the guard's state (latch, protocol, binding, lease); never raises."""
        ...

    async def confirm(self, question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
        """Ask the human in the guard window; no answer within the confirm bound = no. ``timeout_s`` (X7) is how long the human has."""
        ...

    async def latch(self, console_id: str, reason: str, *, cls: str = "other") -> bool:
        """Ask the guard to set ``console_id``'s durable latch of class ``cls``; False when it is unreachable."""
        ...

    def latch_pending(self, console_id: str, reason: str, *, cls: str = "other") -> None:
        """Write the on-disk ``latch-pending`` record (the guard is gone). Synchronous: it must
        work inside a cancelled, shielded cleanup. The server never deletes it."""
        ...


# ---------------------------------------------------------------- gdb
@dataclass(frozen=True)
class ProcessInfo:
    """One process from Luma's ``osdata``: pid and the 8-character name only."""

    pid: int
    name: str


@dataclass(frozen=True)
class LumaInfo:
    """The last Luma version seen and when (``seen_mono`` is a ``clock.mono()`` value)."""

    version: str
    debugger_on: bool
    seen_mono: float


@dataclass(frozen=True)
class LumaCheck:
    """Gate step 7's result for one GDB connection."""

    ok: bool
    version: str = ""
    debugger_on: bool = False
    error: str = ""


class GdbFacade(Protocol):
    """The fenced GDB client. Built by lane G.

    ``unconfirmed_halt`` is the text of the last halt no reply confirmed as resumed (a cancel cannot raise
    ``Unknown``) and ``unconfirmed_halts`` counts how often it was set: the gate latches when the count grows
    during a call, whatever the tool returned.
    """

    unconfirmed_halt: str | None
    unconfirmed_halts: int

    async def processes(self) -> list[ProcessInfo]:
        """List processes (``osdata``)."""
        ...

    async def read(self, target: str, where: str | int, length: int) -> bytes:
        """Read ``length`` bytes of manifest process ``target`` at a symbol name or an address."""
        ...

    def last_luma(self) -> LumaInfo | None:
        """The cached Luma version of the last GDB connection, or None. Never connects."""
        ...

    async def check(self) -> LumaCheck:
        """Check Luma's version and debugger on the current GDB connection (cached per connection;
        connects when needed). Gate step 7."""
        ...


# ---------------------------------------------------------------- files
@dataclass(frozen=True)
class FileInfo:
    """What a ``put`` wrote: size and SHA-1 of the bytes read back."""

    path: str
    size: int
    sha1: str


class FilesFacade(Protocol):
    """The single vFile client. Built by lane F. No raw write or unlink is exposed."""

    async def get(self, path: str) -> bytes:
        """Read a file (policy: manifest logs/saves/writable, ``sdmc:/3ds-mcp/``, own shots)."""
        ...

    async def put(self, path: str, data: bytes) -> FileInfo:
        """Write a file with read-back and restore (policy: manifest writable, ``sdmc:/3ds-mcp/``)."""
        ...

    async def exists(self, path: str) -> bool:
        """Say whether a path exists (a stat, never a failed open)."""
        ...

    async def exists_many(self, paths: Sequence[str]) -> list[bool]:
        """Stat several paths in one pipelined batch (same policy as ``exists``), answers in the order given.
        Any error fails the whole batch (raises); never a guessed False."""
        ...

    def note_own_shot(self, stem: str) -> None:
        """Record that this run created screenshot ``stem`` (the macro calls it once the name is known),
        so that ``delete_own_shot`` accepts it. Raises ``Refused`` for a string that is not a shot stem."""
        ...

    async def delete_own_shot(self, stem: str) -> bool:
        """The macro's only delete: a name this run created under ``sdmc:/luma/screenshots/``."""
        ...


# ---------------------------------------------------------------- screens, context
@dataclass(frozen=True)
class ClockSample:
    """One clock sample: console time minus host time at a point (offset plus the A-to-name delay)."""

    offset_ms: float
    source: str
    at_mono: float


@dataclass(frozen=True)
class ShotResult:
    """The outcome of one screenshot macro run.

    ``status`` is ``ok`` or the macro's failure word (``missed``, ``no_bot``, ``ambiguous``, ...).
    ``images`` maps ``top`` / ``bottom`` (/ ``top_right``) to PNG bytes, ``paths`` to the run-folder
    files. ``latched`` is True when the macro set the latch.
    """

    status: str
    images: Mapping[str, bytes] = field(default_factory=dict)
    paths: Mapping[str, str] = field(default_factory=dict)
    sample: ClockSample | None = None
    note: str = ""
    latched: bool = False

    @property
    def ok(self) -> bool:
        """True when the shot succeeded."""
        return self.status == "ok"


class ScreensFacade(Protocol):
    """Screenshots and closed checks. Built by lane V."""

    async def shot(self, session: GateSession, which: Which, *, right_eye: bool = False) -> ShotResult:
        """Run the screenshot macro (one critical section) for ``which`` screens. Every play goes through
        ``session.play`` (rechecks, ``played`` bookkeeping); a span that must finish uses ``session.shielded()``."""
        ...


Origin = Literal["macro", "a_probe", "tool"]  # whose input a play is (PLAN 8.0)


@dataclass(frozen=True)
class ContextState:
    """What the server believes is in front. ``name`` is ``unknown`` until bootstrapped.

    ``how`` says how it was verified (``g_frame``, ``confirm``, ``shot``, ``none``; Phase 2 adds ``expected``
    and ``template``); ``set_mono`` is when; ``inputs_since`` counts inputs noted since. ``proven`` is False for
    a context that was only *expected* (entered by a step whose effect is not yet shown); Phase 1 states are proven.
    """

    name: str = "unknown"
    how: str = "none"
    set_mono: float = 0.0
    inputs_since: int = 0
    proven: bool = True


class ContextFacade(Protocol):
    """The context state machine (name, how verified, when, inputs since) and, from Phase 2, the menu state.

    Built by lane V (Phase 1) and B1 (Phase 2: the deferred menu state, PLAN section 3.1)."""

    def current(self) -> ContextState:
        """Return the current context."""
        ...

    def admit(self, buttons: Sequence[str], origin: Origin) -> None:
        """Raise ``Refused(MENU_UNPROVEN)`` before any packet when the menu is deferred and this input is not allowed."""
        ...

    def note_input(self, buttons: Sequence[str], origin: Origin = "tool") -> None:
        """Record an input; it may keep or drop the context by lane V's rules."""
        ...

    def set(self, name: str, how: str) -> None:
        """Set the context after a verified bootstrap."""
        ...

    def invalidate(self) -> None:
        """Set the context to ``unknown`` (any latch, any unexpected input). The menu state is untouched."""
        ...

    def expect(self, name: str) -> None:
        """Enter ``name`` as expected, not proven (a step's own effect, shown by the next template)."""
        ...

    def note_template(self, name: str, template_id: str, matched: bool) -> None:
        """Record a template match attempt for context ``name``."""
        ...

    def prove(self, name: str, template_id: str) -> None:
        """After a matched mark for ``name``: the context is proven."""
        ...

    def last_template(self) -> Any:
        """The last ``TemplateMark`` or None."""
        ...

    def arm_tail(self) -> None:
        """Allow one B-only macro play (the B tail of a BMP this call found)."""
        ...

    def disarm_tail(self) -> None:
        """Drop an unused B tail (the end of the call that armed it)."""
        ...

    def note_aprobe(self, bmp: bool) -> None:
        """Record the A-probe's result for the last input."""
        ...

    def menu(self) -> Any:
        """The ``MenuStatus``: closed or deferred, since when, why."""
        ...

    def defer(self, reason: str) -> None:
        """The Rosalina menu may be open: it is unproven until a settle effect."""
        ...

    def require_closed(self) -> None:
        """Raise ``Refused(MENU_UNPROVEN)`` when the menu is deferred."""
        ...

    def settle_menu(self, effect: str, *, launched_here: bool = False) -> bool:
        """Settle a deferred menu by ``effect``; False leaves it deferred."""
        ...

    def note_process_change(self, name: str, appeared: bool, *, launched_here: bool = False) -> None:
        """A process appeared or left: the context becomes unknown (or ``no_app``); the menu state is untouched."""
        ...


# ---------------------------------------------------------------- clock, manifests, run
@dataclass(frozen=True)
class ConsoleTime:
    """An estimate of the console's wall clock: ``utc`` (epoch s), ``age_s`` since the last good sample."""

    utc: float
    age_s: float
    source: str


class ClockFacade(Protocol):
    """Host time and the console clock model. Host side built in S0's fake; ClockStore by lane W2."""

    def wall(self) -> float:
        """Host wall time (epoch seconds)."""
        ...

    def mono(self) -> float:
        """Host monotonic time (seconds)."""
        ...

    def console_time(self) -> ConsoleTime | None:
        """The console clock estimate, or None when no good sample is young enough."""
        ...

    def add_sample(self, sample: ClockSample) -> None:
        """Feed a sample (lane V's shots, lane G's ``clock_refresh``)."""
        ...

    def forget(self) -> None:
        """Drop the model: the console clock was set."""
        ...


@dataclass(frozen=True)
class Manifest:
    """A manifest, reduced to what the facade consumers need. Lane W1 owns the schema."""

    name: str
    title_id: str
    process_name: str
    logs: tuple[str, ...] = ()
    saves: tuple[str, ...] = ()
    writable: tuple[str, ...] = ()
    build_id_symbol: str = ""
    frame_symbol: str = ""
    regions: tuple[tuple[int, int], ...] = ()  # (start, length) of the memory a read may touch; lane W1 fills it from the ELF
    # Phase 2 (lanes B/C/E); the defaults are the schema's
    kill_safe: bool = False
    transient: tuple[str, ...] = ()
    install_proof: str = "fbi_notify"
    boot_ms: int = 6000
    quiet_ms: int = 0
    save_size: int = 0
    optional_saves: tuple[str, ...] = ()
    backup: tuple[str, ...] = ()
    save_copy_kib: int = 0
    # Phase 3 (lane H2's schema): the debug probe. ``symbols`` are the manifest's SymbolSpec objects (``name``, ``size``,
    # ``type``; ``n3ds_peek`` and the memory source read them); ``probe_boot`` is the boot file the probe's tools may read.
    probe: bool = False
    probe_boot: str = ""
    symbols: tuple = ()
    repo: str = ""  # K4a: the project's repo folder for the C10 scan ("" = none; relative: to the config folder)
    break_names: tuple[str, ...] = ()  # K7-4 break: the code functions a recipe's ``break.at`` may name (never a data symbol)
    kind: str = ""  # K4b: "hbldr_host" for the title the loader runs a .3dsx in; "" for an app
    max_hold_ms: int = 0  # AT1a: the longest n3ds_hold may hold in this app (the user accepted it); 0 = no hold
    net_address_file: str = ""  # B5: where a net fixture's address is written (the recipe planner reads it); "" = no net key


class ManifestsFacade(Protocol):
    """Loaded manifests. Built by lane W1."""

    def names(self) -> list[str]:
        """The manifest names."""
        ...

    def get(self, name: str) -> Manifest | None:
        """One manifest by name."""
        ...

    def for_process(self, process_name: str) -> Manifest | None:
        """The manifest whose 8-character process name matches."""
        ...


@dataclass(frozen=True)
class RunInfo:
    """A run folder: ``folder`` is its path, ``label`` what the caller named it."""

    folder: str
    label: str
    started_utc: str
    verdict: str = ""
    owner: str = ""  # "" a plain run (n3ds_run_start), "recipe" a recipe's run (only n3ds_recipe_end may close it)


class RunFacade(Protocol):
    """The run folder and transcript. Built by lane W2."""

    def current(self) -> RunInfo | None:
        """The open run, or None."""
        ...

    def start(self, label: str, *, owner: str = "") -> RunInfo:
        """Open a run folder and its transcript (``owner``: ``"recipe"`` tags a recipe's run)."""
        ...

    def end(self, verdict: Verdict, note: str = "", *, latched: str | None = None, owner: str = "") -> RunInfo:
        """Close the run with PASS / FAIL / UNPROVEN (``latched``: the live latch reason, which refuses PASS;
        ``owner`` must equal the run's owner tag)."""
        ...

    def record(self, entry: Mapping[str, Any]) -> None:
        """Append one transcript line (flushed). The gate calls it once per gated call; raises
        ``threeds_mcp.run.RecordError`` when the line cannot be made durable (the gate then latches)."""
        ...

    def records(self, event: str) -> list[dict[str, Any]]:
        """This run's verified lines whose ``event`` is ``event``; raises ``TranscriptBroken`` when the file
        cannot be trusted (the caller then treats nothing as its own)."""
        ...

    def note_latch(self, reason: str) -> None:
        """A latch was set during the open run (PASS is then refused)."""
        ...

    def unknown_pending(self) -> str:
        """Empty when no unresolved UNKNOWN call is on record, else why PASS is refused."""
        ...


# ---------------------------------------------------------------- calibration, fence
@runtime_checkable
class CalibrationFacade(Protocol):
    """The loaded calibration (``threeds_mcp.calibration.Calibration`` implements it)."""

    inert: bool
    reason: str
    digest: str

    def as_inert(self, reason: str) -> CalibrationFacade:
        """An inert copy saying ``reason`` (used when the file is not confirmed)."""
        ...

    def param(self, name: str) -> float:
        """Effective value of a parameter."""
        ...

    def flag(self, name: str) -> bool:
        """True only for a cleared flag."""
        ...

    def flag_list(self, name: str) -> tuple[str, ...]:
        """The list a cleared flag carries (``shot_contexts`` contexts, ``menu_inert_keys`` keys); empty when off."""
        ...

    def accepted_luma(self) -> tuple[str, ...]:
        """Luma versions the gate accepts (v13.4 plus the cleared ``tested_luma`` versions)."""
        ...

    def describe(self) -> dict[str, Any]:
        """Params with sources, flags with cleared text, inert reason."""
        ...


@dataclass(frozen=True)
class FenceVerdict:
    """Gate step 2: an unconsumed hook ``allow`` record for this call was found (and consumed) or not."""

    allowed: bool
    reason: str = ""


class FenceFacade(Protocol):
    """The sub-agent fence's server side. Built by lane H."""

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        """Find an unconsumed ``allow`` record for ``tool`` (<= 5 s old), consume it, say so. When the
        request's ``_meta`` carried a tool-use id it is passed here and must match the record's id."""
        ...

    def hint(self) -> str:
        """A one-line early hint for ``status`` (is the hook entry configured?). Never blocks."""
        ...


# ---------------------------------------------------------------- the aggregate
DirectNeutral = Callable[[], Awaitable[int]]


@dataclass
class Console:
    """Everything a tool may touch. ``neutral`` is the direct UDP path of ``cli.send_neutral``:
    it never goes through the guard, and returns how many packets it sent."""

    guard: GuardFacade
    gdb: GdbFacade
    files: FilesFacade
    screens: ScreensFacade
    context: ContextFacade
    clock: ClockFacade
    manifests: ManifestsFacade
    run: RunFacade
    calibration: CalibrationFacade
    fence: FenceFacade
    neutral: DirectNeutral
