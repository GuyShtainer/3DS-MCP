"""The recipe runner's real wiring (KIT-K7-3 Part A): one factory, ``start_recipe``, builds a ``Runner`` from the server's own parts.

``RecipeServices.from_wiring(wiring, gate, registry)`` gathers what the runner's hooks read; ``start_recipe(services, plan, loaded,
inputs, run_id=..., watch=...)`` pins the files, opens the run through ``start_run`` (the store with ``owner="recipe"``), writes
``recipe/header.json``, ``recipe/<name>.toml`` and ``recipe/recipe.sha256`` into the run folder, and returns the ``Runner`` with every hook
bound. Part B's tools call it; nothing here is a tool. Everything the hooks read is local state: no hook sends to the console.

The caller (the ``n3ds_recipe_start`` body) holds the machine lock, creates ``new_watch(gate)`` first thing and passes it in; ``start_recipe``
disarms it on any refusal. ``end_recipe`` is the matching ``Runner.end`` call with the store's ``end_run`` and ``pass_refusal`` and the live
in-flight count.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp import __version__
from threeds_mcp.calibration import FLAG_NAMES
from threeds_mcp.config import ConfigError, profiles_dir, read_console_config, state_dir
from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.manifests import default_recipes_dir
from threeds_mcp.netfix.api import NetStop
from threeds_mcp.recipes import evidence
from threeds_mcp.recipes.loader import LoadedRecipe, RecipeLoader
from threeds_mcp.recipes.plan import Plan, PlannedStep, plan as make_plan
from threeds_mcp.recipes.runner import (
    CatchState,
    EndOutcome,
    Pins,
    Runner,
    RunnerRefused,
    StateCheck,
    TaintWatch,
    Verdict,
    gate_executor,
    hash_file,
    start_run,
    store_hooks,
)
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.reset_to import ProfileError, load_profile
from threeds_mcp.run import evidence as run_evidence
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.run.results import ResultsContext
from threeds_mcp.screens.consent import guard_words
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.server.facade import Console, GuardFacade
from threeds_mcp.server.results import Reason

HEADER_FORMAT = 1
NOTE_CAP = 200
CATCH_LEFT_DISARM = "a DISARM is owed (the link-armed debugger is still on)"

# RecipeError.code -> the reason the tool answers with. ``ambiguous`` and ``unreadable`` have no member of their own in PLAN section 8:
# both are the recipe file's fault (two copies, or none readable), so the answer is RECIPE_INVALID with the loader's text.
_REASON_OF_CODE: Mapping[str, Reason] = {
    "invalid": Reason.RECIPE_INVALID,
    "mismatch": Reason.RECIPE_MISMATCH,
    "hidden": Reason.RECIPE_HIDDEN,
    "bad_argument": Reason.BAD_ARGUMENT,
    "flag_off": Reason.FLAG_OFF,
    "ambiguous": Reason.RECIPE_INVALID,
    "unreadable": Reason.RECIPE_INVALID,
}


def reason_for(error: RecipeError) -> Reason:
    """The ``Reason`` a ``RecipeError`` answers with. An unknown code fails closed as RECIPE_INVALID."""
    return _REASON_OF_CODE.get(error.code, Reason.RECIPE_INVALID)


def recipe_loader(calibration: Any, *, state: Path | None = None) -> RecipeLoader:
    """A loader over the live sources (K7-1 ruling): the repo's recipes, the state dir, ``console.toml``'s ``recipe_dirs``, and the
    calibration's ``log_read_running`` flag handed to ``parse_recipe`` (the held-log order is then reported, not enforced). Built per use,
    so a calibration that changed after the wiring (the server turns it inert at start) is read as it is now."""
    try:
        dirs = read_console_config().recipe_dirs
    except ConfigError:
        dirs = ()
    return RecipeLoader(default_recipes_dir(), state or state_dir(), dirs, log_read_running=bool(calibration.flag("log_read_running")))


def new_watch(gate: Any) -> TaintWatch:
    """The taint watch of one run, armed on the gate's observers. The ``n3ds_recipe_start`` body calls it at its very top (review 2 M2)."""
    watch = TaintWatch(generation=lambda: gate.lock.generation, faults=lambda: gate.observer_faults)
    watch.arm(gate.add_observer)
    return watch


# ---------------------------------------------------------------------------------------------- the hooks
def local_state_check(gate: Any) -> StateCheck:
    """``state_check``: before an act or irreversible step, a set latch refuses it (LATCH_SET). Local state only."""

    def check() -> tuple[Reason, str] | None:
        latched = gate.latch_reason()
        return (Reason.LATCH_SET, f"the latch is set ({latched}); no input step goes ahead") if latched else None

    return check


def make_asker(guard: GuardFacade) -> Callable[[str, float], Any]:
    """``ask``: the guard's confirm for a step's question, with the step's own timeout (X7); ``(yes, why not)``."""

    async def ask(question: str, timeout_s: float) -> tuple[bool, str]:
        answer = await guard.confirm(question, "n3ds_recipe_next", timeout_s=timeout_s)
        return answer.yes, guard_words(answer.reason)

    return ask


def catch_live_of(client: Any) -> Callable[[], CatchState]:
    """``catch_live`` (rule 15, sync, local): ``catch_guard``'s answer as ``none`` / ``running`` / ``stopped``."""

    def live() -> CatchState:
        held = catch_guard(client) if client is not None else None
        if held is None:
            return "none"
        return "stopped" if held.reason is Reason.CATCH_STOPPED else "running"

    return live


def touch_catch_of(client: Any) -> Callable[[], bool]:
    """``touch_catch`` (K23, rev2 B1): the client's catch session ``touch()`` (a live, running catch only; an ended or lost one is never revived)."""

    def touch() -> bool:
        held = getattr(client, "catch_session", None) if client is not None else None
        return bool(held.touch()) if held is not None else False

    return touch


def left_on_of(effects: EffectLedger | None, arming: Any, console_id: str) -> Callable[[], list[str]]:
    """``left_on``: the ledger's live effects (breakpoints) and, while the launch arming owes a DISARM, a line saying so."""

    def left() -> list[str]:
        found = list(effects.left_on(console_id)) if effects is not None else []
        if arming is not None and arming.left_on:
            found.append(CATCH_LEFT_DISARM)
        return found

    return left


def finally_check_of(services: RecipeServices, plan: Plan, loaded: LoadedRecipe, inputs: Mapping[str, str]) -> Callable[[PlannedStep], str | None]:
    """``finally_check`` (PLAN 4.7): after the manifest changed, plan the recipe again against the manifest as it is now. A finally step
    the new plan refuses is skipped with the refusal's text; an error that names another step does not stop this one. Local only."""
    console, registry = services.console, services.registry

    def check(item: PlannedStep) -> str | None:
        manifest = console.manifests.get(plan.manifest_name)
        if manifest is None:
            return "the manifest is no longer accepted"
        specs = {s.name: s for s in registry.active()}
        try:
            make_plan(loaded.recipe, manifest, specs, set(specs), registry.validate_args, console.calibration.flag, inputs,
                      digest=console.manifests.digest(plan.manifest_name) or "",
                      widening_digest=console.manifests.widening_digest(plan.manifest_name) or "", parameters=registry.parameters)  # fmt: skip
        except RecipeError as exc:
            named = re.match(r"step '([^']*)'", exc.text)
            return None if named and named.group(1) != item.step.id else exc.text
        return None

    return check


# ---------------------------------------------------------------------------------------------- pins
def template_sha256(directory: Path, name: str) -> str | None:
    """SHA-256 over a template's PNG and its JSON (both are read at the step), or None when either is missing or unreadable."""
    try:
        png, meta = TemplateStore(directory)._paths(name)  # noqa: SLF001 - the store's one rule for a template's two files
    except ValueError:
        return None
    first, second = hash_file(str(png)), hash_file(str(meta))
    if first is None or second is None:
        return None
    return evidence.sha256_hex(f"{first[0]}:{second[0]}".encode())


PIN_CAP = 1 << 30  # ``hash_file``'s own default cap


def _unpinnable(what: str, path: str) -> str:
    """The refusal text for a file ``hash_file`` returned nothing for: over the cap, or really unreadable."""
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = 0
    if size > PIN_CAP:
        return f"{what} is over the cap ({PIN_CAP >> 20} MiB) for pinning"
    return f"{what} cannot be read to pin it"


def _reset_paths(profile: str, directory: Path) -> tuple[str, ...]:
    """The files a reset step depends on: its profile file, then the ``cia`` the profile names. Empty when the profile cannot be loaded."""
    try:
        prof = load_profile(profile, directory)
    except ProfileError:
        return ()
    return (str(directory / f"{profile}.toml"), *((prof.cia,) if prof.cia is not None else ()))


def make_pins(plan: Plan, templates: Callable[[], Path], profiles: Callable[[], Path]) -> Pins:
    """PLAN 4.4: pin every ``.cia`` an install step names (sha256 and sha1), every template an expect_screen step names, every ``.3dsx``
    a threedsx step sends and, per reset step, the profile file and the ``cia`` it names, now. A file that cannot be read is
    RECIPE_MISMATCH (nothing opened); a reset profile that cannot be read (or is a symlink) stops the start with its own words; the step's precondition still fails closed on an unpinned one.
    ``cia_now`` and ``template_now`` re-hash a file at the step; ``step_paths`` says which paths each step pinned."""
    cia: dict[str, tuple[str, str]] = {}
    names: set[str] = set()
    step_paths: dict[int, tuple[str, ...]] = {}
    for planned in plan.steps:
        if planned.step.do == "reset":
            paths = _reset_paths(str(planned.step.params.get("profile", "")), profiles())
            pinned = {path: hashed for path in paths if (hashed := hash_file(path)) is not None}
            if not paths or len(pinned) != len(paths):  # a profile that cannot be loaded or hashed (a link is never read) stops the start
                raise RunnerRefused(Reason.RECIPE_MISMATCH, f"the reset profile of step {planned.step.id!r} cannot be read to pin it (a symlinked profile is refused)")
            cia.update(pinned)
            step_paths[planned.step.index] = paths
        elif planned.step.do == "threedsx":
            for call in planned.calls:
                path = str(call.args.get("local_file", ""))
                hashed = hash_file(path)
                if hashed is None:
                    raise RunnerRefused(Reason.RECIPE_MISMATCH, _unpinnable(f"the .3dsx of step {planned.step.id!r}", path))
                cia[path] = hashed
                step_paths[planned.step.index] = (path,)
        elif planned.step.do == "install":
            for call in planned.calls:
                path = str(call.args.get("path", ""))
                hashed = hash_file(path)
                if hashed is None:
                    raise RunnerRefused(Reason.RECIPE_MISMATCH, _unpinnable(f"the CIA of step {planned.step.id!r}", path))
                cia[path] = hashed
        elif planned.step.do == "expect_screen":
            names.add(str(planned.step.params.get("template", "")))
    shown: dict[str, str] = {}
    for name in sorted(names):
        digest = template_sha256(templates(), name)
        if digest is None:
            raise RunnerRefused(Reason.RECIPE_MISMATCH, f"template {name!r} cannot be read to pin it")
        shown[name] = digest

    def cia_now(path: str) -> str | None:
        hashed = hash_file(path)
        return hashed[0] if hashed is not None else None

    return Pins(cia, shown, cia_now, lambda name: template_sha256(templates(), name), step_paths)


# ---------------------------------------------------------------------------------------------- services
@dataclass
class RecipeServices:
    """What the runner's hooks read, taken from the server's own parts. ``emulator`` is False: this server drives a console."""

    console: Console
    gate: Any
    registry: Any
    effects: EffectLedger | None
    arming: Any
    client: Any
    overrides_left: Callable[[], list[str]]
    templates: Callable[[], Path]
    emulator: bool = False
    profiles: Callable[[], Path] = field(default_factory=lambda: profiles_dir)  # the reset profiles folder
    net_stop: Callable[[str], NetStop | None] = field(default_factory=lambda: lambda _reason: None)  # ``Wiring.net_stop``

    @classmethod
    def from_wiring(cls, wiring: Any, gate: Any, registry: Any, *, templates: Callable[[], Path] | None = None) -> RecipeServices:
        return cls(wiring.console, gate, registry, wiring.effects, wiring.arming, wiring.client,
                   wiring.overrides_left if wiring.overrides_left is not None else (lambda: []),
                   templates or (lambda: state_dir() / "templates"), profiles=profiles_dir, net_stop=wiring.net_stop)  # fmt: skip

    def loader(self) -> RecipeLoader:
        return recipe_loader(self.console.calibration)


def _header(services: RecipeServices, plan: Plan, loaded: LoadedRecipe, inputs: Mapping[str, str], pins: Pins, wall: float, mono: float) -> dict[str, Any]:
    """PLAN 5.10 ``recipe/header.json``. Inputs go through the redaction; no console address, path or secret is written."""
    gate, cal = services.gate, services.console.calibration
    return {
        "format": HEADER_FORMAT, "recipe": f"{loaded.app}/{loaded.name}", "revision": loaded.recipe.revision, "source": loaded.source,
        "recipe_sha256": loaded.sha256, "manifest": plan.manifest_name, "digest": plan.digest, "widening_digest": plan.widening_digest,
        "title_id": loaded.recipe.title_id, "inputs": evidence.clean(dict(inputs)),
        "pins": {"cia": {path: {"sha256": sha, "sha1": s1} for path, (sha, s1) in pins.cia.items()}, "templates": dict(pins.templates)},
        "server_version": __version__, "tool_group": str(getattr(services.registry.selection, "group", "") or ""),
        "flags": {name: bool(cal.flag(name)) for name in FLAG_NAMES}, "calibration_digest": cal.digest,
        "plan": [{"index": p.step.index, "id": p.step.id, "do": p.step.do, "final": p.step.final, "segment": p.segment,
                  "budget_s": p.budget_s, "calls": [c.tool for c in p.calls]} for p in plan.steps],
        "plan_total_budget_s": plan.total_budget_s, "tools": list(plan.tools_called),
        "guard_questions": [p.guard_question for p in plan.steps if p.guard_question],
        "console_id": gate.console_id, "lock_generation": gate.lock.generation, "wall_start": wall, "monotonic_start": mono,
    }  # fmt: skip


def write_start_evidence(folder: Path, header: Mapping[str, Any], loaded: LoadedRecipe) -> None:
    """The recipe's three start files in the run folder, each through the run folder's private-write path."""
    for name, data in ((evidence.HEADER, evidence.json_bytes(evidence.clean(header))),
                       (f"{loaded.name}.toml", loaded.data),
                       (evidence.RECIPE_SHA, f"{loaded.sha256}  {loaded.name}.toml\n".encode())):  # fmt: skip
        run_evidence.write_evidence(run_evidence.evidence_path(folder, evidence.FOLDER, name), data)


# ---------------------------------------------------------------------------------------------- the factory
def start_recipe(
    services: RecipeServices,
    plan: Plan,
    loaded: LoadedRecipe,
    inputs: Mapping[str, str],
    *,
    run_id: str,
    watch: TaintWatch,
    in_flight: int | None = None,
    wall: Callable[[], float] = time.time,
    clock: Callable[[], float] = time.monotonic,
) -> Runner:
    """Pin, open the run, write the start evidence, return the ``Runner`` with every hook bound. Raises ``RunnerRefused`` (watch disarmed,
    nothing opened, except a failed evidence write after the open, which ends the run UNPROVEN first).

    ``watch`` is ``new_watch(gate)``; the caller armed it at the top of its body and holds the machine lock. ``in_flight`` is the number of
    other calls running (default ``gate.in_flight``)."""
    gate, console = services.gate, services.console
    try:
        pins = make_pins(plan, services.templates, services.profiles)
    except BaseException:
        watch.disarm()
        raise
    hooks = store_hooks(console.run, f"recipe-{loaded.app}-{loaded.name}", gate.latch_reason)
    opened: list[Any] = []

    def open_run() -> object:
        opened.append(hooks.open_run())  # first: a refused open (BUSY) must not have wiped the live run's ledger
        if services.effects is not None:
            services.effects.clear_run(gate.console_id)  # X11 b: nothing earlier in the server's life counts toward this run
        return opened[0]

    holder: list[Runner] = []

    async def catch_state() -> CatchState:
        live = catch_live_of(services.client)()
        if live != "none":
            return live
        return "running" if holder and holder[0].catch_sent else "none"

    manifest = console.manifests.get(plan.manifest_name)
    began = clock()
    build = loaded.recipe.build
    runner = start_run(
        plan, run_id=run_id, executor=gate_executor(gate, {s.name: s for s in services.registry.active()}), taint=watch,
        in_flight=gate.in_flight if in_flight is None else in_flight, open_run=open_run, catch_live=catch_live_of(services.client),
        digest_now=lambda: console.manifests.digest(plan.manifest_name) or "",
        catch_state=catch_state, left_on=left_on_of(services.effects, services.arming, gate.console_id),
        overrides_left=services.overrides_left, state_check=local_state_check(gate), touch_catch=touch_catch_of(services.client),
        ledger_tags=lambda: services.effects.tags(gate.console_id) if services.effects is not None else [],
        emulator=services.emulator, ask=make_asker(console.guard), console_id=gate.console_id,
        process_name=manifest.process_name if manifest is not None else None, wall=wall, clock=clock, pins=pins,
        meta={"recipe": f"{loaded.app}/{loaded.name}", "revision": loaded.recipe.revision, "recipe_sha256": loaded.sha256},
        integrity=console.run.integrity, results_context=lambda: ResultsContext(route="recipe", elapsed_s=round(clock() - began, 3)),
        finally_check=finally_check_of(services, plan, loaded, inputs), build_input=inputs.get(build.input) if build.input else None,
    )  # fmt: skip
    holder.append(runner)
    try:
        info = opened[0]
        runner.folder = Path(info.folder)
        write_start_evidence(runner.folder, _header(services, plan, loaded, inputs, pins, wall(), clock()), loaded)
    except BaseException as exc:
        watch.disarm()
        try:
            hooks.end_run("UNPROVEN", "the recipe's start evidence could not be written")
        except Exception:  # noqa: BLE001 - the run is left for the store's own restart rule; the refusal below still says why
            pass
        raise RunnerRefused(Reason.INTERNAL, f"the recipe's start evidence could not be written ({type(exc).__name__})") from exc
    return runner


async def end_recipe(services: RecipeServices, runner: Runner, note: str = "", *, in_flight: Callable[[], int] | None = None) -> EndOutcome:
    """``Runner.end`` with the store's ``end_run`` and ``pass_refusal`` and the gate's live in-flight count (a callable: the runner reads it
    again after its last ``await``). ``in_flight`` overrides it, as ``start_recipe``'s does: a caller that runs the end inside its own
    counted console call passes ``lambda: 0``."""
    gate = services.gate
    hooks = store_hooks(services.console.run, runner.plan.recipe.name, gate.latch_reason)
    said = " ".join(note.split())[:NOTE_CAP]  # the agent's own words: one line, capped

    def end_run(verdict: Verdict, text: str) -> object:
        return hooks.end_run(verdict, f"{text} [note: {said}]" if said else text)

    outcome = await runner.end(in_flight=in_flight if in_flight is not None else (lambda: gate.in_flight), end_run=end_run, pass_refusal=hooks.pass_refusal,
                               net_stop=services.net_stop("recipe end"))
    # A start that overlapped this end may have brought the fixture up after the stop. Only with no run left: an end refused
    # as busy leaves the recipe running, and its fixture with it.
    if services.console.run.current() is None:
        late = services.net_stop("recipe end")
        if late is not None:
            await late()
    return outcome


__all__ = ["RecipeServices", "Verdict", "end_recipe", "left_on_of", "local_state_check", "make_asker", "make_pins", "new_watch", "reason_for",
           "recipe_loader", "start_recipe", "write_start_evidence"]
