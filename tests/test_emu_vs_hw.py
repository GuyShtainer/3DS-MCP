"""K13 Part A: ``n3ds_emu_vs_hw`` and the emulator back end, with a fake harness (no emulator, no console).

Fails on today's main: ``recipes/backend_emu.py`` and ``recipes/emu_tool.py`` do not exist.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.recipe_rf_support import MINI
from tests.test_recipe_plan import run_plan
from threeds_mcp.recipes import backend_emu
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable, emu_host, run_emulator, skip_unsupported
from threeds_mcp.recipes.emu_tool import Seams, build_emu_tools, process_busy, sort_diff
from threeds_mcp.run.results import ResultsContext, write_results
from threeds_mcp.screens.image import Pixels, encode_png
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.results import Reason, ResultClass, Refused, ToolResult, ok

pytestmark = pytest.mark.anyio

SHOTS = MINI + '\n[[step]]\ndo = "screenshot"\nwhich = "top"\n[[step]]\ndo = "clock"\n'


def plan_of(text: str = SHOTS):
    return run_plan(text, "mini", inputs={})


def png(value: int) -> bytes:
    return encode_png(Pixels(8, 8, bytes([value, value, value]) * 64))


class FakeHarness:
    """A harness whose top screen is ``shade`` until a button is held, then ``after`` (a plant is a different ``shade`` from the start)."""

    def __init__(self, shade: int = 10, after: int = 10) -> None:
        self.shade, self.after = shade, after
        self.log: list[tuple[str, object]] = []
        self.closed = False

    def advance(self, frames): self.log.append(("advance", frames))

    def hold(self, buttons, frames):
        self.log.append(("hold", (tuple(buttons), frames)))
        self.shade = self.after

    def touch(self, points, frames_each): self.log.append(("touch", (tuple(points), frames_each)))
    def screens(self): return {"top": png(self.shade), "bottom": png(200)}
    def read_memory(self, address, length): return bytes(length)
    def close(self): self.closed = True


def hardware_folder(root: Path, name: str, shade: int, *, counters: bool = True) -> str:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "shot-hw-001_top.png").write_bytes(png(shade))
    (folder / "shot-hw-002_bottom.png").write_bytes(png(200))
    steps = tuple({"name": i.step.id, "verdict": "OK", "tags": []} for i in plan_of().steps)
    write_results(folder, ResultsContext(build_id="b", route="console", steps=steps), "PASS")
    if counters:
        path = folder / "results.json"
        doc = json.loads(path.read_text())
        doc["counters"] = {"frame_p50_us": 16000, "frame_p99_us": 33000}
        path.write_text(json.dumps(doc))
    return name


def tool(tmp_path: Path, harness: FakeHarness | None, *, hw_shade: int = 10, seen: list | None = None, **kw):
    root = tmp_path / "runs"
    root.mkdir(exist_ok=True)
    plan = plan_of()

    async def hardware(session, recipe, inputs):
        if seen is not None:
            seen.append(("hardware", dict(inputs)))
        return ok("ran on the console", run=hardware_folder(root, "hw-1", hw_shade))

    def factory(host, recipe, args):
        if seen is not None:
            seen.append(("factory", host, dict(args)))
        if harness is None:
            raise EmulatorUnavailable("no harness here")
        return harness

    kw.setdefault("also_busy", None)
    kw.setdefault("environ", {})
    spec, = build_emu_tools(runs_root=lambda: root, seams=Seams(lambda recipe, inputs: plan, hardware), harness_factory=factory,
                            directory=lambda: tmp_path / "state", **kw)
    return spec.fn


async def test_a_plant_on_the_emulator_side_is_found(tmp_path):
    seen: list = []
    fn = tool(tmp_path, FakeHarness(shade=90, after=90), seen=seen)  # the emulator's top screen differs from the console's from the start
    res = await fn(None, "mini", emu_only={"plant": "1"})
    assert res.cls is ResultClass.OK, res.text
    assert res.data["differences"]["shots"], res.data  # the plant is a shot past the noise
    assert ("hardware", {}) in seen and ("factory", "pc", {"plant": "1"}) in seen  # emu_only reaches the emulator side alone
    assert res.data["tag"] == "EMULATOR" and res.data["host"] == "pc"


async def test_no_plant_no_difference(tmp_path):
    res = await tool(tmp_path, FakeHarness())(None, "mini")
    assert res.cls is ResultClass.OK, res.text
    assert not res.data["differences"]["shots"] and not res.data["differences"]["steps"], res.data
    assert res.text.startswith("0 difference(s)")


async def test_a_timing_difference_is_not_judged(tmp_path):
    res = await tool(tmp_path, FakeHarness())(None, "mini")
    names = {row["counter"] for row in res.data["timing_not_judged"]}
    assert {"frame_p50_us", "frame_p99_us"} <= names  # the console's frame times against none on the emulator
    assert not any("frame" in str(v) for v in res.data["differences"].values())  # never filed as a difference


async def test_a_step_the_emulator_cannot_do_is_skipped_not_passed(tmp_path):
    res = await tool(tmp_path, FakeHarness())(None, "mini")
    skipped = [row["step"] for row in res.data["skipped_on_emulator"]]
    assert skipped and all(row["why"] == "not on the emulator" for row in res.data["skipped_on_emulator"])
    assert res.data["emulator_verdict"] == "UNPROVEN"  # never PASS while a step is skipped
    emu = json.loads((tmp_path / "runs" / res.data["emulator_run"] / "results.json").read_text())
    assert emu["verdict"] == "UNPROVEN" and emu["route"] == "emulator" and "emulator" in emu["tags"]
    assert {s["verdict"] for s in emu["steps"] if s["name"] in skipped} == {"SKIPPED"}


async def test_emu_default_is_pc(tmp_path):
    seen: list = []
    await tool(tmp_path, FakeHarness(), seen=seen, environ={})(None, "mini")
    assert [s[1] for s in seen if s[0] == "factory"] == ["pc"]
    seen.clear()
    await tool(tmp_path, FakeHarness(), seen=seen, environ={"EMU_HOST": "mac"})(None, "mini")
    assert [s[1] for s in seen if s[0] == "factory"] == ["mac"]
    assert emu_host({"EMU_HOST": "auto"}) == "pc" and emu_host({"EMU_HOST": "pcn"}) == "pc"
    with pytest.raises(ValueError):
        emu_host({"EMU_HOST": "macc"})  # a typo never means the Mac


async def test_emu_vs_hw_refused_when_heavy_held(tmp_path):
    seen: list = []
    fn = tool(tmp_path, FakeHarness(), seen=seen)
    with heavy_lock(tmp_path / "state", "n3ds_record_video"):
        res = await fn(None, "mini")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.MAC_BUSY and "n3ds_record_video" in res.text
    assert seen == []  # neither half started
    busy = tool(tmp_path, FakeHarness(), also_busy=lambda: "a merged gate is running")
    res = await busy(None, "mini")
    assert res.reason is Reason.MAC_BUSY and "merged gate" in res.text
    assert (await fn(None, "mini")).cls is ResultClass.OK  # the lock was let go


async def test_no_harness_is_refused_before_the_console_is_touched(tmp_path):
    seen: list = []
    res = await tool(tmp_path, None, seen=seen)(None, "mini")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.EMULATOR_UNAVAILABLE
    assert not any(s[0] == "hardware" for s in seen)


async def test_a_hardware_unknown_comes_back_as_it_is(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()

    async def hardware(session, recipe, inputs):
        return ToolResult(ResultClass.UNKNOWN, Reason.INTERNAL, "the console did not answer", latch="unknown")

    spec, = build_emu_tools(runs_root=lambda: root, seams=Seams(lambda r, i: plan_of(), hardware),
                            harness_factory=lambda *a: FakeHarness(), directory=lambda: tmp_path / "state", also_busy=None, environ={})
    res = await spec.fn(None, "mini")
    assert res.cls is ResultClass.UNKNOWN and res.latch == "unknown"


async def test_the_recipe_tools_not_bound_is_refused_recipe_hidden(tmp_path):
    spec, = build_emu_tools(runs_root=lambda: tmp_path, directory=lambda: tmp_path / "state", also_busy=None, environ={})
    res = await spec.fn(None, "mini")
    assert res.reason is Reason.RECIPE_HIDDEN


async def test_bad_arguments(tmp_path):
    fn = tool(tmp_path, FakeHarness())
    for kw in ({"recipe": ""}, {"recipe": "mini", "inputs": [1]}, {"recipe": "mini", "emu_only": {"plant": {"x": 1}}}):
        assert (await fn(None, **kw)).reason is Reason.BAD_ARGUMENT
    assert (await tool(tmp_path, FakeHarness(), environ={"EMU_HOST": "bogus"})(None, "mini")).reason is Reason.BAD_ARGUMENT


async def test_the_executor_drives_the_harness_and_closes_it(tmp_path):
    harness = FakeHarness()
    folder = tmp_path / "run"
    got = await run_emulator(plan_of(), folder, lambda: harness, run_id="emu-x")
    kinds = [k for k, _ in harness.log]
    assert "hold" in kinds and harness.closed
    assert ("hold", (("Y",), 6)) in harness.log  # 100 ms is 6 frames
    assert sorted(p.name for p in folder.glob("shot-emu-*")) == ["shot-emu-001_top.png"]
    assert got.verdict == "UNPROVEN" and got.skipped


def test_skip_unsupported_marks_catch_and_unlisted_steps():
    skipped_plan, ids = skip_unsupported(plan_of())
    assert ids and all(i.skipped for i in skipped_plan.steps if i.step.id in ids)
    assert not any(i.skipped for i in skipped_plan.steps if i.step.id not in ids)


def test_sort_diff_files_timing_apart():
    data = {"counters_past": [{"counter": "frame_p50_us", "a": 1, "b": 2}], "counters_missing_in_one_run": ["span:x"],
            "verdicts_changed": [{"step": "s", "a": "OK", "b": "SKIPPED"}, {"step": "(run)", "a": "PASS", "b": "UNPROVEN"}],
            "shots_past_noise": [], "tags_changed": {"added": ["emulator"], "removed": []}}
    out = sort_diff(data, ("s",))
    assert len(out["timing_not_judged"]) == 2 and out["differences"]["steps"] == [] and out["differences"]["tags_added"] == []
    assert out["skipped_on_emulator"][0]["step"] == "s" and out["run_verdicts"]


def test_process_busy_ignores_our_own_ancestors():
    assert process_busy(("no-such-process-name",)) is None
    assert process_busy(("pytest",)) is None or "pytest" in process_busy(("pytest",))  # never raises
