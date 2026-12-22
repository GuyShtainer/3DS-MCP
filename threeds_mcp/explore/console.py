"""The console backend of ``n3ds_explore`` (B2 plan sections 3-5): play random inputs on the real console through the gate, watch for
stops, hangs and a press that left the app, and replay a log for the shrinker.

Every console action is a ``Gate.run_step`` child of the explore call, tagged with ``StepTag``. Inputs and the run's first launch
are hard children. Shots, hang checks, the catch log, the process list and the reset's kill and launch are *soft*: a FAILED one does
not fail the call (``StepTag.soft``). An UNKNOWN child, a LATCH_SET refusal or a lost catch stops the run at once; nothing more is
sent and nothing is retried, cleared or waited out.

A stopped app is read, never ended here. A fault stays stopped (``gdb/catch.py``): ``reset`` refuses it (``ConsoleStop``) so the caller
ends the shrink. A panic or an interrupt is detachable, so a reset (``n3ds_kill`` then ``n3ds_launch catch=true``) can close it.
The clock and the sleep are injected so a test runs a ten-minute explore in no time.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import anyio

from threeds_mcp.explore import signature as sigmod
from threeds_mcp.explore.allow import HOME_MENU
from threeds_mcp.explore.model import GEN_VERSION, Action, Event, ExploreLog, Outcome, Sent, StopClass, action_call
from threeds_mcp.explore.shrink import OTHER, REPRODUCED, Verdict, stop, unknown
from threeds_mcp.explore.signature import Signature
from threeds_mcp.gdb.catch import DETACHABLE_STOPS
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.screens.image import ImageError, decode_png
from threeds_mcp.screens.templates import DEFAULT_TOLERANCE, TemplateError, match_score
from threeds_mcp.server.gate import StepOutcome, StepTag
from threeds_mcp.server.results import Reason, Refused, ResultClass, Unknown

START_NAME = "cold_launch_catch"
POLL_S = 1.0  # the longest sleep between two looks at the catch state
RESET_S_DEFAULT = 60.0  # plan section 4: the reset estimate until one is measured
INPUT_S_DEFAULT = 1.0
COLLECT_WAIT_S = 60.0  # the longest wait for the catch to finish reading a stop (registers and stacks over the link); plan m19.
# A guess, not a measurement (B2 fix C Q5): up to 64 threads x 16 KiB of stack plus a boot-symbol read can be slow. The HX-2 hardware row sets it.
COLLECT_POLL_S = 0.5
INPUT_TOOLS = ("n3ds_press", "n3ds_touch", "n3ds_swipe", "n3ds_sequence")
STEP_TOOLS = {"press": "n3ds_press", "touch": "n3ds_touch", "swipe": "n3ds_swipe", "sequence": "n3ds_sequence"}
NEEDED_TOOLS = (*INPUT_TOOLS, "n3ds_screenshot", "n3ds_hang_check", "n3ds_catch_log", "n3ds_processes", "n3ds_kill", "n3ds_launch")
# How a run or a replay ended, besides a stop kind (fault, panic, hang, user_break, exit, stop):
ENDS = ("time", "max_actions", "done", "left", "latched", "input_failed", "launch_failed", "cancelled")


class ConsoleStop(Exception):
    """A replay or reset that ends the whole shrink: ``reason`` is ``stuck_stop``, ``close_failed``, ``launch_failed``,
    ``input_failed``, ``left`` (a replay reached the HOME menu) or ``cancelled``. The caller turns it into ``shrink.stop(reason, detail)``."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


class ConsoleLatched(Exception):
    """A child ended UNKNOWN (or the gate refused ``latch_set``): the shrink stops latched; the caller turns it into ``shrink.unknown``."""

    def __init__(self, detail: str = "") -> None:
        super().__init__(detail)
        self.detail = detail


class _Halt(Exception):
    """Internal: a child that ends the run now (``how`` is one of ``ENDS``)."""

    def __init__(self, how: str, detail: str) -> None:
        super().__init__(detail)
        self.how, self.detail = how, detail


class CatchView(Protocol):
    """The catch session as explore reads it, with no packet sent (``gdb/catch.py``: ``state``, ``kind``, ``ended``, ``last_summary``,
    ``last_stop``). It always shows the *current* session, so a relaunch is seen. ``hang_rows(file)`` are the thread rows of the saved
    hang report the hang tool named in its reply (``gdb/hang.py`` ``thread_report`` rows)."""

    state: str
    kind: str | None
    ended: Any
    last_summary: Mapping[str, Any]
    last_stop: Any
    stops_collected: int

    def hang_rows(self, file: str | None) -> Sequence[Mapping[str, Any]]: ...


@dataclass(frozen=True)
class ConsoleConfig:
    run_id: str
    shot_every_s: float = 10.0
    hang_every_s: float = 30.0
    hang_seconds: int = 3
    targets: tuple[str, ...] = ("fault", "panic", "hang")
    match: str = "frames"
    max_actions: int = 2000
    pace_s: float = 3.0
    collect_wait_s: float = COLLECT_WAIT_S
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep

    def __post_init__(self) -> None:
        if self.match not in sigmod.MATCHES:
            raise Refused(Reason.BAD_ARGUMENT, f"match is one of {', '.join(sigmod.MATCHES)}")
        if min(self.shot_every_s, self.hang_every_s, self.pace_s) <= 0 or self.max_actions < 1 or self.hang_seconds < 2:
            raise Refused(Reason.BAD_ARGUMENT, "intervals, pace and max_actions must be positive; hang_seconds 2 or more")


@dataclass(frozen=True)
class Finding:
    """One failure the run found (a target kind). ``outcome`` carries the signature, the stop class and the evidence."""

    n: int
    kind: str
    signature: Signature
    at_ms: int
    outcome: Outcome


@dataclass(frozen=True)
class RunLog:
    """What ``explore`` did. ``stopped_by`` is a stop kind or one of ``ENDS``; ``log`` is the replayable record."""

    log: ExploreLog
    findings: tuple[Finding, ...]
    stopped_by: str
    detail: str
    actions_sent: int
    shots: int
    hang_checks: int
    outcome: Outcome | None


@dataclass
class _Run:
    t0: float
    seed: int
    sent: list[Sent] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    shot_due: float = 0.0
    hang_due: float = 0.0
    collected0: int = 0  # the catch's ``stops_collected`` before the run's launch: 0, a launch makes a new session (B2 fix C m3)
    shots: int = 0
    hang_checks: int = 0
    end: str | None = None
    detail: str = ""
    outcome: Outcome | None = None


def _hold_s(action: Action) -> float:
    """What the action itself takes on the console (its hold, swipe time or stick time), in seconds."""
    args = action.args
    if "steps" in args:
        return sum(int(s.get("ms", 0)) for s in args["steps"]) / 1000.0
    return int(args.get("hold_ms", args.get("ms", 0))) / 1000.0


def _refuse_home(args: Mapping[str, Any]) -> None:
    buttons = args.get("buttons") or [b for s in args.get("steps") or [] if isinstance(s, Mapping) for b in s.get("buttons") or []]
    if any(str(b).upper() == "HOME" for b in buttons):
        raise Refused(Reason.BAD_ARGUMENT, "explore never presses HOME")


class ConsoleBackend:
    """Plays inputs on the console under the explore call's gate session (``parent``). Implements ``model.Backend``."""

    name = "console"
    # A person closes the app from HOME, never we (the link route answers n3ds_kill with REFUSED close_from_home while the app is listed), so
    # every shrink test, verdict replay and paced replay, each of which needs a cold start, is skipped as "not confirmed" (n3ds_explore_emu).
    cold_start_by_hand = True

    def __init__(
        self,
        gate: Any,
        parent: Any,
        specs: Mapping[str, Any],
        catch_view: CatchView,
        manifest: Any,
        store: Any,
        cfg: ConsoleConfig,
    ) -> None:
        missing = [t for t in NEEDED_TOOLS if t not in specs]
        if missing:
            raise Refused(Reason.INTERNAL, f"explore needs these tools registered: {', '.join(missing)}")
        try:
            self.template = store.load(HOME_MENU)
        except TemplateError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"a console explore needs the {HOME_MENU} template") from exc
        self.gate, self.parent, self.specs, self.catch = gate, parent, specs, catch_view
        self.manifest, self.cfg = manifest, cfg
        self.probe = bool(getattr(manifest, "probe", False))
        self._resets: list[float] = []
        self._input_walls: list[float] = []
        self._index = 0
        self.last_run: _Run | None = None

    # ---- estimates for the shrinker ----------------------------------------------------------------------------------------
    @property
    def reset_s(self) -> float:
        """The largest measured reset (60 s until one is measured)."""
        return max(self._resets) if self._resets else RESET_S_DEFAULT

    @property
    def input_s(self) -> float:
        """The mean measured wall time of one input child less its own hold (1 s until one is measured)."""
        return sum(self._input_walls) / len(self._input_walls) if self._input_walls else INPUT_S_DEFAULT

    def carry_ms(self, action: Action, input_ms: int | None = None) -> int:
        """What a dropped action cost the run: its gap, its own hold and the input child's wall time (B2 fix C M1), so the survivors keep
        their times. ``input_ms`` is that wall time frozen for one shrink (N1); None reads the live mean."""
        wall_ms = input_ms if input_ms is not None else int(round(self.input_s * 1000))
        return action.gap_ms + int(round(_hold_s(action) * 1000)) + wall_ms

    def estimate_s(self, last_t_ms: int, n_inputs: int, watch_s: float) -> float:
        return self.reset_s + last_t_ms / 1000.0 + n_inputs * self.input_s + watch_s + self.input_s  # + the tail's one link shot

    # ---- one gate child ----------------------------------------------------------------------------------------------------
    async def _call(self, tool: str, args: Mapping[str, Any], *, soft: bool, acts: bool, step_id: str) -> StepOutcome:
        self._index += 1
        tag = StepTag(self.cfg.run_id, self._index - 1, step_id, 0, False, acts, soft=soft)
        self.parent.at_boundary = False
        out = await self.gate.run_step(self.parent, self.specs[tool], dict(args), tag=tag)
        result = out.result
        text = f"{tool}: {result.cls.value} {result.reason.value if result.reason else ''} {result.text}".strip()
        if result.cls is ResultClass.UNKNOWN or out.record_failed or (result.reason is Reason.LATCH_SET):
            raise _Halt("latched", text)
        if out.cancelled:
            raise _Halt("cancelled", text)
        return out

    def _event(self, run: _Run, kind: str, **info: Any) -> None:
        run.events.append(Event(kind, self._ms(run), {k: (v[:200] if isinstance(v, str) else v) for k, v in info.items()}))

    def _ms(self, run: _Run) -> int:
        return int((self.cfg.clock() - run.t0) * 1000)

    def _new_run(self, seed: int) -> _Run:
        run = _Run(self.cfg.clock(), seed)
        self._arm(run)
        return run

    def _arm(self, run: _Run) -> None:
        run.t0 = self.cfg.clock()
        run.shot_due, run.hang_due = self.cfg.shot_every_s * 1000.0, self.cfg.hang_every_s * 1000.0

    # ---- reading the catch -------------------------------------------------------------------------------------------------
    async def _check_catch(self, run: _Run) -> bool:
        """True when the run is over: a stop, an end or a loss was seen (nothing is sent but the loss's own log read)."""
        if run.end is not None:
            return True
        view = self.catch
        if view.ended is not None:
            why = str(getattr(view.ended, "why", view.ended))
            if why.startswith("lost"):
                await self._lost(run, why)
                return True
            return await self._exited(run, why)
        if view.state == "stopped":
            await self._stopped(run)
            return True
        return False

    async def _lost(self, run: _Run, why: str) -> None:
        # The log read answers the loss once as UNKNOWN: that is the latch. If it did not, the loss is raised here, so it is never missed.
        await self._call("n3ds_catch_log", {"kind": "stops", "tail": 1}, soft=True, acts=False, step_id=f"lost{self._index}")
        raise Unknown(Reason.CATCH_LOST, f"the catch was lost ({why[:120]})")

    async def _await_collected(self, run: _Run) -> None:
        """Plan m19: the catch sets ``state = stopped`` first and fills ``last_summary`` only when its collect is done. Wait (bounded)
        for ``stops_collected`` to pass the run's baseline (0: every run starts on a fresh launch, so a fault that collects before the run is
        armed is still counted); a catch that ends meanwhile ends the wait at once; a timeout is UNKNOWN (``_Halt("latched")``), never a stop with no summary."""
        waited = 0.0
        while int(self.catch.stops_collected) <= run.collected0:
            if self.catch.ended is not None:  # a loss or an exit during the collect: it will never finish, so do not wait the full bound
                why = str(getattr(self.catch.ended, "why", self.catch.ended))
                raise _Halt("latched", f"the catch ended while it collected the stop ({why[:120]})")
            if waited >= self.cfg.collect_wait_s:
                raise _Halt("latched", f"the catch stopped but did not finish collecting the stop within {self.cfg.collect_wait_s:.0f} s")
            await self.cfg.sleep(COLLECT_POLL_S)
            waited += COLLECT_POLL_S

    async def _stopped(self, run: _Run) -> None:
        await self._await_collected(run)
        view = self.catch
        summary = dict(view.last_summary)
        registers = dict(getattr(view.last_stop, "registers", None) or {})
        signature = sigmod.from_stop(summary, registers, self.cfg.match)
        kind = str(signature[0])
        stop_class: StopClass = "detachable" if str(summary.get("kind") or view.kind) in DETACHABLE_STOPS else "stuck"
        evidence = {"summary": summary, "r0": registers.get("r0")}
        self._record_stop(run, Outcome(signature, self._ms(run), kind, evidence, stop_class))

    def _record_stop(self, run: _Run, outcome: Outcome) -> None:
        self._event(run, outcome.kind, stop_class=outcome.stop_class)
        if outcome.kind in self.cfg.targets:
            run.findings.append(Finding(len(run.findings) + 1, outcome.kind, outcome.signature or (), outcome.at_ms, outcome))
        run.end, run.outcome = outcome.kind, outcome

    async def _exited(self, run: _Run, why: str) -> bool:
        listed = await self._call("n3ds_processes", {}, soft=True, acts=False, step_id=f"exit{self._index}-processes")
        rows = listed.result.data.get("processes") or []
        wanted = process_key(str(self.manifest.process_name))
        still = any(process_key(str(r.get("name"))) == wanted for r in rows if isinstance(r, Mapping))
        await self._shot(run)
        if run.end is not None:
            return True
        self._event(run, "exit", still_listed=still, why=why)
        if "exit" in self.cfg.targets:
            outcome = Outcome(("exit",), self._ms(run), "exit", {"why": why[:120]}, "none")
            run.findings.append(Finding(len(run.findings) + 1, "exit", ("exit",), outcome.at_ms, outcome))
            run.end, run.outcome = "exit", outcome
            return True
        again = await self._call("n3ds_launch", {"app": self.manifest.name, "catch": True}, soft=True, acts=True, step_id=f"relaunch{self._index}")
        if again.result.cls is not ResultClass.OK:
            run.end, run.detail = "launch_failed", again.result.text
            return True
        self._event(run, "relaunch")
        return False

    # ---- observations ------------------------------------------------------------------------------------------------------
    async def _shot(self, run: _Run) -> None:
        args: dict[str, Any] = {"which": "both", "route": "link"}
        if self.template.screen != "top":
            args["inline_all"] = True  # the top screen always comes inline; any other only on request
        out = await self._call("n3ds_screenshot", args, soft=True, acts=False, step_id=f"shot{run.shots}")
        run.shots += 1
        result = out.result
        png = dict(getattr(result, "images", ())).get(self.template.screen) if result.cls is ResultClass.OK else None
        if png is None:
            self._event(run, "shot_failed", result=result.cls.value)
            return
        try:
            score = match_score(decode_png(png).crop(self.template.region), self.template.pixels)
        except (ImageError, TemplateError) as exc:
            self._event(run, "shot_failed", why=str(exc))
            return
        if score <= DEFAULT_TOLERANCE:
            self._event(run, "left", score=round(score, 1))
            run.end, run.detail = "left", "a link shot matched the HOME menu: the app was left"
            return
        self._event(run, "shot", score=round(score, 1))

    async def _hang(self, run: _Run) -> None:
        source = "probe" if self.probe else "shots"
        out = await self._call("n3ds_hang_check", {"seconds": self.cfg.hang_seconds, "source": source}, soft=True, acts=False, step_id=f"hang{run.hang_checks}")
        run.hang_checks += 1
        result = out.result
        if result.reason is Reason.CATCH_STOPPED:  # the app stopped while we looked: that stop is the news, read from the catch state
            if not await self._check_catch(run):
                self._event(run, "hang_check_failed", reason="catch_stopped")
            return
        if result.cls is not ResultClass.OK:
            self._event(run, "hang_check_failed", result=result.cls.value, reason=result.reason.value if result.reason else "")
            return
        if result.data.get("hung") is not True:
            self._event(run, "hang_check", hung=False)
        elif result.data.get("source") == "probe":
            try:
                rows = self.catch.hang_rows(result.data.get("file"))
            except LookupError as exc:  # a hang whose threads cannot be read is unclear: UNKNOWN, never an empty signature
                raise _Halt("latched", f"the hang report could not be read ({exc})") from exc
            signature = sigmod.from_hang(rows)
            if not signature[2]:  # an empty name set would match any hang: it is not a target finding (B2 fix C m1)
                if not any(row.get("frames") or row.get("pc") for row in rows):  # no thread's registers were read: unclear, UNKNOWN (B2 fix D N4)
                    raise _Halt("latched", "the hang's threads could not be read")
                self._event(run, "suspected_hang")
                return
            self._record_stop(run, Outcome(signature, self._ms(run), "hang", {"threads": result.data.get("threads")}, "detachable"))
        else:
            self._event(run, "suspected_hang")  # a screenshot hang is never a finding and never shrunk (plan Q2)

    async def _wait_until(self, run: _Run, due_ms: float) -> bool:
        """Sleep to ``due_ms`` (run time), looking at the catch state each slice and taking the shots and hang checks that are due.
        True when the run ended meanwhile."""
        while True:
            if await self._check_catch(run):
                return True
            now = float(self._ms(run))
            if run.shot_due <= now:
                await self._shot(run)
                run.shot_due = float(self._ms(run)) + self.cfg.shot_every_s * 1000.0
                continue
            if run.hang_due <= now and "hang" in self.cfg.targets:
                await self._hang(run)
                run.hang_due = float(self._ms(run)) + self.cfg.hang_every_s * 1000.0
                continue
            if now >= due_ms:
                return False
            nxt = min(due_ms, run.shot_due, run.hang_due if "hang" in self.cfg.targets else due_ms)
            await self.cfg.sleep(min(POLL_S, max(nxt - now, 1.0) / 1000.0))

    # ---- inputs ------------------------------------------------------------------------------------------------------------
    async def _input(self, run: _Run, tool: str, args: Mapping[str, Any], step_id: str) -> tuple[StepOutcome, float] | None:
        """One hard input child and its wall seconds. None when the run ended on it (a stop explains a failure; else ``input_failed``)."""
        _refuse_home(args)
        began = self.cfg.clock()
        out = await self._call(tool, args, soft=False, acts=True, step_id=step_id)
        if out.result.cls is not ResultClass.OK:
            if not await self._check_catch(run):
                run.end, run.detail = "input_failed", f"{tool}: {out.result.cls.value} {out.result.text}"[:200]
            return None
        return out, self.cfg.clock() - began

    async def _play_action(self, run: _Run, action: Action) -> None:
        tool, args = action_call(action)
        at = self._ms(run)
        done = await self._input(run, tool, args, f"a{len(run.sent)}")
        if done is None:
            return
        run.sent.append(Sent(action, at, done[0].result.cls.value))
        self._input_walls.append(max(0.0, done[1] - _hold_s(action)))

    async def _drive(self, run: _Run, plan: Iterator[tuple[Action, int | None]], *, limit_ms: int | None, tail_s: float) -> None:
        """Play ``plan`` (each action with its absolute run time, or None for "its gap after the last one"), then watch ``tail_s``."""
        reason = "done"
        try:
            prev_end = 0
            for action, at in plan:
                if len(run.sent) >= self.cfg.max_actions:
                    reason = "max_actions"
                    break
                due = at if at is not None else prev_end + action.gap_ms
                if limit_ms is not None and due >= limit_ms:
                    reason = "time"
                    break
                if await self._wait_until(run, due):
                    break
                await self._play_action(run, action)
                if run.end is not None or await self._check_catch(run):
                    break
                prev_end = self._ms(run)
            if run.end is None:
                await self._tail(run, tail_s)
            if run.end is None:
                run.end = reason
        except _Halt as halt:
            run.end, run.detail = halt.how, halt.detail

    async def _tail(self, run: _Run, tail_s: float) -> None:
        """After the last input: poll the catch state, then one hang check (when hangs are targeted), then one last look."""
        if tail_s > 0:
            if await self._wait_until(run, self._ms(run) + max(0.0, tail_s - self.cfg.hang_seconds) * 1000.0):
                return
            if "hang" in self.cfg.targets:
                await self._hang(run)
        if await self._check_catch(run):  # B2 fix D N2: a recorded hang, stop or exit is never overwritten by the look, and nothing more is sent
            return
        await self._shot(run)  # B2 fix C B1: a short replay may never reach a due shot, so the HOME look is taken here for every run
        if run.end is None:
            await self._check_catch(run)

    # ---- the three public runs ---------------------------------------------------------------------------------------------
    async def explore(self, seconds: int, gen: Iterable[Action], *, seed: int) -> RunLog:
        """Launch the app under a catch (the run's one hard launch), then play ``gen`` for ``seconds`` of run time."""
        run = self._new_run(seed)
        try:
            out = await self._call("n3ds_launch", {"app": self.manifest.name, "catch": True}, soft=False, acts=True, step_id="launch")
            if out.result.cls is not ResultClass.OK:
                run.end, run.detail = "launch_failed", f"{out.result.cls.value} {out.result.text}"[:200]
            else:
                self._arm(run)
                self._event(run, "launch")
                await self._drive(run, ((a, None) for a in gen), limit_ms=seconds * 1000, tail_s=0.0)
        except _Halt as halt:
            run.end, run.detail = halt.how, halt.detail
        self.last_run = run
        log = ExploreLog(seed, GEN_VERSION, START_NAME, tuple(run.sent), tuple(run.events))
        return RunLog(log, tuple(run.findings), run.end or "done", run.detail, len(run.sent), run.shots, run.hang_checks, run.outcome)

    async def reset(self) -> None:
        """Bring the app to a cold start under a catch: ``n3ds_kill`` then ``n3ds_launch catch=true``, both soft. Only a launch route whose
        close works gets past the kill: ``n3ds_kill`` reads the process list and is REFUSED ``close_from_home`` while the app is listed, so
        on the link route this ends ``close_failed`` unless a person closed the app from HOME first (the explorer's shrink does not call it).

        A stopped fault is never reset (``ConsoleStop("stuck_stop")``). A close that leaves the app listed is ``close_failed``; a
        launch that fails is ``launch_failed``. An UNKNOWN child raises ``ConsoleLatched``."""
        view = self.catch
        if view.state == "stopped" and str(view.kind or view.last_summary.get("kind")) not in DETACHABLE_STOPS:
            raise ConsoleStop("stuck_stop", "the app is stopped on a fault and cannot be closed from here")
        began, n = self.cfg.clock(), self._index
        try:
            killed = await self._call("n3ds_kill", {"target": self.manifest.process_name}, soft=True, acts=True, step_id=f"reset{n}-kill")
            if killed.result.cls is not ResultClass.OK:
                raise ConsoleStop("close_failed", f"{killed.result.cls.value} {killed.result.text}"[:200])
            started = await self._call("n3ds_launch", {"app": self.manifest.name, "catch": True}, soft=True, acts=True, step_id=f"reset{n}-launch")
            if started.result.cls is not ResultClass.OK:
                raise ConsoleStop("launch_failed", f"{started.result.cls.value} {started.result.text}"[:200])
        except _Halt as halt:
            raise _to_exception(halt) from None
        self._resets.append(self.cfg.clock() - began)

    async def replay(self, log: ExploreLog, watch_s: float) -> Outcome:
        """Play ``log``'s inputs by their gaps (each ``gap_ms`` after the last one ended; the caller has reset), keep the observation
        cadence, then watch ``watch_s``. The gaps, not ``t_ms``, are the timing, so a shrink that shortens a gap shortens the replay."""
        run = self._new_run(log.seed)
        await self._drive(run, ((s.action, None) for s in log.sent), limit_ms=None, tail_s=watch_s)
        return self._outcome(run)

    async def paced_replay(self, steps: Sequence[Mapping[str, Any]], watch_s: float) -> Outcome:
        """Reset, then play a recipe's own input steps (``press``, ``touch``, ``swipe``, ``sequence``, ``sleep``) with ``pace_s`` of
        neutral after each (plan step 7), then watch ``watch_s``. For the paced confirm of a saved recipe."""
        for step in steps:
            if step.get("do") not in (*STEP_TOOLS, "sleep"):
                raise Refused(Reason.BAD_ARGUMENT, f"a paced replay plays input and sleep steps only, not {step.get('do')!r}")
            _refuse_home({k: v for k, v in step.items() if k != "do"})
        await self.reset()
        run = self._new_run(0)
        try:
            for number, step in enumerate(steps):
                do = step["do"]
                if do == "sleep":
                    stopped = await self._wait_until(run, self._ms(run) + float(step["seconds"]) * 1000.0)
                else:
                    args = {k: v for k, v in step.items() if k != "do"}
                    stopped = await self._input(run, STEP_TOOLS[do], args, f"p{number}") is None
                    stopped = stopped or await self._check_catch(run)
                if stopped or await self._wait_until(run, self._ms(run) + self.cfg.pace_s * 1000.0):
                    break
            if run.end is None:
                await self._tail(run, watch_s)
        except _Halt as halt:
            run.end, run.detail = halt.how, halt.detail
        return self._outcome(run)

    def _outcome(self, run: _Run) -> Outcome:
        self.last_run = run
        if run.end == "latched":
            raise ConsoleLatched(run.detail)
        if run.end == "left":
            raise ConsoleStop("left", run.detail)
        if run.end in ("input_failed", "launch_failed", "cancelled"):
            raise ConsoleStop(run.end, run.detail)
        if run.outcome is not None:
            return run.outcome
        return Outcome(None, self._ms(run), "none", {}, "none")


def _to_exception(halt: _Halt) -> Exception:
    return ConsoleLatched(halt.detail) if halt.how == "latched" else ConsoleStop(halt.how, halt.detail)


async def replay_verdict(backend: ConsoleBackend, log: ExploreLog, want: Signature, watch_s: float) -> Verdict:
    """One shrink test: reset, replay, compare. The signature that equals ``want`` reproduced; any other end is ``other``. A stop the
    reset cannot close, a failed close or launch, or a failed input ends the shrink; an UNKNOWN child latches it."""
    try:
        await backend.reset()
        outcome = await backend.replay(log, watch_s)
    except ConsoleLatched as exc:
        return unknown(exc.detail)
    except ConsoleStop as exc:
        return stop(exc.reason, exc.detail)
    if outcome.stop_class == "stuck":
        return stop("stuck_stop", f"a {outcome.kind} left the app stopped and it cannot be closed from here")
    return REPRODUCED if outcome.signature == want else OTHER
