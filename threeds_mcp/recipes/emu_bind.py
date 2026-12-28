"""K13-BIND Part B: the seams of ``n3ds_emu_vs_hw`` bound to the K7-3 recipe tools and the server's own parts (ruling 9 of KIT-K13-ASBUILT).

``EmuBinding`` holds one late-bound ``services`` callable (``RecipeServices`` exists only after ``assemble``) and hands ``build_emu_tools``:

* ``resolve``: the recipe's plan, or the K7-3 refusal that says why there is none;
* ``hardware``: the console half. It starts a recipe run with ``start_recipe``, drives it with ``Runner.next(parent=session)`` (the
  session is the ``n3ds_emu_vs_hw`` call's own, so the machine lock and the mutex are the tool's), ends it with ``end_recipe`` and
  returns OK with ``run`` (the run folder's name under the same ``runs_root``) and ``shot_steps`` (shot file to step id);
* ``harness_factory``: ``batch_factory`` over the emulator build file, with the recipe's ``script`` step as the SD seed;
* ``ring_where``: the ring's address, from the SAME build the factory used for its ``app`` (N6: the build is pinned at the factory call);
* ``hardware_ring``: the console run's ``probe/frames.jsonl``, read back into a ``RingDump``;
* ``calibrated_noise``: the calibration's ``shot_noise``.

The emulator build is one JSON file named by ``$MCP_EMU_BUILD``: ``{"app": "<.3dsx path>", "ring": "0x...", "counters": "0x..."}``; the
addresses are the ELF symbols ``mcpprobe_frame_ring`` and the counters block of the SAME build as ``app`` (they are absent when the
build has no ring).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.appprobe.request import RING_MAX_LAST
from threeds_mcp.appprobe.ring import FrameEntry, RingDump
from threeds_mcp.guardapp import words
from threeds_mcp.recipes import emu_seed
from threeds_mcp.recipes.backend_emu import HarnessFactory
from threeds_mcp.recipes.backend_emu_batch import batch_factory
from threeds_mcp.recipes.emu_states import states_root
from threeds_mcp.recipes.emu_tool import HIDDEN, Seams
from threeds_mcp.recipes.plan import Plan
from threeds_mcp.recipes.ring_compare import RingWhere
from threeds_mcp.recipes.runner import RunnerRefused
from threeds_mcp.recipes.session import RecipeServices, end_recipe, new_watch, start_recipe
from threeds_mcp.recipes.tools import STORE_REASONS, load_recipe, plan_of
from threeds_mcp.run.transcript import RecordError, RunRefused
from threeds_mcp.server.gate import GateSession, StepTag
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused

BUILD_ENV = "MCP_EMU_BUILD"
SHOT_DO = frozenset({"screenshot", "wait_change", "expect_screen", "hang"})  # the steps that can write a shot into the run folder
RING_TOOL = "n3ds_probe_ring"


@dataclass(frozen=True)
class EmuBuild:
    """One emulator build: the app the emulator runs and where the same build keeps its frame ring."""

    app: Path
    where: RingWhere | None
    sha: str = ""  # N-4: the app's content when the build was read ("" when the file is not readable)


def app_sha(app: Path) -> str:
    try:
        return hashlib.sha256(app.read_bytes()).hexdigest()
    except OSError:
        return ""


def read_build(environ: Mapping[str, str]) -> EmuBuild | None:
    """The build file's content, or ``None`` when none is named, readable and well formed."""
    named = environ.get(BUILD_ENV)
    if not named:
        return None
    try:
        doc = json.loads(Path(named).read_text(encoding="utf-8"))
        app = Path(str(doc["app"]))
        where = RingWhere(int(str(doc["ring"]), 0), int(str(doc["counters"]), 0)) if "ring" in doc and "counters" in doc else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return EmuBuild(app, where, app_sha(app))


def read_console_ring(folder: Path) -> RingDump | None:
    """The console run's frame ring as saved by ``n3ds_probe_ring`` (``probe/frames.jsonl``); ``None`` when the run saved none."""
    path = folder / "probe" / "frames.jsonl"
    try:
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        entries = [FrameEntry(int(r["frame"]), int(r["tick_delta"]), int(r["script_frame"]), int(r["slot_mask"]), int(r["gpu_mask"]),
                              tuple(int(h) for h in r["hashes"])) for r in rows]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return RingDump("frames", len(entries), 0, 0, max(len(entries), 1), 0, 0, 0, 0, 0, 0, entries)


def shots_of(records: Sequence[Any], new_files: set[str]) -> dict[str, str]:
    """Shot file name to the id of the step that wrote it (S4). A step names its own files in ``data["paths"]``; a new file no step
    named is the last shot-writing step's (a ``hang`` or a ``wait_change`` that saved without saying so)."""
    out: dict[str, str] = {}
    for rec in records:
        paths = rec.data.get("paths") if isinstance(rec.data, Mapping) else None
        if isinstance(paths, Mapping):
            for value in paths.values():
                out[Path(str(value)).name] = rec.id
    writers = [r.id for r in records if r.do in SHOT_DO]
    for name in sorted(new_files - out.keys()):
        if writers:
            out[name] = writers[-1]
    return {name: out[name] for name in sorted(out)}


def audio_files_of(records: Sequence[Any]) -> dict[str, str]:
    """Step id to the clip file name an ``audio`` step left (its reply's ``file``), so the audio compare pairs a clip with its step."""
    out: dict[str, str] = {}
    for rec in records:
        name = rec.data.get("file") if isinstance(rec.data, Mapping) and rec.do == "audio" else None
        if isinstance(name, str) and name:
            out[rec.id] = name
    return out


HARNESS_ONLY_ARGS = frozenset({"audio", "plant", "emu_start"})  # emulator-side switches in the factory args: not recipe inputs


class EmuBinding:
    """The bound seams. ``bind(services)`` is called once ``RecipeServices`` can be made; until then ``seams()`` answers REFUSED
    ``recipe_hidden`` through the tool's own default."""

    def __init__(self, *, runs_root: Callable[[], Path], environ: Mapping[str, str], noise: Callable[[], float | None],
                 workdir: Callable[[], Path]) -> None:
        self._runs_root, self._environ, self._noise, self._workdir = runs_root, environ, noise, workdir
        self._services: Callable[[], RecipeServices] | None = None
        self._pinned: EmuBuild | None = None
        self.outer_calls = 0  # >0 while the console half writes its end line: the tool's own counted call (``Wiring.in_flight`` subtracts it)

    def bind(self, services: Callable[[], RecipeServices]) -> None:
        self._services = services

    # ---- the seams
    def seams(self) -> Seams:
        return Seams(self.resolve, self.hardware)

    def resolve(self, recipe: str, inputs: Mapping[str, str]) -> Plan | ToolResult:
        if self._services is None:
            return HIDDEN.resolve(recipe, inputs)
        svc = self._services()
        try:
            return plan_of(svc, load_recipe(svc, recipe), inputs)
        except Refused as exc:
            return refused(exc.reason, exc.text)

    async def hardware(self, session: GateSession, recipe: str, inputs: Mapping[str, str]) -> ToolResult:
        if self._services is None:
            return await HIDDEN.hardware(session, recipe, inputs)
        svc = self._services()
        watch = new_watch(svc.gate)
        opened = False
        try:
            loaded = load_recipe(svc, recipe)
            plan = plan_of(svc, loaded, inputs)
            pin = svc.gate.console_id
            for item in plan.recipe.all_steps:
                if item.console is not None and item.console != pin:
                    return refused(Reason.RECIPE_CONSOLE, f"step {item.id!r} names console {item.console!r}; this run is pinned to {pin!r}")
            latched = svc.gate.latch_reason()
            if latched:
                return refused(Reason.LATCH_SET, f"the latch is set ({latched}); {words.UNLOCK}")
            await session.recheck(plan.lease_required_s)
            runner = start_recipe(svc, plan, loaded, dict(inputs), run_id=secrets.token_hex(4), watch=watch, in_flight=0)
            opened = True
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except RunnerRefused as exc:
            return failed(Reason.INTERNAL, exc.text) if exc.reason is Reason.INTERNAL else refused(exc.reason, exc.text)
        except RunRefused as exc:
            return refused(STORE_REASONS.get(exc.code, Reason.BAD_ARGUMENT), exc.text)
        except RecordError as exc:
            return failed(Reason.INTERNAL, str(exc))
        finally:
            if not opened:
                watch.disarm()
        shot_steps: dict[str, str] = {}
        audio_steps: dict[str, str] = {}  # K13b N2: the id of each audio step to the clip file it left
        stopped: ToolResult | None = None
        ring_note = ""
        try:
            while runner.stop is None and runner.cursor < runner.plan.segments:
                before = {p.name for p in runner.folder.glob("shot-*.png")}
                outcome = await runner.next(session)
                shot_steps.update(shots_of(outcome.records, {p.name for p in runner.folder.glob("shot-*.png")} - before))
                audio_steps.update(audio_files_of(outcome.records))
                if outcome.cls is not ResultClass.OK:  # REFUSED, FAILED or UNKNOWN as it came (an UNKNOWN keeps its latch)
                    stopped = ToolResult(outcome.cls, outcome.reason or Reason.INTERNAL, outcome.text, {})
                    break
                if outcome.done:
                    break
            if stopped is None:
                stopped, ring_note = await self._capture_ring(svc, session, runner, plan)
        finally:
            with anyio.CancelScope(shield=True):
                self.outer_calls += 1  # the store's end line reads Wiring.in_flight: this outer CONSOLE call is not "another call in flight"
                try:
                    end = await end_recipe(svc, runner, in_flight=lambda: 0)
                finally:
                    self.outer_calls -= 1
        if stopped is not None:
            return stopped
        folder = Path(runner.folder)
        if folder.parent != Path(self._runs_root()):
            return failed(Reason.INTERNAL, "the console run's folder is not under the runs folder the comparison reads")
        return ok(f"the recipe ran on the console: {end.verdict}", run=folder.name, shot_steps=shot_steps, audio_steps=audio_steps, console_verdict=str(end.verdict),
                  ring_note=ring_note)

    async def _capture_ring(self, svc: RecipeServices, session: GateSession, runner: Any, plan: Plan) -> tuple[ToolResult | None, str]:
        """F1: the console's frame ring, read through ``n3ds_probe_ring`` (the gate's own step path) while the run is still open, so the
        probe service saves it as ``probe/frames.jsonl`` in the run folder. A REFUSED or FAILED read only leaves the ring out (the reply
        says why); an UNKNOWN or a transcript failure is the run's own end and keeps its latch."""
        spec = {s.name: s for s in svc.registry.active()}.get(RING_TOOL)
        if spec is None:
            return None, f"{RING_TOOL} is not registered: the console's ring was not read"
        tag = StepTag(runner.run_id, len(plan.steps), "emu-ring", 0, False, False)
        try:
            got = await svc.gate.run_step(session, spec, {"app": plan.manifest_name, "kind": "frames", "last": RING_MAX_LAST}, tag=tag)
        except RuntimeError as exc:
            return None, f"the console's ring was not read: {exc}"
        res = got.result
        if got.record_failed or res.cls is ResultClass.UNKNOWN:
            return ToolResult(ResultClass.UNKNOWN, res.reason or Reason.INTERNAL, res.text or "the ring read's transcript line could not be written", {}), ""
        if res.cls is not ResultClass.OK:
            return None, f"the console's ring was not read: {res.cls.name} {res.reason.value if res.reason else ''} {res.text[:120]}".strip()
        return None, ""

    # ---- the emulator build
    def _app(self, recipe: str) -> Path | None:  # noqa: ARG002 - one build for every recipe
        self._pinned = read_build(self._environ)  # N6: the ring's address is read from the build this call returned
        return None if self._pinned is None else self._pinned.app

    def ring_where(self) -> RingWhere | None:
        pinned = self._pinned
        if pinned is None or (pinned.sha and app_sha(pinned.app) != pinned.sha):  # N-4: the app was rebuilt since: its ring address is stale
            return None
        return pinned.where

    def harness_factory(self, environ: Mapping[str, str] | None = None, **kw: Any) -> HarnessFactory:
        def seed(recipe: str, args: Mapping[str, str]) -> Mapping[str, bytes]:
            recipe_args = {k: v for k, v in args.items() if k not in HARNESS_ONLY_ARGS}  # B2: the recipe never declared these
            return emu_seed.script_seed(self.resolve)(recipe, recipe_args)

        def start(recipe: str, args: Mapping[str, str]) -> str | None:
            """The recipe's ``emu_start`` header (None: it names no start state, or could not be resolved: the seed refuses that case itself)."""
            plan = self.resolve(recipe, {k: v for k, v in args.items() if k not in HARNESS_ONLY_ARGS})
            return getattr(getattr(plan, "recipe", None), "emu_start", None)

        project = Path(__file__).resolve().parents[2]
        return batch_factory(app=self._app, workdir=self._workdir, environ=environ, seed_files=seed, start=start, pinned=lambda: self._pinned,
                             states=lambda: states_root(self._environ, project), **kw)

    def hardware_ring(self, run: str) -> RingDump | None:
        return read_console_ring(Path(self._runs_root()) / run)

    def calibrated_noise(self) -> float | None:
        return self._noise()


__all__ = ["BUILD_ENV", "EmuBinding", "EmuBuild", "read_build", "read_console_ring"]
