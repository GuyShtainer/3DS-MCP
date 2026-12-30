"""The four recipe tools (KIT-K7-3 Part B, PLAN section 5.1): ``n3ds_recipe_check``, ``n3ds_recipe_start``, ``n3ds_recipe_next``, ``n3ds_recipe_end``.

Kinds: check is LOCAL (it sends nothing), start and end are SAFETY (gate steps 1 and 2 only: they send nothing, and end must work while
the latch is set), next is CONSOLE (it runs the steps through ``Gate.run_step``). All four sit in the ``core`` group.

``build_recipe_tools(services)`` takes a callable returning ``RecipeServices`` (built after ``assemble``, because it reads the registry's
active specs). The tools keep the one live ``Runner`` in a closure and drop it when it ends. A ``RecipeLoader`` is never stored: each
call asks ``services.loader()`` again, so a calibration flag flipped since the last call shows (``log_read_running``).
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from threeds_mcp.guardapp import words
from threeds_mcp.recipes import evidence
from threeds_mcp.recipes.loader import LoadedRecipe
from threeds_mcp.recipes.plan import Plan, plan as make_plan
from threeds_mcp.recipes.runner import NextOutcome, Runner, RunnerRefused
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.recipes.session import RecipeServices, end_recipe, new_watch, reason_for, start_recipe
from threeds_mcp.run.transcript import RecordError, RunRefused
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Refused, Reason, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

LOG = logging.getLogger(__name__)
RECIPE_TOOL_BUDGET = ToolBudget(60.0, 0.0)  # start and end: local work (the lease is read by start itself, against the plan)
IDLE_NEXT_BUDGET = ToolBudget(5.0, 0.0)  # next with no live run, or a run that cannot go on: refused before it sends
NOTE_CAP = 200
# PLAN 5.4 sets the call's deadline to the segment's worst case + the finally reserve, and the runner's time check wants
# ``time_left_s() >= step budget + finally reserve``: with no slack the first step is always short by the time the gate's checks took.
# The deadline therefore carries this slack (a gap between plan and code, named in the hand-back).
NEXT_SLACK_S = 5.0

# The store's own refusals, as ``run/tools.py`` maps them.
STORE_REASONS = {"run_open": Reason.BUSY, "run_owned": Reason.LOCK_HELD, "recipe_owned": Reason.BUSY, "latched": Reason.LATCH_SET,
                  "latched_earlier": Reason.LATCH_SET, "in_flight": Reason.BUSY, "broken": Reason.INTERNAL, "job_failed": Reason.BAD_ARGUMENT}  # fmt: skip

CHECK_REASONS = frozenset({Reason.RECIPE_INVALID, Reason.RECIPE_MISMATCH, Reason.RECIPE_HIDDEN, Reason.FLAG_OFF, Reason.BAD_ARGUMENT})
START_REASONS = CHECK_REASONS | {Reason.RECIPE_CONSOLE, Reason.CATCH_LIVE, Reason.CATCH_STOPPED, Reason.LATCH_SET, Reason.BUSY, Reason.LOCK_HELD,
                                 Reason.STATE_DIR_UNUSABLE, Reason.LEASE_SHORT, Reason.LEASE_NONE, Reason.INTERNAL}  # fmt: skip
NEXT_REASONS = frozenset({Reason.CONSOLE_REQUIRED, Reason.BUSY, Reason.INTERNAL, Reason.RECIPE_TAINTED, Reason.EXPECT_FAILED, Reason.LOG_HELD,
                          Reason.HUMAN_NO, Reason.CATCH_LEFT, Reason.LINK_DROPPED, Reason.LEASE_SHORT, Reason.NEEDS_HUMAN})  # fmt: skip
END_REASONS = frozenset({Reason.CONSOLE_REQUIRED, Reason.BUSY, Reason.INTERNAL, Reason.CATCH_LEFT})


def _split(recipe: str) -> tuple[str, str]:
    """``<app>/<name>``; anything else is BAD_ARGUMENT."""
    app, slash, name = recipe.partition("/")
    if not slash or not app or not name or "/" in name:
        raise Refused(Reason.BAD_ARGUMENT, "name a recipe as <app>/<name>; n3ds_recipe_check with no recipe lists them")
    return app, name


def _recipe_refusal(error: RecipeError) -> Refused:
    return Refused(reason_for(error), error.text)


def plan_of(services: RecipeServices, loaded: LoadedRecipe, inputs: Mapping[str, str] | None) -> Plan:
    """PLAN 4.11 steps 2-4 against the accepted manifest and the tools registered now. Raises ``Refused``."""
    console, registry = services.console, services.registry
    manifest = console.manifests.get(loaded.recipe.app)
    if manifest is None:
        raise Refused(Reason.RECIPE_MISMATCH, f"no accepted manifest for app {loaded.recipe.app!r}")
    specs = {s.name: s for s in registry.active()}
    try:
        return make_plan(loaded.recipe, manifest, specs, set(specs), registry.validate_args, console.calibration.flag, inputs,
                         digest=console.manifests.digest(manifest.name) or "",
                         widening_digest=console.manifests.widening_digest(manifest.name) or "", parameters=registry.parameters)  # fmt: skip
    except RecipeError as exc:
        raise _recipe_refusal(exc) from exc


def load_recipe(services: RecipeServices, recipe: str) -> LoadedRecipe:
    app, name = _split(recipe)
    try:
        return services.loader().find(app, name)
    except RecipeError as exc:
        raise _recipe_refusal(exc) from exc


def _minutes(seconds: float) -> float:
    return round(seconds / 60.0, 1)


def _step_rows(plan: Plan) -> list[dict[str, Any]]:
    return [{"index": p.step.index, "id": p.step.id, "do": p.step.do, "final": p.step.final, "segment": p.segment,
             "budget_s": round(p.budget_s, 1), "calls": [c.tool for c in p.calls], **({"skipped": p.skipped} if p.skipped else {})}
            for p in plan.steps]  # fmt: skip


def _windows(plan: Plan) -> list[dict[str, Any]]:
    """The timed windows: the ``n3ds_quiet`` calls the plan holds (the open and the close)."""
    return [{"step": p.step.id, "quiet": [c.args.get("seconds") for c in p.calls if c.tool == "n3ds_quiet"]}
            for p in plan.steps if any(c.tool == "n3ds_quiet" for c in p.calls)]  # fmt: skip


STIMULI_NOTE = "call n3ds_sitting_consent what=stimuli after n3ds_recipe_start"  # a picture or sound step is refused without Guy's yes


def _plan_data(plan: Plan, loaded: LoadedRecipe) -> dict[str, Any]:
    return {
        "recipe": f"{loaded.app}/{loaded.name}", "title": loaded.recipe.title, "revision": loaded.recipe.revision, "source": loaded.source,
        "steps": _step_rows(plan), "tools_called": list(plan.tools_called),
        "guard_questions": [p.guard_question for p in plan.steps if p.guard_question], "held_rule": plan.held_rule,
        "windows": _windows(plan), "total_budget_s": round(plan.total_budget_s, 1), "lease_minutes": _minutes(plan.lease_required_s),
        "groups_needed": plan.groups_needed, "inputs_checked": plan.inputs_checked, "notes": list(plan.notes),
    }  # fmt: skip


def _record_row(r: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"index": r.index, "id": r.id, "do": r.do, "class": r.cls.value, "reason": r.reason.value if r.reason else None,
                           "text": r.text}  # fmt: skip
    if r.skipped:
        row["skipped"] = r.skipped
    if r.final:
        row["final"] = True
    return row


def _first_line(runner: Runner) -> str:
    """``recipe/summary.json``'s first line, best effort (the run is over: a missing file only means no line)."""
    if runner.folder is None:
        return ""
    try:
        path = Path(runner.folder) / evidence.FOLDER / evidence.SUMMARY_JSON
        return str(json.loads(path.read_text(encoding="utf-8")).get("first_line", ""))
    except Exception:  # noqa: BLE001 - a missing summary is said by the verdict itself
        return ""


def build_recipe_tools(services: Callable[[], RecipeServices], *, open_probe: Callable[[Callable[[], bool]], None] | None = None) -> list[ToolSpec]:
    """The four recipe tools. ``services`` is called per use (it needs the registry, which exists only after ``assemble``).
    ``open_probe`` is handed ``() -> bool`` (a recipe run is open), once: the dispatcher's per-spec resolver for ``n3ds_recipe_next``
    and ``n3ds_recipe_end`` asks which slot holds the open run (MULTI-CONSOLE R2-N10)."""
    live: list[Runner] = []

    def runner_now() -> Runner | None:
        if live and live[0].state == "ended":
            live.clear()
        return live[0] if live else None

    if open_probe is not None:
        open_probe(lambda: runner_now() is not None)

    # ---------------------------------------------------------------------------------------------- check
    async def n3ds_recipe_check(recipe: str | None = None, inputs: dict[str, str] | None = None) -> ToolResult:
        """List the recipes found, or plan one without running it: its steps, every tool it will call, the guard questions it may
        ask, the timed windows, the worst-case time and the lease it needs. Sends nothing."""
        svc = services()
        if recipe is None:
            entries = svc.loader().listing()
            rows = [{"recipe": f"{e.app}/{e.name}" if e.app else "", "source": e.source, "status": e.status, "reason": e.reason,
                     "title": e.title, "revision": e.revision} for e in entries]  # fmt: skip
            return ok(f"{len(rows)} recipe file(s) seen", recipes=rows)
        try:
            loaded = load_recipe(svc, recipe)
            plan = plan_of(svc, loaded, inputs)
        except Refused as exc:
            return refused(exc.reason, exc.text)
        data = _plan_data(plan, loaded)
        text = f"{loaded.app}/{loaded.name} plans: {len(plan.steps)} step(s), lease {_minutes(plan.lease_required_s)} min"
        if {"n3ds_show_picture", "n3ds_play_sound"} & set(plan.tools_called):
            text += "\n" + STIMULI_NOTE
            data["notes"] = [*data["notes"], STIMULI_NOTE]
        return ok(text, **data)

    # ---------------------------------------------------------------------------------------------- start
    async def n3ds_recipe_start(session: GateSession, recipe: str, inputs: dict[str, str] | None = None, console: str | None = None) -> ToolResult:
        """Open a recipe run: plan it, pin the console, read the lease against the whole plan, take the machine lock and open the run
        folder. Sends nothing. Refused while another run is open, while a catch is live, or while the latch is set."""
        svc = services()
        watch = new_watch(svc.gate)  # first: a foreign call from here on is seen (PLAN 5.6)
        opened = False
        try:
            if runner_now() is not None:
                return refused(Reason.BUSY, "a recipe run is open; n3ds_recipe_end closes it")
            loaded = load_recipe(svc, recipe)
            plan = plan_of(svc, loaded, inputs)
            pin = svc.gate.console_id
            if console is not None and console != pin:
                return refused(Reason.BAD_ARGUMENT, f"console {console!r} is not a console this server drives")
            for item in plan.recipe.all_steps:
                if item.console is not None and item.console != pin:
                    return refused(Reason.RECIPE_CONSOLE, f"step {item.id!r} names console {item.console!r}; this run is pinned to {pin!r}")
            latched = svc.gate.latch_reason()
            if latched:
                return refused(Reason.LATCH_SET, f"the latch is set ({latched}); {words.UNLOCK}")
            await session.recheck(plan.lease_required_s)  # the lease against the whole plan (D6); raises Refused, nothing sent
            if runner_now() is not None:  # another start opened a run while this one waited
                return refused(Reason.BUSY, "a recipe run is open; n3ds_recipe_end closes it")
            try:
                holder = svc.gate.lock.acquire()  # no await from here to the run's open
            except OSError as exc:
                return refused(Reason.STATE_DIR_UNUSABLE, f"{type(exc).__name__}: {exc}")
            if holder is not None:
                return refused(Reason.LOCK_HELD, f"held by pid {holder.pid} in {holder.session_dir}")
            try:
                runner = start_recipe(svc, plan, loaded, dict(inputs or {}), run_id=secrets.token_hex(4), watch=watch)
            except RunnerRefused as exc:
                if exc.reason is Reason.INTERNAL:
                    return failed(Reason.INTERNAL, exc.text)
                return refused(exc.reason, exc.text)
            except RunRefused as exc:
                return refused(STORE_REASONS.get(exc.code, Reason.BAD_ARGUMENT), exc.text)
            except RecordError as exc:
                return failed(Reason.INTERNAL, str(exc))
            live[:] = [runner]
            opened = True
            data = _plan_data(plan, loaded)
            return ok(f"recipe run {runner.run_id} started on {pin}; call n3ds_recipe_next until done, then n3ds_recipe_end",
                      run_id=runner.run_id, console=pin, folder=str(runner.folder), **data)  # fmt: skip
        except Refused as exc:
            return refused(exc.reason, exc.text)
        finally:
            if not opened:
                watch.disarm()

    # ---------------------------------------------------------------------------------------------- next
    def next_budget(_args: Mapping[str, Any]) -> ToolBudget:
        runner = runner_now()
        if runner is None or runner.stop is not None or runner.cursor >= runner.plan.segments:
            return IDLE_NEXT_BUDGET
        plan = runner.plan
        return ToolBudget(plan.segment_budget_s(runner.cursor) + NEXT_SLACK_S, plan.finally_budget_s + 2.0)

    def next_precheck(_args: Mapping[str, Any]) -> None:
        if runner_now() is None:
            raise Refused(Reason.CONSOLE_REQUIRED, "no recipe run is open; start one with n3ds_recipe_start")

    async def n3ds_recipe_next(session: GateSession) -> ToolResult:
        """Run the next step of the open recipe run, or one whole timed window, and the finally when the run stops or the list ends.
        Call it until it says done, then call n3ds_recipe_end."""
        runner = runner_now()
        if runner is None:
            return refused(Reason.CONSOLE_REQUIRED, "no recipe run is open; start one with n3ds_recipe_start")
        if runner.stop is None and runner.cursor < runner.plan.segments:
            want = runner.plan.segment_budget_s(runner.cursor) + NEXT_SLACK_S
            if abs(want - session.budget.deadline_s) > 1e-6:
                return refused(Reason.INTERNAL, "the run moved to another segment while this call waited; call n3ds_recipe_next again")
        outcome = await runner.next(session)
        return _next_result(runner, outcome)

    # ---------------------------------------------------------------------------------------------- end
    async def n3ds_recipe_end(session: GateSession, note: str = "") -> ToolResult:
        """Close the open recipe run with its verdict (PASS, FAIL or UNPROVEN) and write its evidence. Refused while a call is running.
        Reports what is still on (a catch, an override) and the evidence folder."""
        runner = runner_now()
        if runner is None:
            return refused(Reason.CONSOLE_REQUIRED, "no recipe run is open; start one with n3ds_recipe_start")
        svc = services()
        try:
            outcome = await end_recipe(svc, runner, note=note)
        except RunnerRefused as exc:
            return refused(exc.reason, exc.text)  # the run stays as it was (BUSY)
        except (RunRefused, RecordError) as exc:
            live.clear()
            return failed(Reason.INTERNAL, f"the run's end could not be written: {exc}")
        finally:
            if runner.state == "ended":
                live.clear()
        left = list(outcome.notes)
        text = f"{outcome.verdict}: {outcome.reason}" if outcome.reason else outcome.verdict
        data: dict[str, Any] = {"verdict": outcome.verdict, "reason": outcome.reason, "notes": left, "folder": str(runner.folder),
                                "first_line": _first_line(runner)}  # fmt: skip
        overrides = runner.overrides_left()
        if overrides:
            data["overrides_left"] = list(overrides)
        return ok(text + (("; " + "; ".join(left)) if left else ""), **data)

    def _next_result(runner: Runner, outcome: NextOutcome) -> ToolResult:
        data: dict[str, Any] = {"run_id": runner.run_id, "cursor": runner.cursor, "done": outcome.done,
                                "records": [_record_row(r) for r in outcome.records]}  # fmt: skip
        text = outcome.text
        if outcome.stop is not None:
            data["stopped"] = outcome.stop.rule
            text += "; the run stopped (rule %d): call n3ds_recipe_end" % outcome.stop.rule
        elif outcome.done:
            data["verdict_pending"] = True
            text += "; the list is done: call n3ds_recipe_end"
        if outcome.cls is ResultClass.OK:
            return ok(text, **data)
        reason = outcome.reason or Reason.INTERNAL
        if outcome.cls is ResultClass.REFUSED:
            return ToolResult(ResultClass.REFUSED, reason, text, data)
        if outcome.cls is ResultClass.FAILED:
            return failed(reason, text, **data)
        return unknown(reason, text, **data)

    return [
        ToolSpec("n3ds_recipe_check", n3ds_recipe_check, Kind.LOCAL, n3ds_recipe_check.__doc__ or "", reasons=CHECK_REASONS),
        ToolSpec("n3ds_recipe_start", n3ds_recipe_start, Kind.SAFETY, n3ds_recipe_start.__doc__ or "", RECIPE_TOOL_BUDGET, reasons=START_REASONS),
        ToolSpec("n3ds_recipe_next", n3ds_recipe_next, Kind.CONSOLE, n3ds_recipe_next.__doc__ or "", next_budget, precheck=next_precheck,
                 reasons=NEXT_REASONS),  # fmt: skip
        ToolSpec("n3ds_recipe_end", n3ds_recipe_end, Kind.SAFETY, n3ds_recipe_end.__doc__ or "", RECIPE_TOOL_BUDGET, reasons=END_REASONS),
    ]
