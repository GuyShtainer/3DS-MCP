"""Registration (inert vs calibrated), annotations, and the small tools."""

import json

import pytest

from tests.server_helpers import build, console_specs
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

INERT_TOOLS = {"n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_run_start", "n3ds_run_end", "n3ds_neutral", "n3ds_stop",
               "n3ds_unattended_switch"}
CALIBRATED_TOOLS = INERT_TOOLS | {"n3ds_release", "n3ds_run_diff", "n3ds_soak_summary", "n3ds_group", "n3ds_together"}


async def listed(h):
    return {t.name: t for t in await h.mcp.list_tools()}


async def test_inert_server_registers_only_the_safe_tools(isolated_env):
    h = build(calibration_body=None, specs=[])
    assert set(h.registry.names()) == INERT_TOOLS
    assert set(await listed(h)) == INERT_TOOLS


async def test_a_refused_calibration_file_is_inert_too(isolated_env):
    h = build(calibration_body="[params]\nhalt_budget_s = 99\n", specs=[])
    assert set(h.registry.names()) == INERT_TOOLS
    status = await h.text("n3ds_status")
    assert "refused" in status and "halt_budget_s" in status  # the reason is in status


async def test_calibrated_server_registers_the_rest(isolated_env):
    h = build(specs=[])
    assert set(await listed(h)) == CALIBRATED_TOOLS


async def test_lane_console_tools_stay_hidden_while_inert(isolated_env):
    from tests.server_helpers import n3ds_t_press

    h = build(calibration_body=None, specs=[ToolSpec("n3ds_lane_tool", n3ds_t_press, Kind.CONSOLE)])
    assert "n3ds_lane_tool" not in h.registry.names()
    h2 = build(specs=[ToolSpec("n3ds_lane_tool", n3ds_t_press, Kind.CONSOLE)])
    assert "n3ds_lane_tool" in h2.registry.names()


async def test_flag_gated_tool_appears_only_when_the_flag_is_cleared(isolated_env):
    from tests.server_helpers import n3ds_t_press

    spec = ToolSpec("n3ds_camera_frame", n3ds_t_press, Kind.CONSOLE, requires_flag="camera")
    assert "n3ds_camera_frame" not in build(specs=[spec]).registry.names()
    on = '[flags.camera]\non = true\ncleared = "RESULTS.md 2026-10-25"\n'
    assert "n3ds_camera_frame" in build(calibration_body=on, specs=[spec]).registry.names()


async def test_a_tuple_of_flags_hides_the_tool_unless_every_flag_is_cleared(isolated_env):
    """n3ds_kill needs gdb_attach AND gdb_kill (wiring): either flag off hides it."""
    from tests.server_helpers import n3ds_t_press

    spec = ToolSpec("n3ds_kill", n3ds_t_press, Kind.CONSOLE, requires_flag=("gdb_attach", "gdb_kill"))
    assert spec.required_flags == ("gdb_attach", "gdb_kill")
    flag = '[flags.{}]\non = true\ncleared = "RESULTS.md 2026-10-25"\n'
    assert "n3ds_kill" not in build(specs=[spec]).registry.names()
    assert "n3ds_kill" not in build(calibration_body=flag.format("gdb_kill"), specs=[spec]).registry.names()
    assert "n3ds_kill" not in build(calibration_body=flag.format("gdb_attach"), specs=[spec]).registry.names()
    both = flag.format("gdb_attach") + flag.format("gdb_kill")
    assert "n3ds_kill" in build(calibration_body=both, specs=[spec]).registry.names()
    with pytest.raises(ValueError, match="empty"):
        ToolSpec("n3ds_x", n3ds_t_press, Kind.CONSOLE, requires_flag=())


async def test_names_have_the_prefix_and_duplicates_are_rejected(isolated_env):
    h = build()
    assert all(name.startswith("n3ds_") for name in h.registry.names())
    with pytest.raises(ValueError, match="n3ds_"):
        ToolSpec("press", lambda: None)
    with pytest.raises(ValueError, match="twice"):
        h.registry.add(console_specs()[0])
    with pytest.raises(ValueError, match="readOnlyHint"):
        ToolSpec("n3ds_x", lambda: None, Kind.CONSOLE, read_only=True)


async def test_every_console_tool_has_read_only_hint_false(isolated_env):
    h = build()
    tools = await listed(h)
    kinds = {s.name: s.kind for s in h.registry.active()}
    for name, tool in tools.items():
        assert tool.annotations is not None and tool.annotations.read_only_hint is (kinds[name] is Kind.LOCAL and name in {"n3ds_status", "n3ds_now", "n3ds_stopwatch"}), name
    for name in ("n3ds_t_press", "n3ds_t_macro", "n3ds_t_read", "n3ds_neutral", "n3ds_stop"):
        assert tools[name].annotations.read_only_hint is False


async def test_the_session_parameter_is_hidden_from_the_schema(isolated_env):
    h = build()
    schema = (await listed(h))["n3ds_stopwatch"].input_schema
    assert set(schema["properties"]) == {"action", "name"}
    assert (await listed(h))["n3ds_t_press"].input_schema["properties"] == {}


async def test_is_error_on_all_but_ok(isolated_env):
    h = build()
    assert not (await h.call("n3ds_t_press")).is_error
    h.rig.guard.protocol = 1
    refused = await h.call("n3ds_t_press")
    assert refused.is_error and refused.content[0].text.startswith("REFUSED")
    h.rig.guard.protocol, h.rig.guard.lose_next_play = 2, True
    assert (await h.call("n3ds_t_press")).is_error


async def test_status_puts_the_latch_first_and_never_touches_the_console(isolated_env):
    h = build()
    h.rig.guard.latch_reason = "macro missed"
    text = await h.text("n3ds_status")
    assert text.startswith("LATCH SET (macro missed). OK")
    data = json.loads(text.split("\n", 1)[1])
    assert list(data)[0] == "latch" and data["latch"]["reason"] == "macro missed"
    assert data["server"]["code"] == "KQZT" and "n3ds_status" in data["server"]["tools"]
    assert data["guard"]["protocol"] == 2 and data["luma"]["version"] == "v13.4" and data["luma"]["age_s"] == 0.0
    assert data["calibration"]["params"]["press_hold_ms"]["source"] == "default"
    assert data["calibration"]["flags"]["camera"]["on"] is False
    # never connects: no gdb check, no vFile, no play, no neutral
    assert h.rig.gdb.checks == 0 and h.rig.gdb.reads == [] and h.rig.guard.plays == [] and h.rig.neutral_calls == []
    assert h.gate.lock.held is False


async def test_status_without_a_guard_or_latch(isolated_env):
    h = build(calibration_body=None, specs=[])
    h.rig.guard.reachable = False
    text = await h.text("n3ds_status")
    assert text.startswith("OK") and json.loads(text.split("\n", 1)[1])["guard"]["reachable"] is False


async def test_now_and_stopwatch(isolated_env):
    h = build()
    now = json.loads((await h.text("n3ds_now")).split("\n", 1)[1])
    assert now["host_utc"].startswith("2027-01-15") and now["console_utc"] is None
    await h.call("n3ds_stopwatch", action="start", name="w")
    h.rig.clock.advance(2.5)
    lap = json.loads((await h.text("n3ds_stopwatch", action="lap", name="w")).split("\n", 1)[1])
    assert lap["elapsed_s"] == 2.5
    h.rig.clock.advance(1.0)
    stop = json.loads((await h.text("n3ds_stopwatch", action="stop", name="w")).split("\n", 1)[1])
    assert stop["elapsed_s"] == 3.5 and stop["lap_s"] == 1.0
    assert (await h.call("n3ds_stopwatch", action="stop", name="w")).is_error  # no longer running


async def test_run_tools_are_lane_w2s_safety_tools(isolated_env):
    """Since the wiring the S0 stubs are gone: lane W2's run tools are registered (Kind.SAFETY: the fence applies)."""
    h = build()
    kinds = {spec.name: spec.kind for spec in h.registry.active()}
    assert kinds["n3ds_run_start"] is Kind.SAFETY and kinds["n3ds_run_end"] is Kind.SAFETY
    started = await h.text("n3ds_run_start", label="x")
    assert started.startswith("OK") and h.rig.run.current() is not None
    assert "PASS" in await h.text("n3ds_run_end", verdict="PASS")
    assert h.rig.run.entries[-1]["tool"] == "n3ds_run_end" and h.rig.run.entries[-1]["console"] is False
