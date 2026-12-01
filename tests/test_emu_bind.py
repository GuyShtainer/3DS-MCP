"""KIT-K13-BIND Part B: each seam of ``n3ds_emu_vs_hw`` is bound, and each test fails when its binding is left out."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.recipes.emu_bind import BUILD_ENV, EmuBinding, read_build, read_console_ring
from threeds_mcp.recipes.ring_compare import RingWhere
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.wiring import build_wiring

pytestmark = pytest.mark.anyio


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def wire():
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    wiring = build_wiring(neutral=no_neutral)
    app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring


def build_file(tmp_path: Path, name: str, ring: int) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"app": str(tmp_path / f"{name}.3dsx"), "ring": hex(ring), "counters": hex(ring + 0x10)}), encoding="utf-8")
    return path


def binding(tmp_path: Path, environ: dict[str, str], noise=lambda: 0.25) -> EmuBinding:
    return EmuBinding(runs_root=lambda: tmp_path / "runs", environ=environ, noise=noise, workdir=lambda: tmp_path / "jobs")


def test_the_wiring_builds_a_binding_and_binds_it_to_the_recipe_services(isolated_env):
    wiring = wire()
    assert wiring.emu_binding is not None and wiring.emu_binding._services is not None  # unbound: every call is recipe_hidden


async def test_resolve_and_hardware_are_the_recipe_tools_not_the_hidden_stubs(isolated_env):
    wiring = wire()
    seams = wiring.emu_binding.seams()
    planned = seams.resolve("no-such-recipe", {})
    assert planned.cls is ResultClass.REFUSED and planned.reason is not Reason.RECIPE_HIDDEN
    ran = await seams.hardware(None, "no-such-recipe", {})
    assert ran.cls is ResultClass.REFUSED and ran.reason is not Reason.RECIPE_HIDDEN


async def test_an_unbound_binding_answers_recipe_hidden(tmp_path):
    seams = binding(tmp_path, {}).seams()
    assert seams.resolve("x", {}).reason is Reason.RECIPE_HIDDEN
    assert (await seams.hardware(None, "x", {})).reason is Reason.RECIPE_HIDDEN


def test_ring_where_comes_from_the_same_build_the_factory_returned_as_app(tmp_path):  # N6
    env = {BUILD_ENV: str(build_file(tmp_path, "one", 0x1000))}
    bound = binding(tmp_path, env)
    assert bound.ring_where() is None  # no factory call yet: nothing pinned
    assert bound._app("mini") == tmp_path / "one.3dsx"
    assert bound.ring_where() == RingWhere(0x1000, 0x1010)
    build_file(tmp_path, "one", 0x2000)  # the file changes after the app was returned
    assert bound.ring_where() == RingWhere(0x1000, 0x1010)  # still the pinned build's
    assert bound._app("mini") == tmp_path / "one.3dsx" and bound.ring_where() == RingWhere(0x2000, 0x2010)


def test_a_missing_or_bad_build_file_gives_no_app_and_no_ring(tmp_path):
    assert read_build({}) is None and binding(tmp_path, {})._app("m") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert read_build({BUILD_ENV: str(bad)}) is None
    no_ring = tmp_path / "nr.json"
    no_ring.write_text(json.dumps({"app": "a.3dsx"}), encoding="utf-8")
    assert read_build({BUILD_ENV: str(no_ring)}).where is None


def test_the_hardware_ring_reads_the_console_runs_saved_ring(tmp_path):
    folder = tmp_path / "runs" / "hw-1" / "probe"
    folder.mkdir(parents=True)
    rows = [{"frame": i, "tick_delta": 5, "script_frame": i, "slot_mask": 1, "gpu_mask": 0, "hashes": [i, 0, 0, 0]} for i in range(3)]
    (folder / "frames.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    dump = binding(tmp_path, {}).hardware_ring("hw-1")
    assert dump is not None and [e.frame for e in dump.entries] == [0, 1, 2] and dump.entries[2].hashes[0] == 2
    assert binding(tmp_path, {}).hardware_ring("none") is None and read_console_ring(tmp_path) is None


def test_the_calibrated_noise_is_the_calibrations_shot_noise(tmp_path):
    assert binding(tmp_path, {}, noise=lambda: 0.25).calibrated_noise() == 0.25
    assert binding(tmp_path, {}, noise=lambda: None).calibrated_noise() is None
