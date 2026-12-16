"""K13 Part A: ``n3ds_emu_vs_hw`` and the emulator back end, with a fake harness (no emulator, no console).

Fails on today's main: ``recipes/backend_emu.py`` and ``recipes/emu_tool.py`` do not exist.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.recipe_rf_support import MINI
from tests.test_recipe_plan import run_plan
from threeds_mcp.recipes import backend_emu
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable, HarnessError, LazpyHarness, emu_host, run_emulator, skip_unsupported
from threeds_mcp.recipes.emu_tool import Seams, align_console_run, build_emu_tools, process_busy, sort_diff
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


def tool(tmp_path: Path, harness: FakeHarness | None, *, hw_shade: int = 10, seen: list | None = None, hardware=None, plan=None, **kw):
    root = tmp_path / "runs"
    root.mkdir(exist_ok=True)
    plan = plan or plan_of()

    async def default_hardware(session, recipe, inputs):
        if seen is not None:
            seen.append(("hardware", dict(inputs)))
        return ok("ran on the console", run=hardware_folder(root, "hw-1", hw_shade))

    hardware = hardware or default_hardware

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


PS_ROWS = """  10     1 /sbin/launchd
  20    10 -zsh
  30    20 /Library/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python -m pytest -q tests/x.py
"""


def test_process_busy_sees_a_sibling_pytest_by_its_command_line():  # S1: comm alone shows the framework's Python
    assert process_busy(lambda: PS_ROWS) == "pytest is running"
    assert process_busy(lambda: PS_ROWS.replace("-m pytest -q", "-m http.server")) is None
    shebang = "  40    20 /opt/venv/bin/python /opt/venv/bin/pytest -q\n"
    assert process_busy(lambda: shebang) == "pytest is running"
    gate = "  50    20 bash tools/public_check.sh --staged\n"
    assert process_busy(lambda: gate) == "public_check.sh is running"
    shell_only = "  60    20 zsh -c echo python -m pytest\n"  # a shell whose text mentions pytest is not a pytest
    assert process_busy(lambda: shell_only) is None


def test_process_busy_skips_our_own_ancestors():
    import os

    ours = f"  {os.getpid()}    77 /x/python -m pytest -q\n  77     1 bash tools/public_check.sh\n"
    assert process_busy(lambda: ours) is None
    assert process_busy(lambda: (_ for _ in ()).throw(OSError("no ps"))) is None


# ---- review fix round (B1, B4, S2, S3, S4, S5, N1, N2, N6) -----------------------------------------------------
async def test_the_probe_is_closed_when_the_console_half_is_not_ok(tmp_path):  # B1
    for make in (
        lambda: ToolResult(ResultClass.REFUSED, Reason.LEASE_SHORT, "no lease"),
        lambda: ToolResult(ResultClass.UNKNOWN, Reason.INTERNAL, "no answer", latch="unknown"),
    ):
        harness = FakeHarness()

        async def hardware(session, recipe, inputs, make=make):
            return make()

        res = await tool(tmp_path, harness, hardware=hardware)(None, "mini")
        assert res.cls in (ResultClass.REFUSED, ResultClass.UNKNOWN) and harness.closed, res
    harness = FakeHarness()

    async def boom(session, recipe, inputs):
        raise RuntimeError("the console half raised")

    with pytest.raises(RuntimeError):
        await tool(tmp_path, harness, hardware=boom)(None, "mini")
    assert harness.closed


async def test_the_factory_runs_off_the_event_loop(tmp_path):  # B1
    threads: list = []
    root = tmp_path / "runs"
    root.mkdir()

    async def hardware(session, recipe, inputs):
        return ok("x", run=hardware_folder(root, "hw-1", 10))

    def factory(host, recipe, args):
        threads.append(threading.current_thread())
        return FakeHarness()

    spec, = build_emu_tools(runs_root=lambda: root, seams=Seams(lambda r, i: plan_of(), hardware), harness_factory=factory,
                            directory=lambda: tmp_path / "state", also_busy=None, environ={})
    assert (await spec.fn(None, "mini")).cls is ResultClass.OK
    assert threads and all(t is not threading.main_thread() for t in threads)


async def test_a_context_step_is_skipped_on_the_emulator_never_ok(tmp_path):  # B4
    fn = tool(tmp_path, FakeHarness(), plan=run_plan(MINI, "mini", inputs={}))  # launch, context, press: only the context is out
    res = await fn(None, "mini")
    plan, ids = skip_unsupported(run_plan(MINI, "mini", inputs={}))
    assert [row["step"] for row in res.data["skipped_on_emulator"]] == list(ids) and len(ids) == 1
    assert res.data["emulator_verdict"] == "UNPROVEN"
    assert [i.step.do for i in plan.steps if i.step.id in ids] == ["context"]


def _fake_lib(monkeypatch):
    class LibAzaharError(Exception):
        pass

    class Emu:
        closed = False

        def __init__(self, *a, **kw): pass
        def run(self, *a, **kw): raise LibAzaharError("GuestMemoryError: bad address")
        def close(self): Emu.closed = True

        class memory:  # noqa: N801
            @staticmethod
            def read(address, length): raise LibAzaharError("HostCrashed")

    lib = SimpleNamespace(LibAzaharError=LibAzaharError, Emulator=Emu, Buttons=int)
    monkeypatch.setitem(sys.modules, "libazahar", lib)
    return Emu


def test_library_errors_become_harness_errors(tmp_path, monkeypatch):  # S2
    _fake_lib(monkeypatch)
    harness = LazpyHarness(tmp_path / "a.3dsx", tmp_path)
    with pytest.raises(HarnessError):
        harness.advance(3)
    with pytest.raises(HarnessError):
        harness.read_memory(0x1000, 4)
    assert issubclass(HarnessError, RuntimeError)


async def test_a_raising_before_close_still_closes_the_instance(tmp_path):  # S2
    harness = FakeHarness()

    def boom(_harness):
        raise OSError("ring read blew up")

    with pytest.raises(OSError):
        await run_emulator(plan_of(), tmp_path / "run", lambda: harness, run_id="emu-x", before_close=boom)
    assert harness.closed


async def test_a_ring_read_error_of_any_kind_is_not_read(tmp_path):  # S2
    class Odd(Exception):
        pass

    class Bad(FakeHarness):
        def read_memory(self, address, length): raise Odd("not a RuntimeError")

    from tests.test_emu_ring_compare import WHERE, frames, hw_dump

    harness = Bad()
    res = await tool(tmp_path, harness, ring_where=lambda: WHERE, hardware_ring=lambda run: hw_dump(frames(5)))(None, "mini")
    assert res.cls is ResultClass.OK and "not read" in res.data["ring_compare"]["why"] and harness.closed


async def test_a_recipe_over_the_run_limit_is_refused_and_a_shorter_one_sets_the_budget(tmp_path, monkeypatch):  # S3
    from threeds_mcp.recipes import emu_tool

    def with_max(seconds):
        base = plan_of()
        return dataclasses.replace(base, recipe=dataclasses.replace(base.recipe, max_run_s=seconds))

    seen: list = []
    res = await tool(tmp_path, FakeHarness(), seen=seen, plan=with_max(7200))(None, "mini")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and "max_run_s" in res.text
    assert seen == []  # no console byte, no instance
    budgets: list = []
    real = emu_tool.run_emulator

    async def spy(*a, **kw):
        budgets.append(kw["max_run_s"])
        return await real(*a, **kw)

    monkeypatch.setattr(emu_tool, "run_emulator", spy)
    assert (await tool(tmp_path, FakeHarness(), plan=with_max(1800))(None, "mini")).cls is ResultClass.OK
    assert budgets == [1800.0]


async def test_a_launch_with_a_catch_is_skipped_and_the_run_is_unproven(tmp_path):  # S5
    base = plan_of()
    steps = tuple(
        dataclasses.replace(i, calls=tuple(dataclasses.replace(c, args={**c.args, "catch": True}) for c in i.calls))
        if i.step.do == "launch" else i for i in base.steps
    )
    plan = dataclasses.replace(base, steps=steps)
    skipped_plan, ids = skip_unsupported(plan)
    assert any(i.step.do == "launch" for i in skipped_plan.steps if i.step.id in ids)
    harness = FakeHarness()
    got = await run_emulator(plan, tmp_path / "run", lambda: harness, run_id="emu-c")
    launch_id = next(i.step.id for i in plan.steps if i.step.do == "launch")
    assert got.verdict == "UNPROVEN" and launch_id in got.skipped
    assert not harness.log  # nothing was launched, so nothing was driven


def test_a_non_timing_counter_is_labelled_not_measured():  # N1
    out = sort_diff({"counters_past": [{"counter": "frame_p50_us", "a": 1, "b": 2}, {"counter": "log_errors", "a": 0, "b": 1}]}, ())
    notes = {r["counter"]: r["note"] for r in out["timing_not_judged"]}
    assert notes == {"frame_p50_us": "timing, not judged on the emulator", "log_errors": "not measured on the emulator"}


async def test_a_sleep_step_advances_the_emulator(tmp_path):  # N2
    text = MINI + '\n[[step]]\ndo = "sleep"\nseconds = 2\n'
    harness = FakeHarness()
    got = await run_emulator(run_plan(text, "mini", inputs={}), tmp_path / "run", lambda: harness, run_id="emu-s")
    assert ("advance", 120) in harness.log, harness.log
    assert "sleep" not in " ".join(got.skipped)


def test_console_shots_of_skipped_steps_do_not_shift_the_pairs(tmp_path):  # S4
    root = tmp_path
    folder = root / "hw"
    folder.mkdir()
    shots = []
    for n, step in enumerate(("expect-1", "shot-a", "shot-b"), start=1):
        file = f"shot-1700-{n:03d}_top.png"
        (folder / file).write_bytes(png(n))
        shots.append({"name": f"top-{n}", "path": file, "sha256": "x"})
    steps = ({"name": "s", "verdict": "OK", "tags": []},)
    write_results(folder, ResultsContext(build_id="b", route="console", steps=steps), "PASS")
    doc = json.loads((folder / "results.json").read_text())
    doc["shots"] = shots
    (folder / "results.json").write_text(json.dumps(doc))
    steps_of = {s["path"]: sid for s, sid in zip(shots, ("expect-1", "shot-a", "shot-b"), strict=True)}
    name, dropped = align_console_run(root, "hw", steps_of, ("expect-1",), "align-1")
    got = json.loads((root / name / "results.json").read_text())
    assert [s["name"] for s in got["shots"]] == ["top-1", "top-2"]  # the emulator's first shot pairs with shot-a, not expect-1
    assert dropped == [{"shot": "top-1", "step": "expect-1", "why": "not on the emulator"}]
    assert align_console_run(root, "hw", steps_of, ("nothing",), "align-2") == ("hw", [])


async def test_the_reply_lists_the_dropped_console_shots(tmp_path):  # S4, through the tool
    root = tmp_path / "runs"
    root.mkdir()
    plan = plan_of()
    skipped_id = skip_unsupported(plan)[1][0]

    async def hardware(session, recipe, inputs):
        run = hardware_folder(root, "hw-1", 10)
        doc = json.loads((root / run / "results.json").read_text())
        files = {s["path"]: skipped_id for s in doc["shots"][1:]}
        return ok("ran", run=run, shot_steps=files)

    res = await tool(tmp_path, FakeHarness(), hardware=hardware)(None, "mini")
    assert res.cls is ResultClass.OK, res.text
    assert any("shot" in row for row in res.data["skipped_on_emulator"])
    assert not list((root).glob("align-*"))  # the aligned copy is removed


def test_process_busy_survives_a_non_utf8_command_line(tmp_path, monkeypatch):  # EMU-STATES-D live: a stray process arg crashed make
    fake = tmp_path / "ps"
    fake.write_bytes(b"#!/bin/sh\nprintf '  5 1 /x/odd \\343 arg\\n  6 1 bash tools/public_check.sh\\n'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    assert process_busy() == "public_check.sh is running"
