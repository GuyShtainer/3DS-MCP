"""Lane H2: the probe tools (specs, flags, budgets, prechecks, result classes) over the fake app, with a stand-in session."""

from __future__ import annotations

import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.appprobe_support import ProbeManifest
from tests.test_appprobe_service import Rig
from threeds_mcp.appprobe.tools import build_probe_tools, effect_of, memory_deadline_s
from threeds_mcp.appprobe.transport_memory import MemoryTransport
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import RunInfo
from threeds_mcp.server.results import Reason, Refused, ResultClass, Unknown

pytestmark = pytest.mark.anyio


def session_for(rig: Rig, budget_s: float = 300.0) -> SimpleNamespace:
    """A stand-in for ``GateSession`` with the pending-effect marking the main loop adds."""
    return SimpleNamespace(
        budget=ToolBudget.of(budget_s), mark_effect_pending=rig.pending.append, clear_effect_pending=rig.pending.clear,
        time_left_s=lambda: budget_s,
    )


def tools(rig: Rig, memory=None):
    console = SimpleNamespace(calibration=rig.cal)
    specs, prechecks = build_probe_tools(console, rig.service, memory)
    return {spec.name: spec for spec in specs}, prechecks


def test_the_specs_carry_the_plans_names_flags_and_the_gdb_requirement():
    rig = Rig()
    specs, prechecks = tools(rig)
    assert set(specs) == {"n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log", "n3ds_probe_frame", "n3ds_probe_hush",
                          "n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", "n3ds_probe_record", "n3ds_probe_record_get", "n3ds_probe_ring"}
    new = ("n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", "n3ds_probe_record", "n3ds_probe_record_get", "n3ds_probe_ring")
    assert all(not specs[n].needs_gdb and specs[n].required_flags == () for n in new)  # the plan's 5.4 rows (needs_gdb no, no flag)
    for name in ("n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log", "n3ds_probe_hush"):
        assert specs[name].required_flags == ("probe_files",)
    assert specs["n3ds_probe_frame"].required_flags == ("probe_files", "probe_frame")
    assert all(spec.needs_gdb for name, spec in specs.items() if name not in new)
    assert all(spec.kind.value == "console" and not spec.is_read_only for spec in specs.values())
    assert set(prechecks) == set(specs)
    mem_specs, mem_pre = tools(rig, MemoryTransport(SimpleNamespace()))
    assert mem_specs["n3ds_probe_mem"].required_flags == ("probe_memory", "gdb_attach") and "n3ds_probe_mem" in mem_pre


def test_budgets_follow_the_one_formula():
    rig = Rig()
    specs, _ = tools(rig)
    budget = lambda name, **args: specs[name].budget_for(args).deadline_s  # noqa: E731
    assert budget("n3ds_probe_status", app="testapp") == pytest.approx(86.0, abs=0.1)
    assert budget("n3ds_probe_frame", app="testapp", screen="bottom") == pytest.approx(118.0)  # the capacity, not the screen (M2)
    assert budget("n3ds_probe_counters", app="testapp", reset_max=True) > budget("n3ds_probe_counters", app="testapp")
    assert budget("n3ds_probe_hush", app="testapp", seconds=5) < budget("n3ds_probe_status", app="testapp")
    assert specs["n3ds_probe_status"].budget_for({"app": "x"}).lease_required_s == specs["n3ds_probe_status"].budget_for({"app": "x"}).deadline_s + 2.0
    mem_specs, _ = tools(rig, MemoryTransport(SimpleNamespace()))
    assert mem_specs["n3ds_probe_mem"].budget_for({"what": "status"}).deadline_s == pytest.approx(memory_deadline_s(rig.cal, "status"))
    assert memory_deadline_s(rig.cal, "log") > memory_deadline_s(rig.cal, "status")
    assert memory_deadline_s(rig.cal, "status") == pytest.approx(10 + (3 + 1) * (2.0 + 5.0) + 30)  # header + 2 pub reads + the osdata


async def test_status_counters_log_and_hush_tools_return_ok_results():
    rig = Rig()
    specs, _ = tools(rig)
    rig.app.log_line("edge 1")
    status = await specs["n3ds_probe_status"].fn(session_for(rig), app="testapp")
    assert status.cls is ResultClass.OK and status.data["abi"] == "1.0" and status.data["fit"]["valid"]
    counters = await specs["n3ds_probe_counters"].fn(session_for(rig), app="testapp")
    assert counters.cls is ResultClass.OK and counters.data["counters"]["edges"] == 1234
    log = await specs["n3ds_probe_log"].fn(session_for(rig), app="testapp")
    assert log.cls is ResultClass.OK and log.data["lines"] and "edge 1" in log.data["lines"][0]
    hush = await specs["n3ds_probe_hush"].fn(session_for(rig), app="testapp", seconds=10)
    assert hush.cls is ResultClass.OK and hush.data["seconds"] == 10 and "hush_until_ms" in hush.data
    assert rig.pending == []


async def test_the_frame_tool_returns_an_inline_png_and_saves_png_and_raw_in_the_run_folder(tmp_path):
    rig = Rig(params={"probe_frame_max_s": 120})
    rig.service.run._current = RunInfo(str(tmp_path), "t", "2027-01-15T08:00:00Z")  # type: ignore[attr-defined]
    specs, _ = tools(rig)
    result = await specs["n3ds_probe_frame"].fn(session_for(rig), app="testapp", screen="bottom")
    assert isinstance(result, ImageResult) and result.cls is ResultClass.OK
    assert result.images[0][1].startswith(b"\x89PNG") and result.data["format"] == "RGB565" and result.data["width"] == 320
    assert Path(result.data["png"]).read_bytes() == result.images[0][1] and Path(result.data["raw"]).stat().st_size > 150_000
    no_eye = await specs["n3ds_probe_frame"].fn(session_for(rig), app="testapp", screen="top", eye="right")
    assert no_eye.cls is ResultClass.FAILED and no_eye.reason is Reason.PROBE_NO_EYE


async def test_a_probe_failure_is_a_failed_result_and_never_unknown():
    rig = Rig()
    specs, _ = tools(rig)
    await specs["n3ds_probe_status"].fn(session_for(rig), app="testapp")
    rig.app.starve, rig.app.rng = 1.0, random.Random(3)
    result = await specs["n3ds_probe_log"].fn(session_for(rig), app="testapp")
    assert result.cls is ResultClass.FAILED and result.reason is Reason.PROBE_NO_ANSWER


async def test_unknown_and_refused_pass_up_to_the_gate_as_exceptions():
    rig = Rig()
    specs, _ = tools(rig)
    rig.app.starve, rig.app.rng = 1.0, random.Random(3)
    with pytest.raises(Unknown) as unknown:
        await specs["n3ds_probe_status"].fn(session_for(rig), app="testapp")
    assert unknown.value.reason is Reason.PROBE_HELLO_UNANSWERED
    with pytest.raises(Refused) as refused:
        await specs["n3ds_probe_hush"].fn(session_for(rig), app="testapp", seconds=0)
    assert refused.value.reason is Reason.BAD_ARGUMENT


async def test_prechecks_refuse_with_zero_packets_for_every_tool():
    rig = Rig(params={"probe_frame_max_s": 60})
    specs, prechecks = tools(rig)
    bad = {
        "n3ds_probe_status": {"app": "ghost"}, "n3ds_probe_counters": {"app": "ghost"}, "n3ds_probe_log": {"app": "testapp", "max_lines": 0},
        "n3ds_probe_frame": {"app": "testapp", "screen": "bottom"}, "n3ds_probe_hush": {"app": "testapp", "seconds": 9999},
    }  # fmt: skip
    for name, args in bad.items():
        with pytest.raises(Refused):
            prechecks[name](args)
    assert rig.files.log == [] and rig.gdb.calls == 0


def test_the_effect_needs_the_gates_pending_marking_and_remaining_time_before_anything_is_sent():
    bare = SimpleNamespace(budget=ToolBudget.of(10.0))
    with pytest.raises(AttributeError):
        effect_of(bare)  # a gate without the marking fails HERE, not after a marker went out
    # Review M1: time_left_s is MANDATORY. A stopwatch started in the body would be too high by what the gate's recheck and
    # check_gdb took, so a marker could go out that the gate's deadline then interrupts. There is no fallback any more.
    marking_only = SimpleNamespace(budget=ToolBudget.of(10.0), mark_effect_pending=lambda t: None, clear_effect_pending=lambda: None)
    with pytest.raises(AttributeError, match="time_left_s"):
        effect_of(marking_only)
    full = SimpleNamespace(mark_effect_pending=lambda t: None, clear_effect_pending=lambda: None, time_left_s=lambda: 7.5)
    assert effect_of(full).time_left_s() == 7.5


async def test_the_memory_tool_maps_probe_failures_and_checks_its_arguments():
    rig = Rig()
    calls: list[str] = []

    class Mem(MemoryTransport):
        async def status(self, target):  # noqa: ANN001
            calls.append(target)
            return {"abi": "1.0"}

    specs, prechecks = tools(rig, Mem(SimpleNamespace()))
    result = await specs["n3ds_probe_mem"].fn(session_for(rig), app="testapp", what="status")
    assert result.cls is ResultClass.OK and calls == ["testapp"]
    with pytest.raises(Refused):
        prechecks["n3ds_probe_mem"]({"app": "testapp", "what": "frame"})
    other = ProbeManifest(name="plain", title_id="000400000F3DE700", process_name="0MCPTEST", probe=False)
    rig2 = Rig(manifest=other)
    specs2, pre2 = tools(rig2, Mem(SimpleNamespace()))
    with pytest.raises(Refused) as exc:
        pre2["n3ds_probe_mem"]({"app": "plain"})
    assert exc.value.reason is Reason.PROBE_ABSENT and specs2


async def test_the_frame_tool_budget_and_the_precheck_use_the_apps_capacity_from_its_hello():
    """Review M2: one number for the precheck, the tool budget and the body."""
    import dataclasses

    from threeds_mcp.appprobe.request import CMD_FRAME
    from threeds_mcp.appprobe.service import files_deadline_s, frame_estimate_bytes
    from threeds_mcp.appprobe.transport_files import Timing

    rig = Rig(params={"probe_frame_max_s": 200.0})
    specs, _ = tools(rig)
    await specs["n3ds_probe_status"].fn(session_for(rig), app="testapp")
    state = rig.service._apps["testapp"]  # noqa: SLF001
    state.header = dataclasses.replace(state.header, frame_bytes=32 + 576_000)
    expected = files_deadline_s(Timing.of(rig.cal), CMD_FRAME, frame_bytes=frame_estimate_bytes(576_000))
    assert specs["n3ds_probe_frame"].budget_for({"app": "testapp", "screen": "top"}).deadline_s == pytest.approx(expected)
    assert expected > 118.0  # more than the default capacity's budget
    # the memory source budgets the app's real ring too
    mem_specs, _ = tools(rig, MemoryTransport(SimpleNamespace()))
    state.header = dataclasses.replace(state.header, log_bytes=16 + 65536)
    assert mem_specs["n3ds_probe_mem"].budget_for({"app": "testapp", "what": "log"}).deadline_s == pytest.approx(
        memory_deadline_s(rig.cal, "log", 16 + 65536)
    )
    assert mem_specs["n3ds_probe_mem"].budget_for({"app": "testapp", "what": "log"}).deadline_s > mem_specs["n3ds_probe_mem"].budget_for({"app": "ghost", "what": "log"}).deadline_s


async def test_a_png_of_1_mb_or_more_is_not_inline(monkeypatch):
    from threeds_mcp.appprobe import tools as tools_module

    rig = Rig(params={"probe_frame_max_s": 120})
    specs, _ = tools(rig)
    small = await specs["n3ds_probe_frame"].fn(session_for(rig), app="testapp", screen="bottom")
    assert small.images and small.data["inline"] is True
    monkeypatch.setattr(tools_module, "INLINE_PNG_MAX", 10)
    rig2 = Rig(params={"probe_frame_max_s": 120})
    specs2, _ = tools(rig2)
    big = await specs2["n3ds_probe_frame"].fn(session_for(rig2), app="testapp", screen="bottom")
    assert big.cls is ResultClass.OK and big.images == () and big.data["inline"] is False
