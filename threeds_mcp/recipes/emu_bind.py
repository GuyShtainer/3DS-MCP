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

import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.appprobe.ring import FrameEntry, RingDump
from threeds_mcp.recipes import emu_seed
from threeds_mcp.recipes.backend_emu import HarnessFactory
from threeds_mcp.recipes.backend_emu_batch import batch_factory
from threeds_mcp.recipes.emu_tool import HIDDEN, Seams
from threeds_mcp.recipes.plan import Plan
from threeds_mcp.recipes.ring_compare import RingWhere
from threeds_mcp.recipes.runner import RunnerRefused
from threeds_mcp.recipes.session import RecipeServices, end_recipe, new_watch, start_recipe
from threeds_mcp.recipes.tools import _load, _plan_of
from threeds_mcp.run.transcript import RecordError, RunRefused
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused

BUILD_ENV = "MCP_EMU_BUILD"
SHOT_SCREENSHOT_DO = "screenshot"


@dataclass(frozen=True)
class EmuBuild:
    """One emulator build: the app the emulator runs and where the same build keeps its frame ring."""

    app: Path
    where: RingWhere | None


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
    return EmuBuild(app, where)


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


class EmuBinding:
    """The bound seams. ``bind(services)`` is called once ``RecipeServices`` can be made; until then ``seams()`` answers REFUSED
    ``recipe_hidden`` through the tool's own default."""

    def __init__(self, *, runs_root: Callable[[], Path], environ: Mapping[str, str], noise: Callable[[], float | None],
                 workdir: Callable[[], Path]) -> None:
        self._runs_root, self._environ, self._noise, self._workdir = runs_root, environ, noise, workdir
        self._services: Callable[[], RecipeServices] | None = None
        self._pinned: EmuBuild | None = None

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
            return _plan_of(svc, _load(svc, recipe), inputs)
        except Refused as exc:
            return refused(exc.reason, exc.text)

    async def hardware(self, session: GateSession, recipe: str, inputs: Mapping[str, str]) -> ToolResult:
        if self._services is None:
            return await HIDDEN.hardware(session, recipe, inputs)
        svc = self._services()
        watch = new_watch(svc.gate)
        opened = False
        try:
            loaded = _load(svc, recipe)
            plan = _plan_of(svc, loaded, inputs)
            pin = svc.gate.console_id
            for item in plan.recipe.all_steps:
                if item.console is not None and item.console != pin:
                    return refused(Reason.RECIPE_CONSOLE, f"step {item.id!r} names console {item.console!r}; this run is pinned to {pin!r}")
            latched = svc.gate.latch_reason()
            if latched:
                return refused(Reason.LATCH_SET, f"the latch is set ({latched}); clear it with c in the guard window")
            await session.recheck(plan.lease_required_s)
            runner = start_recipe(svc, plan, loaded, dict(inputs), run_id=secrets.token_hex(4), watch=watch, in_flight=0)
            opened = True
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except RunnerRefused as exc:
            return failed(Reason.INTERNAL, exc.text) if exc.reason is Reason.INTERNAL else refused(exc.reason, exc.text)
        except RunRefused as exc:
            return refused(Reason.BUSY, exc.text)
        except RecordError as exc:
            return failed(Reason.INTERNAL, str(exc))
        finally:
            if not opened:
                watch.disarm()
        shot_steps: dict[str, str] = {}
        stopped: ToolResult | None = None
        try:
            while runner.stop is None and runner.cursor < runner.plan.segments:
                before = {p.name for p in runner.folder.glob("shot-*.png")}
                outcome = await runner.next(session)
                shots_step = [r.id for r in outcome.records if r.do == SHOT_SCREENSHOT_DO]
                for name in sorted({p.name for p in runner.folder.glob("shot-*.png")} - before):
                    if shots_step:
                        shot_steps[name] = shots_step[-1]
                if outcome.cls is not ResultClass.OK:  # REFUSED, FAILED or UNKNOWN as it came (an UNKNOWN keeps its latch)
                    stopped = ToolResult(outcome.cls, outcome.reason or Reason.INTERNAL, outcome.text, {})
                    break
                if outcome.done:
                    break
        finally:
            with anyio.CancelScope(shield=True):
                end = await end_recipe(svc, runner, in_flight=lambda: 0)
        if stopped is not None:
            return stopped
        folder = Path(runner.folder)
        if folder.parent != Path(self._runs_root()):
            return failed(Reason.INTERNAL, "the console run's folder is not under the runs folder the comparison reads")
        return ok(f"the recipe ran on the console: {end.verdict}", run=folder.name, shot_steps=shot_steps, console_verdict=str(end.verdict))

    # ---- the emulator build
    def _app(self, recipe: str) -> Path | None:  # noqa: ARG002 - one build for every recipe
        self._pinned = read_build(self._environ)  # N6: the ring's address is read from the build this call returned
        return None if self._pinned is None else self._pinned.app

    def ring_where(self) -> RingWhere | None:
        return None if self._pinned is None else self._pinned.where

    def harness_factory(self, environ: Mapping[str, str] | None = None, **kw: Any) -> HarnessFactory:
        def seed(recipe: str, args: Mapping[str, str]) -> Mapping[str, bytes]:
            return emu_seed.script_seed(self.resolve)(recipe, args)

        return batch_factory(app=self._app, workdir=self._workdir, environ=environ, seed_files=seed, **kw)

    def hardware_ring(self, run: str) -> RingDump | None:
        return read_console_ring(Path(self._runs_root()) / run)

    def calibrated_noise(self) -> float | None:
        return self._noise()


__all__ = ["BUILD_ENV", "EmuBinding", "EmuBuild", "read_build", "read_console_ring"]
