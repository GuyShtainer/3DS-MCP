"""Emulator mode of ``3ds-mcp run`` (B4 plan section 2.2): the chosen recipes, one after another, on the headless emulator.

No guard hello, no machine lock, no fence and no console socket: only the Mac's heavy lock (``heavy_lock``) is taken, once
for the batch. Everything a recipe cannot do on the emulator is skipped by ``run_emulator``, so a skipped step gives UNPROVEN,
never PASS. ``EmulatorUnavailable`` (M-5) is not a failure of the recipe: the factory is probed first, and any step record
with reason ``emulator_unavailable`` makes the outcome NOT_RUN (cause ``emulator``) and stops the batch, whatever the run's own
verdict says.

Nothing here prints or logs; an outcome carries the run's ``reason`` text for the caller to scrub (``Scrub.outcome``).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable, EmuRun, Harness, HarnessFactory, emu_host, run_emulator
from threeds_mcp.recipes.backend_emu_batch import BatchHarness, run_emulator_batch
from threeds_mcp.recipes.emu_bind import EmuBuild
from threeds_mcp.recipes.emu_tool import process_busy
from threeds_mcp.recipes.plan import Plan
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.exitcode import stop_after
from threeds_mcp.runcli.select import Selected, own_inputs
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult

LOCK_NAME = "3ds-mcp run"
BUILD_CHARS = 12
FOLDER_TRIES = 1000

Resolve = Callable[[str, Mapping[str, str]], "Plan | ToolResult"]


def make_folder(root: Path, clock: Callable[[], float]) -> Path:
    """Create ``<root>/emu-<ms stamp>`` (mode 0700), retrying with ``-2``, ``-3`` ... when the name is taken (m-11)."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = int(clock() * 1000)
    for attempt in range(1, FOLDER_TRIES):
        folder = root / (f"emu-{stamp}" if attempt == 1 else f"emu-{stamp}-{attempt}")
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return folder
    raise OSError("no free emulator run folder name")


def _not_run(item: Selected, cause: str, *, reason: str = "", step: int = -1, build: str = "", run: str = "") -> Outcome:
    return Outcome(f"{item.entry.app}/{item.entry.name}", item.label, item.entry.source, Verdict.NOT_RUN, reason=reason, step=step,
                   cause=cause, build=build, run_private=run, run_public=run if item.entry.source == "repo" else "")  # fmt: skip


def _judged(item: Selected, run: EmuRun, folder: Path, local_n: int, build: str, seconds: float, unaccepted: bool = False) -> Outcome:
    """The outcome of a run that reached its end. An ``emulator_unavailable`` step record outranks the run's verdict (M-5)."""
    unknown = next((r for r in run.records if r.cls is ResultClass.UNKNOWN), None)  # M1: a step that cannot tell is never a skip
    key, repo = f"{item.entry.app}/{item.entry.name}", item.entry.source == "repo"
    public = folder.name if repo else f"local-run-{local_n}"
    bad = unknown or next((r for r in run.records if r.cls is not ResultClass.OK and not r.skipped), None)
    verdict = Verdict.UNKNOWN if unknown is not None else Verdict(run.verdict)
    gone = next((r for r in run.records if r.reason is Reason.EMULATOR_UNAVAILABLE), None)
    if gone is not None and unknown is None:  # an UNKNOWN step outranks everything (M1)
        return Outcome(key, item.label, item.entry.source, Verdict.NOT_RUN, reason=Reason.EMULATOR_UNAVAILABLE.value, step=gone.index,
                       cause="emulator", seconds=seconds, run_public=public, run_private=folder.name, build=build, skipped=run.skipped, unaccepted=unaccepted)  # fmt: skip
    code = bad.reason.value if bad is not None and bad.reason is not None else ""  # a Reason code, never the harness's own text
    return Outcome(key, item.label, item.entry.source, verdict, reason=code, step=-1 if bad is None else bad.index,
                   seconds=seconds, run_public=public, run_private=folder.name, build=build, skipped=run.skipped, unaccepted=unaccepted)  # fmt: skip


async def _run_one(plan: Plan, folder: Path, probe: Harness, factory: HarnessFactory, host: str, args: Mapping[str, str],
                   recipe: str, build_id: str) -> EmuRun:
    """One recipe on the emulator, the probe being its first harness. Whatever instance is left is closed."""
    used: list[Harness] = [probe]

    def open_harness() -> Harness:
        return used.pop() if used else factory(host, recipe, args)

    max_run_s = float(plan.recipe.max_run_s)
    try:
        if isinstance(probe, BatchHarness):  # the PC route: two passes and one wrapper call
            return await run_emulator_batch(plan, folder, open_harness, run_id=folder.name, build_id=build_id, max_run_s=max_run_s)
        return await run_emulator(plan, folder, open_harness, run_id=folder.name, build_id=build_id, max_run_s=max_run_s, audio=False)
    finally:
        with anyio.CancelScope(shield=True):
            for left in used:
                await anyio.to_thread.run_sync(left.close)


async def _batch(selected: Sequence[Selected], plans: Sequence[Plan], inputs: Mapping[str, str], root: Path, build_id: str,
                 host: str, factory: HarnessFactory, stop_on_fail: bool, clock: Callable[[], float],
                 monotonic: Callable[[], float], outcomes: list[Outcome], unaccepted: Callable[[str], bool]) -> list[Outcome]:  # fmt: skip
    local_n = 0
    stopped = ""
    for item, plan, own in zip(selected, plans, own_inputs(selected, inputs), strict=True):
        if stopped:
            outcomes.append(_not_run(item, stopped, build=build_id))
            continue
        recipe = f"{item.entry.app}/{item.entry.name}"
        try:  # the factory is probed first (the batch route boots nothing at this call)
            probe = await anyio.to_thread.run_sync(factory, host, recipe, own)
        except EmulatorUnavailable:
            outcomes.append(_not_run(item, "emulator", reason=Reason.EMULATOR_UNAVAILABLE.value, build=build_id))
            stopped = "emulator"
            continue
        try:
            folder = make_folder(root, clock)
        except OSError:  # m7: a runs folder that cannot be written is "not run, infrastructure" (exit 4), not a bug
            with anyio.CancelScope(shield=True):  # m-a: the probe's emulator instance is released, not leaked
                await anyio.to_thread.run_sync(probe.close)
            outcomes.append(_not_run(item, "output", reason="", build=build_id))
            stopped = "output"
            continue
        local_n += item.entry.source != "repo"
        began = monotonic()
        run = await _run_one(plan, folder, probe, factory, host, own, recipe, build_id)
        outcome = _judged(item, run, folder, local_n, build_id, monotonic() - began, unaccepted(plan.manifest_name))
        outcomes.append(outcome)
        if outcome.cause == "emulator":
            stopped = "emulator"  # even with --allow-unproven: the batch is over
        elif stop_after(outcome.verdict, stop_on_fail=stop_on_fail):
            stopped = "stopped"
    return outcomes


def _default_seams(selected: Sequence[Selected], root: Path, environ: Mapping[str, str]) -> tuple[Resolve, HarnessFactory, Callable[[str], bool]]:  # fmt: skip
    """The real planner (scratch catalog; a manifest nobody accepted counts here), the real harness factory, and whether an app's
    manifest is such a one. Built only when no seam is given."""
    from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir  # noqa: PLC0415
    from threeds_mcp.recipes.loader import RecipeLoader  # noqa: PLC0415
    from threeds_mcp.runcli.emuplan import CliEmuBinding, EmulatorManifests  # noqa: PLC0415

    state = state_dir()
    loader = RecipeLoader(default_recipes_dir(), state)
    manifests = EmulatorManifests(ManifestRegistry(state, recipes_dir=default_recipes_dir()))
    binding = CliEmuBinding(manifests=manifests, loader=lambda: loader,
                            runs_root=lambda: root, environ=environ, noise=lambda: None, workdir=lambda: root / "_jobs")  # fmt: skip
    return binding.resolve, binding.harness_factory(environ), manifests.unaccepted


def run_emulator_cli(
    selected: Sequence[Selected],
    inputs: Mapping[str, str],
    root: Path,
    build: EmuBuild | None,
    environ: Mapping[str, str],
    *,
    stop_on_fail: bool = False,
    resolve: Resolve | None = None,
    factory: HarnessFactory | None = None,
    lock_dir: Path | None = None,
    busy: Callable[[], str | None] = process_busy,
    partial: list[Outcome] | None = None,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[Outcome]:
    """Run ``selected`` on the emulator, one outcome per recipe in order. Call it from plain (non-async) code.

    Nothing is refused by raising: a recipe that cannot be planned, a missing or unusable build, a busy Mac and an emulator
    that is gone all give NOT_RUN outcomes (``cause`` ``plan``, ``build``, ``host``, ``busy``, ``emulator``; ``stopped`` for
    the recipes after a stop), so the caller maps them to an exit code. When any recipe cannot be planned nothing runs.
    ``partial``, when given, is the list each finished recipe's outcome is appended to as it ends, so a caller that is
    interrupted still knows what finished (m1). ``resolve`` and ``factory`` default to the real planner and factory (the seams of the tests); ``build`` is the emulator
    build ``read_build`` returned (None: not named or not readable). Any other exception is a bug and propagates, after the
    emulator instance and the heavy lock are released."""
    build_id = (build.sha if build is not None else "")[:BUILD_CHARS]

    def all_not_run(cause: str, reason: str = "") -> list[Outcome]:
        return [_not_run(item, cause, reason=reason, build=build_id) for item in selected]

    if build is None:
        return all_not_run("build")
    try:
        host = emu_host(environ)
    except ValueError:
        return all_not_run("host")
    unaccepted: Callable[[str], bool] = lambda _app: False
    if resolve is None or factory is None:
        real_resolve, real_factory, real_unaccepted = _default_seams(selected, root, environ)
        unaccepted = real_unaccepted if resolve is None else unaccepted
        resolve, factory = resolve or real_resolve, factory or real_factory
    plans: list[Plan] = []
    refusals: dict[str, str] = {}
    for item, own in zip(selected, own_inputs(selected, inputs), strict=True):
        key = f"{item.entry.app}/{item.entry.name}"
        planned = resolve(key, own)
        if isinstance(planned, ToolResult):
            refusals[key] = planned.reason.value if planned.reason else ""
        else:
            plans.append(planned)
    if refusals:  # nothing runs when any recipe cannot be planned
        return [_not_run(i, "plan", reason=refusals.get(f"{i.entry.app}/{i.entry.name}", ""), build=build_id) for i in selected]
    try:
        with heavy_lock(lock_dir if lock_dir is not None else state_dir(), LOCK_NAME, also_busy=busy):
            return anyio.run(_batch, selected, plans, inputs, root, build_id, host, factory, stop_on_fail, clock, monotonic,
                             partial if partial is not None else [], unaccepted)
    except Refused as exc:
        return all_not_run("busy", exc.reason.value)


__all__ = ["LOCK_NAME", "make_folder", "run_emulator_cli"]
