"""KIT-K13-BIND fix round (F1 to F3): ``EmuBinding.hardware`` runs a recipe through the K7-3 runner, and each binding it makes is pinned.

Every test names the line it fails without; the proofs are in the lane's report."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from tests.recipe_rf_support import MINI
from tests.recipe_tools_support import NextSession, ToolRig
from tests.test_recipe_runner import FakeExec
from threeds_mcp.recipes import emu_bind
from threeds_mcp.recipes.backend_emu import unavailable_factory
from threeds_mcp.recipes.emu_bind import EmuBinding, shots_of
from threeds_mcp.recipes.runner import StepRecord
from threeds_mcp.server import wiring as wiring_mod
from threeds_mcp.server.gate import StepOutcome
from threeds_mcp.server.results import Reason, ResultClass, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

SHOTS = MINI + '[[step]]\ndo = "screenshot"\n[[step]]\ndo = "wait_change"\nregion = [0, 0, 10, 10]\nimage = "region"\n[[step]]\ndo = "press"\nbuttons = ["A"]\n'


class ShotExec(FakeExec):
    """Writes a shot file per screenshot or wait_change call the way the screen service does, and names it in ``paths`` unless told not to."""

    def __init__(self, folder: Path, *, name_paths: bool = True) -> None:
        super().__init__()
        self.folder, self.name_paths, self.parents, self.n = folder, name_paths, [], 0

    async def __call__(self, parent: Any, call: Any, tag: Any) -> StepOutcome:
        self.parents.append(parent)
        if call.tool in ("n3ds_screenshot", "n3ds_wait_for_change"):
            self.n += 1
            path = self.folder / f"shot-s-{self.n:03d}_top.png"
            path.write_bytes(b"png")
            self.results[call.tool] = ok("shot", **({"paths": {"top": str(path)}} if self.name_paths else {}))
        return await super().__call__(parent, call, tag)


def make(tmp_path: Path, monkeypatch, *, text: str = SHOTS, name_paths: bool = True, runs_root: Path | None = None):
    rig = ToolRig(tmp_path, text=text)
    rig.exec = ShotExec(Path(rig.store.folder), name_paths=name_paths)
    real = emu_bind.start_recipe

    def wrapped(*a: Any, **k: Any):
        runner = real(*a, **k)
        runner._exec = rig.exec  # noqa: SLF001
        return runner

    monkeypatch.setattr(emu_bind, "start_recipe", wrapped)
    rig.ring_calls = []
    rig.ring_result = lambda: ok("ring")

    async def ring_spec(session: Any, **kw: Any) -> None: ...

    rig.ring = ToolSpec("n3ds_probe_ring", ring_spec, Kind.CONSOLE, "", rig.specs["n3ds_screenshot"].budget)
    registry = rig.services.registry
    registry.active = lambda: [*rig.specs.values(), rig.ring]

    async def run_step(parent: Any, spec: Any, args: Any, *, tag: Any) -> StepOutcome:
        rig.ring_calls.append((spec.name, dict(args), tag, parent))
        res = rig.ring_result()
        if res.cls is ResultClass.OK:
            (Path(rig.store.folder) / "probe").mkdir(exist_ok=True)
            row = {"frame": 0, "tick_delta": 5, "script_frame": 0, "slot_mask": 1, "gpu_mask": 0, "hashes": [7, 0, 0, 0]}
            (Path(rig.store.folder) / "probe" / "frames.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        return StepOutcome(res, "ring-1", False, False)

    rig.gate.run_step = run_step
    binding = EmuBinding(runs_root=lambda: runs_root or tmp_path, environ={}, noise=lambda: None, workdir=lambda: tmp_path / "jobs")
    binding.bind(lambda: rig.services)
    return rig, binding


async def hw(rig: ToolRig, binding: EmuBinding, session: Any = None):
    return await binding.hardware(session or NextSession(rig), "testapp/mini", {})


async def test_hardware_drives_the_recipe_with_the_calling_session_as_parent(tmp_path, monkeypatch):  # fails without Runner.next(parent=session)
    rig, binding = make(tmp_path, monkeypatch)
    session = NextSession(rig)
    out = await hw(rig, binding, session)
    assert out.cls is ResultClass.OK, out.text
    assert rig.exec.tools[-1] == "n3ds_press" and "n3ds_screenshot" in rig.exec.tools and "n3ds_wait_for_change" in rig.exec.tools
    assert rig.exec.parents and all(p is session for p in rig.exec.parents)
    assert rig.store.ended and rig.store.ended[0][3] == "recipe"  # end_recipe ran


async def test_the_run_name_is_the_folder_name_under_the_runs_root(tmp_path, monkeypatch):  # fails without run=folder.name
    rig, binding = make(tmp_path, monkeypatch)
    out = await hw(rig, binding)
    assert out.data["run"] == Path(rig.store.folder).name == "run1"


async def test_a_folder_outside_the_runs_root_is_failed_not_compared(tmp_path, monkeypatch):  # fails without the runs_root check
    rig, binding = make(tmp_path, monkeypatch, runs_root=tmp_path / "elsewhere")
    out = await hw(rig, binding)
    assert out.cls is ResultClass.FAILED and out.reason is Reason.INTERNAL and "runs folder" in out.text and "run" not in out.data


async def test_shot_steps_maps_a_screenshot_and_a_wait_change_each_to_its_own_step(tmp_path, monkeypatch):  # fails when either kind is left out
    rig, binding = make(tmp_path, monkeypatch)
    out = await hw(rig, binding)
    ids = [p.step.id for p in rig.plan.steps]
    shot_id = next(p.step.id for p in rig.plan.steps if p.step.do == "screenshot")
    wait_id = next(p.step.id for p in rig.plan.steps if p.step.do == "wait_change")
    assert shot_id != wait_id and shot_id in ids
    assert out.data["shot_steps"] == {"shot-s-001_top.png": shot_id, "shot-s-002_top.png": wait_id}


async def test_a_new_shot_no_step_named_goes_to_the_shot_writing_step(tmp_path, monkeypatch):  # fails without the unclaimed-file rule
    rig, binding = make(tmp_path, monkeypatch, name_paths=False)
    out = await hw(rig, binding)
    shot_id = next(p.step.id for p in rig.plan.steps if p.step.do == "screenshot")
    wait_id = next(p.step.id for p in rig.plan.steps if p.step.do == "wait_change")
    assert out.data["shot_steps"] == {"shot-s-001_top.png": shot_id, "shot-s-002_top.png": wait_id}


@pytest.mark.parametrize("do", ["screenshot", "wait_change", "expect_screen", "hang"])
def test_shots_of_each_shot_writing_step_kind(do):  # fails when that kind is missing from SHOT_DO
    rec = StepRecord(3, "s3", do, False, ResultClass.OK)
    other = StepRecord(4, "s4", "press", False, ResultClass.OK)
    assert shots_of([rec, other], {"shot-a-001_top.png"}) == {"shot-a-001_top.png": "s3"}


def test_shots_of_a_named_path_wins_over_the_last_writer():  # fails when the record's own paths are ignored
    first = StepRecord(1, "s1", "screenshot", False, ResultClass.OK, data={"paths": {"top": "/x/shot-a-001_top.png"}})
    last = StepRecord(2, "s2", "wait_change", False, ResultClass.OK)
    assert shots_of([first, last], {"shot-a-001_top.png", "shot-a-002_top.png"}) == {"shot-a-001_top.png": "s1", "shot-a-002_top.png": "s2"}


async def test_the_console_ring_is_read_through_the_probe_tool_and_found_by_hardware_ring(tmp_path, monkeypatch):  # F1: fails without _capture_ring
    rig, binding = make(tmp_path, monkeypatch)
    out = await hw(rig, binding)
    name, args, tag, _parent = rig.ring_calls[0]
    assert name == "n3ds_probe_ring" and args["app"] == "testapp" and args["kind"] == "frames" and args["last"] == 4096 and tag.step_id == "emu-ring"
    dump = binding.hardware_ring(out.data["run"])
    assert dump is not None and dump.entries[0].hashes[0] == 7 and out.data["ring_note"] == ""


async def test_a_ring_read_the_probe_refuses_leaves_the_ring_out_and_says_why(tmp_path, monkeypatch):  # fails when a refusal is hidden or fatal
    rig, binding = make(tmp_path, monkeypatch)
    rig.ring_result = lambda: refused(Reason.PROBE_ABI, "the app is below ABI 1.3")
    out = await hw(rig, binding)
    assert out.cls is ResultClass.OK and "not read" in out.data["ring_note"] and "ABI 1.3" in out.data["ring_note"]
    assert binding.hardware_ring(out.data["run"]) is None


async def test_an_unknown_ring_read_is_the_runs_unknown_and_keeps_its_class(tmp_path, monkeypatch):  # the latch is never weakened
    rig, binding = make(tmp_path, monkeypatch)
    rig.ring_result = lambda: types.SimpleNamespace(cls=ResultClass.UNKNOWN, reason=Reason.INTERNAL, text="lost", data={})
    out = await hw(rig, binding)
    assert out.cls is ResultClass.UNKNOWN and rig.store.ended  # and the run was still ended


async def test_a_failed_ring_read_is_not_a_failed_run(tmp_path, monkeypatch):
    rig, binding = make(tmp_path, monkeypatch)
    rig.ring_result = lambda: failed(Reason.RING_HASH_MISMATCH, "bad crc")
    out = await hw(rig, binding)
    assert out.cls is ResultClass.OK and "RING_HASH_MISMATCH" in out.data["ring_note"].upper().replace(" ", "_")


async def test_a_run_that_stopped_early_reads_no_ring(tmp_path, monkeypatch):  # a non-OK outcome ends the loop before any ring read
    rig, binding = make(tmp_path, monkeypatch)
    rig.exec.results["n3ds_press"] = failed(Reason.INTERNAL, "boom")
    await hw(rig, binding)
    assert rig.ring_calls == []


async def test_a_recipe_refusal_is_a_refusal_with_its_own_reason(tmp_path, monkeypatch):  # N-5: fails when RunRefused is always BUSY
    rig, binding = make(tmp_path, monkeypatch)
    from threeds_mcp.run.transcript import RunRefused

    def boom(*_a: Any, **_k: Any):
        raise RunRefused("latched", "a latch is set")

    monkeypatch.setattr(emu_bind, "start_recipe", boom)
    out = await hw(rig, binding)
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.LATCH_SET


def test_build_wiring_hands_build_emu_tools_every_bound_seam(isolated_env, monkeypatch):  # F3: fails when any of the six is left out of wiring.py
    from tests.test_emu_bind import wire

    seen: dict[str, Any] = {}
    real = wiring_mod.build_emu_tools

    def spy(**kw: Any):
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(wiring_mod, "build_emu_tools", spy)
    wiring = wire()
    binding = wiring.emu_binding
    assert seen["seams"].resolve == binding.resolve and seen["seams"].hardware == binding.hardware
    assert seen["ring_where"] == binding.ring_where and seen["hardware_ring"] == binding.hardware_ring
    assert seen["calibrated_noise"] == binding.calibrated_noise
    assert callable(seen["harness_factory"]) and seen["harness_factory"] is not unavailable_factory
    assert seen["runs_root"]() == binding._runs_root()  # noqa: SLF001


def test_a_rebuilt_app_makes_the_pinned_ring_address_stale(tmp_path):  # N-4: fails without the content pin
    import json as _json

    from threeds_mcp.recipes.emu_bind import BUILD_ENV
    from threeds_mcp.recipes.ring_compare import RingWhere

    app = tmp_path / "one.3dsx"
    app.write_bytes(b"build-1")
    build = tmp_path / "b.json"
    build.write_text(_json.dumps({"app": str(app), "ring": "0x1000", "counters": "0x1010"}), encoding="utf-8")
    bound = EmuBinding(runs_root=lambda: tmp_path, environ={BUILD_ENV: str(build)}, noise=lambda: None, workdir=lambda: tmp_path / "jobs")
    assert bound._app("m") == app and bound.ring_where() == RingWhere(0x1000, 0x1010)  # noqa: SLF001
    app.write_bytes(b"build-2")
    assert bound.ring_where() is None
