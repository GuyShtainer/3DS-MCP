"""Tool groups (Phase 2 Amendment 1, I1; lane TG): ``core`` < ``default`` < ``all``, chosen once at server start.

* the selection: three values, the precedence (env, console.toml, default ``all``), an empty env value as unset;
* a bad value starts the server NARROW and loud (never wider), and ``n3ds_status`` names the error;
* the table: every built tool has a group, the pinned ``core`` list, ``stop`` and ``status`` in every group;
* the filter is one more condition on ``Registry.active()`` (ANDed with the inert and flag rules);
* a hidden tool is unknown to the SDK (before the gate: no packet, no transcript line); the gate called directly with
  its name is REFUSED ``not_registered``; a sub-agent is still denied by the hook;
* ``setup --tools`` writes the key; the ``tools/list`` size per group is printed (a number, not a gate).
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.e2e import calibration_toml, e2e_server, server_env, write_state
from tests.server_helpers import CALIBRATED, Harness, build, n3ds_t_press
from threeds_mcp.cli import main
from threeds_mcp.config import (
    ENV_TOOLS,
    ConsoleConfig,
    console_toml_path,
    read_console_config,
    ToolsKeyUnreadable,
    read_tools_key,
    state_dir,
    write_console_config,
)
from threeds_mcp.fence import hook
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.server import app
from threeds_mcp.server.calaccept import record_acceptance
from threeds_mcp.server.deadlines import input_budget
from threeds_mcp.server.gate import Gate, ServerIdentity
from threeds_mcp.server.groups import (
    CORE_PINNED,
    GROUP_NAMES,
    NARROW_TOOLS,
    TOOL_GROUP,
    Group,
    GroupTableError,
    ToolSelection,
    check_complete,
    hint,
    resolve_tools,
    select_tools,
)
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.fixlines import FIX_LINES
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.tools import build_small_tools
from threeds_mcp.server.wiring import build_wiring

pytestmark = pytest.mark.anyio

CORE_TOOLS = {"n3ds_status", "n3ds_stop", "n3ds_neutral", "n3ds_release", "n3ds_now", "n3ds_run_start", "n3ds_run_end",
              "n3ds_context", "n3ds_screenshot", "n3ds_wait_for_change", "n3ds_press", "n3ds_sequence", "n3ds_touch",
              "n3ds_home", "n3ds_get", "n3ds_exists", "n3ds_recipe_check", "n3ds_recipe_start", "n3ds_recipe_next",
              "n3ds_recipe_end"}  # fmt: skip
DEFAULT_ADDS = {"n3ds_unattended_switch", "n3ds_stopwatch", "n3ds_swipe", "n3ds_circle", "n3ds_cstick", "n3ds_template_save", "n3ds_wait_for",
                "n3ds_ir_health", "n3ds_clock_refresh", "n3ds_processes", "n3ds_launch", "n3ds_kill", "n3ds_read",
                "n3ds_find",  # HF-L2
                "n3ds_put", "n3ds_rm", "n3ds_ls", "n3ds_cia_inspect", "n3ds_save_copy", "n3ds_manifest_accept", "n3ds_screen", "n3ds_stream_start",
                "n3ds_stream_stop", "n3ds_watch", "n3ds_mkdir", "n3ds_rename", "n3ds_hash", "n3ds_crash_list", "n3ds_crash_get", "n3ds_tree_put", "n3ds_tree_get", "n3ds_job_status", "n3ds_job_cancel",
                "n3ds_title_list", "n3ds_title_install", "n3ds_title_delete", "n3ds_3dsx_run", "n3ds_run_diff", "n3ds_sheet",
                "n3ds_catch_log", "n3ds_catch_end", "n3ds_hang_check", "n3ds_peek", "n3ds_wait_value",
                "n3ds_home_and_back", "n3ds_restart", "n3ds_hold", "n3ds_net_fixture"}  # fmt: skip
ALL_ADDS = {"n3ds_camera_frame", "n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log",
            "n3ds_probe_hush", "n3ds_probe_frame", "n3ds_probe_mem", "n3ds_reboot", "n3ds_clock_set", "n3ds_power_off", "n3ds_app_front", "n3ds_module_update", "n3ds_preflight", "n3ds_keep_awake", "n3ds_quiet",
            "n3ds_net_release", "n3ds_wireless_off", "n3ds_record", "n3ds_grant_folder", "n3ds_grant_revoke", "n3ds_grants",
            "n3ds_errf_check", "n3ds_catch_attach", "n3ds_audio_capture", "n3ds_sitting_consent", "n3ds_show_picture", "n3ds_play_sound",
            "n3ds_regs", "n3ds_threads", "n3ds_backtrace", "n3ds_memmap", "n3ds_var",
            "n3ds_break", "n3ds_watchpoint", "n3ds_continue", "n3ds_step_over_break",
            "n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", "n3ds_probe_record", "n3ds_probe_record_get",
            "n3ds_wait_for_global", "n3ds_reset_to",
            "n3ds_kit_status", "n3ds_kit_save", "n3ds_kit_locale", "n3ds_plugin_run", "n3ds_mod_run",
            "n3ds_stereo_depth", "n3ds_probe_ring",
            "n3ds_record_video", "n3ds_emu_vs_hw", "n3ds_soak_summary", "n3ds_explore", "n3ds_explore_emu", "n3ds_group",
            "n3ds_together"}  # fmt: skip
PHASE_2_NOT_BUILT = {"n3ds_install_cia", "n3ds_close", "n3ds_return_to", "n3ds_nsa_cleanup"}
IDENT = ServerIdentity(4711, "test", "KQZT")


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def selection_for(value: str) -> ToolSelection:
    return select_tools(value, None)


def wired(selection: ToolSelection | None = None) -> Registry:
    """The real wiring (every lane's specs) around a loopback console.toml; ``selection`` None reads env and toml."""
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    wiring = build_wiring(neutral=no_neutral)
    registry, _ = app.assemble_wiring(wiring, identity=IDENT)
    if selection is not None:
        registry._selection = selection  # noqa: SLF001 - swap the group on an already wired registry
    return registry


def shown_by(registry: Registry) -> set[str]:
    return {name for name in registry._specs if registry.selection.shows(name)}  # noqa: SLF001


def status_harness(*, specs: list[ToolSpec] | None = None, selection: ToolSelection | None = None) -> Harness:
    """Like ``tests.server_helpers.build`` but with ``n3ds_status`` carrying the ``tools`` section (``tools_status``)."""
    where = state_dir()
    rig = make_rig(loaded(where, CALIBRATED), fence_allow_all=True)
    registry: Registry

    gate = Gate(rig.console, registered=lambda: registry.names(), identity=IDENT, directory=where)
    registry = Registry(gate, rig.console.calibration, selection)
    registry.add(*build_small_tools(rig.console, gate, IDENT, registry.names, None, registry.tools_status))
    registry.add(*build_run_tools(rig.console, lambda: gate.memory_latch or gate.peek_latch()))
    registry.add(*(specs or []))
    return Harness(rig, registry, gate, registry.build_mcp())


def data_of(text: str) -> dict:
    return json.loads(text.partition("\n")[2])


# ------------------------------------------------------------------------------------------------ the selection
@pytest.mark.parametrize("value", GROUP_NAMES)
def test_the_three_values_select_their_group(value):
    assert select_tools(value, None) == ToolSelection(Group(value), "env")
    assert select_tools(None, value) == ToolSelection(Group(value), "console.toml")


def test_nothing_set_means_all():
    assert select_tools(None, None) == ToolSelection(Group.ALL, "default")


def test_env_beats_console_toml_which_beats_the_default():
    assert select_tools("core", "default") == ToolSelection(Group.CORE, "env")
    assert select_tools("all", "core") == ToolSelection(Group.ALL, "env")
    assert select_tools(None, "core") == ToolSelection(Group.CORE, "console.toml")


def test_an_empty_env_value_counts_as_unset():
    assert select_tools("", "core") == ToolSelection(Group.CORE, "console.toml")
    assert select_tools("", None) == ToolSelection(Group.ALL, "default")


def test_resolve_reads_the_env_and_console_toml_now(monkeypatch):
    write_console_config(ConsoleConfig("127.0.0.1", tools="default"))
    assert resolve_tools() == ToolSelection(Group.DEFAULT, "console.toml")
    monkeypatch.setenv(ENV_TOOLS, "core")
    assert resolve_tools() == ToolSelection(Group.CORE, "env")
    monkeypatch.setenv(ENV_TOOLS, "")
    assert resolve_tools() == ToolSelection(Group.DEFAULT, "console.toml")
    monkeypatch.delenv(ENV_TOOLS)
    console_toml_path().unlink()
    assert resolve_tools() == ToolSelection(Group.ALL, "default")  # no file, no env: the default


@pytest.mark.parametrize("value", ["cor", "Core", "ALL", " core", "core ", "everything", "none"])
def test_a_bad_value_is_narrow_never_wider(value):
    for selection in (select_tools(value, None), select_tools(None, value), select_tools(value, "all")):
        assert selection.narrow and selection.group is None and selection.source == "error"
        assert selection.error is not None
        assert repr(value) in selection.error and ", ".join(GROUP_NAMES) in selection.error
        assert {name for name in TOOL_GROUP if selection.shows(name)} == NARROW_TOOLS


def test_a_good_env_value_names_the_bad_console_toml_key_it_hides():
    selection = select_tools("core", "cor")
    assert selection.group is Group.CORE and selection.source == "env" and selection.error is None
    assert "'cor'" in (selection.shadowed_error or "") and "console.toml" in (selection.shadowed_error or "")
    assert select_tools("core", "default").shadowed_error is None and select_tools("core", None).shadowed_error is None
    assert select_tools(None, "cor").shadowed_error is None  # the bad key won, so it is the error itself


def test_the_narrow_hint_names_the_bad_value_not_a_group_nobody_can_set():
    text = hint(select_tools(None, "cor"))
    assert "narrow" not in text and "'cor'" in text and "console.toml" in text
    assert "core, default or all" in text and "restart" in text
    assert "THREEDS_MCP_TOOLS" in hint(select_tools("bad", None))


def test_a_bad_env_value_is_not_rescued_by_a_good_console_toml():
    selection = select_tools("cor", "all")
    assert selection.narrow and "THREEDS_MCP_TOOLS" in (selection.error or "")
    selection = select_tools(None, "cor")
    assert selection.narrow and "console.toml" in (selection.error or "")


# ------------------------------------------------------------------------------------------------ console.toml
def test_console_toml_round_trips_the_key_and_omits_it_when_absent():
    path = write_console_config(ConsoleConfig("127.0.0.1", tools="core"))
    assert 'tools = "core"' in path.read_text() and read_console_config().tools == "core"
    path = write_console_config(ConsoleConfig("127.0.0.1"))
    assert "tools" not in path.read_text() and read_console_config().tools is None


def test_a_bad_tools_value_does_not_make_the_host_unreadable():
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('host = "127.0.0.1"\ntools = "cor"\n', encoding="utf-8")
    config = read_console_config()
    assert config.host == "127.0.0.1" and config.tools == "cor"
    path.write_text('host = "127.0.0.1"\ntools = 3\n', encoding="utf-8")
    assert read_console_config().tools == "3" and select_tools(None, read_console_config().tools).narrow


def test_read_tools_key_does_not_need_a_good_host_or_a_file():
    assert read_tools_key() is None  # no file
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('host = "not an ip"\ntools = "core"\n', encoding="utf-8")
    assert read_tools_key() == "core"
    path.write_text("host = [", encoding="utf-8")
    with pytest.raises(ToolsKeyUnreadable, match="not valid TOML"):  # not None: the key might be in there (pre-review m4)
        read_tools_key()


def test_a_console_toml_that_is_not_toml_starts_narrow_with_source_error():
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('host = "127.0.0.1"\ntools = "core"\nbroken = [', encoding="utf-8")
    selection = resolve_tools()
    assert selection.narrow and selection.source == "error"  # was: source "default" with the file holding a value
    assert "not valid TOML" in (selection.error or "") and "not valid TOML" in hint(selection)


def test_a_good_env_value_still_wins_over_a_console_toml_that_is_not_toml(monkeypatch):
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("host = [", encoding="utf-8")
    monkeypatch.setenv(ENV_TOOLS, "core")
    selection = resolve_tools()
    assert selection.group is Group.CORE and selection.source == "env"
    assert "not valid TOML" in (selection.shadowed_error or "")


def test_the_isolated_env_fixture_leaves_the_tools_variable_unset():
    assert ENV_TOOLS not in os.environ  # a shell export must not change what the suite builds (pre-review M1)


def test_a_non_string_tools_key_stays_bad_after_a_setup_rewrite(capsys):
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('host = "127.0.0.1"\ntools = 3\n', encoding="utf-8")
    assert main(["setup", "--host", "127.0.0.1"]) == 0
    assert 'tools = "3"' in path.read_text() and resolve_tools().narrow
    capsys.readouterr()


# ------------------------------------------------------------------------------------------------ the table
def test_every_built_tool_has_a_group_and_nothing_else_is_listed():
    built = set(wired(selection_for("all"))._specs)  # noqa: SLF001
    assert len(built) == 125 and built == CORE_TOOLS | DEFAULT_ADDS | ALL_ADDS
    assert not built - set(TOOL_GROUP), sorted(built - set(TOOL_GROUP))
    assert set(TOOL_GROUP) - built == PHASE_2_NOT_BUILT  # the entries for the tools Phase 2 will add
    check_complete(list(built))  # raises on a gap


def test_the_groups_nest_and_have_the_planned_sizes():
    registry = wired(selection_for("all"))
    sizes = {}
    previous: set[str] = set()
    for value in GROUP_NAMES:
        registry._selection = selection_for(value)  # noqa: SLF001
        names = shown_by(registry)
        assert previous < names
        sizes[value], previous = len(names), names
    assert sizes == {"core": 20, "default": 68, "all": 125}
    registry._selection = selection_for("core")  # noqa: SLF001
    assert shown_by(registry) == CORE_TOOLS
    registry._selection = selection_for("default")  # noqa: SLF001
    assert shown_by(registry) == CORE_TOOLS | DEFAULT_ADDS


def test_the_pinned_core_list_and_the_stop_and_status_tools_in_every_group():
    assert CORE_PINNED == {"n3ds_stop", "n3ds_neutral", "n3ds_run_start", "n3ds_run_end", "n3ds_status", "n3ds_release",
                           "n3ds_nsa_cleanup"}  # fmt: skip
    assert all(TOOL_GROUP[name] is Group.CORE for name in CORE_PINNED)
    assert TOOL_GROUP["n3ds_camera_frame"] is Group.ALL  # SAFETY, but it never touches the console
    for value in GROUP_NAMES:
        selection = selection_for(value)
        assert selection.shows("n3ds_stop") and selection.shows("n3ds_status")
    narrow = select_tools("bad", None)
    assert narrow.shows("n3ds_stop") and narrow.shows("n3ds_status") and NARROW_TOOLS <= {
        name for name, group in TOOL_GROUP.items() if group is Group.CORE
    }  # fmt: skip


def test_a_tool_without_a_group_stops_the_start():
    registry = wired(selection_for("all"))
    registry.check_groups()  # the real set is complete
    registry.add(ToolSpec("n3ds_brand_new", n3ds_t_press, Kind.CONSOLE, "new"))
    with pytest.raises(GroupTableError, match="tool n3ds_brand_new has no group"):
        registry.check_groups()
    # shown only under `all` meanwhile: an unlisted tool never slips into a narrower group
    assert registry.selection.shows("n3ds_brand_new") and not selection_for("default").shows("n3ds_brand_new")


async def test_a_spec_with_no_table_entry_stops_the_real_start(monkeypatch):
    """The start path itself (`_serve_async`), not only `Registry.check_groups`: it fails before the server is built."""
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    real = app.assemble_wiring

    def with_unlisted_tool(wiring, **kwargs):
        registry, gate = real(wiring, **kwargs)
        registry.add(ToolSpec("n3ds_brand_new", n3ds_t_press, Kind.CONSOLE, "new"))
        return registry, gate

    built: list[bool] = []
    monkeypatch.setattr(app, "assemble_wiring", with_unlisted_tool)
    monkeypatch.setattr(Registry, "build_mcp", lambda self: built.append(True))
    with pytest.raises(GroupTableError, match="tool n3ds_brand_new has no group"):
        await app._serve_async()  # noqa: SLF001
    assert built == []  # stopped before build_mcp()


async def test_assemble_gives_the_gate_a_group_hint(monkeypatch):
    monkeypatch.setenv(ENV_TOOLS, "core")
    rig = make_rig(loaded(state_dir(), CALIBRATED), fence_allow_all=True)
    swipe = ToolSpec("n3ds_swipe", n3ds_t_press, Kind.CONSOLE, "swipe")
    registry, gate = app.assemble(rig.console, identity=IDENT, directory=state_dir(), extra_specs=[swipe])
    assert "n3ds_swipe" not in registry.names()

    async def body(session):
        raise AssertionError("the body must not run")

    hidden = await gate.run(swipe, {}, body, "toolu_hint")
    assert hidden.cls is ResultClass.REFUSED and hidden.reason is not None and hidden.reason.value == "not_registered"
    assert hidden.text.startswith("n3ds_swipe: ") and "tools" in hidden.text and "restart" in hidden.text
    ghost = await gate.run(ToolSpec("n3ds_ghost", n3ds_t_press, Kind.CONSOLE, "g"), {}, body, "toolu_ghost")
    line = FIX_LINES[Reason.NOT_REGISTERED][0]  # K16: the reason's fix line ends the text
    assert ghost.text == f"n3ds_ghost {line}"  # not hidden by the group: no hint
    assert rig.guard.plays == [] and rig.fence.consumed == []


# ------------------------------------------------------------------------------------------------ the filter
async def test_the_filter_is_anded_with_the_inert_and_flag_rules(monkeypatch):
    monkeypatch.setenv(ENV_TOOLS, "all")
    inert = build(calibration_body=None, specs=[])
    assert set(inert.registry.names()) == {"n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_run_start", "n3ds_run_end",
                                           "n3ds_neutral", "n3ds_stop", "n3ds_unattended_switch"}  # fmt: skip
    monkeypatch.setenv(ENV_TOOLS, "core")
    inert = build(calibration_body=None, specs=[])
    assert set(inert.registry.names()) == {"n3ds_status", "n3ds_now", "n3ds_run_start", "n3ds_run_end", "n3ds_neutral", "n3ds_stop"}
    assert inert.registry.hidden_by_group() == ["n3ds_stopwatch", "n3ds_unattended_switch"]  # group-hidden only; inert-hidden ones are not counted
    flagged = ToolSpec("n3ds_camera_frame", n3ds_t_press, Kind.CONSOLE, requires_flag="camera")
    on = '[flags.camera]\non = true\ncleared = "RESULTS.md 2026-10-25"\n'
    monkeypatch.setenv(ENV_TOOLS, "all")
    assert "n3ds_camera_frame" in build(calibration_body=on, specs=[flagged]).registry.names()
    assert "n3ds_camera_frame" not in build(specs=[flagged]).registry.names()  # flag off: the group does not widen it
    monkeypatch.setenv(ENV_TOOLS, "default")
    assert "n3ds_camera_frame" not in build(calibration_body=on, specs=[flagged]).registry.names()  # group hides it


async def test_registry_without_a_selection_reads_the_environment_once(monkeypatch):
    monkeypatch.setenv(ENV_TOOLS, "core")
    h = build(specs=[])
    monkeypatch.setenv(ENV_TOOLS, "all")  # a later change does nothing: no runtime switch
    assert "n3ds_stopwatch" not in h.registry.names()
    assert "n3ds_stopwatch" not in {tool.name for tool in await h.mcp.list_tools()}


async def test_the_default_shows_every_tool_as_before(monkeypatch):
    monkeypatch.delenv(ENV_TOOLS, raising=False)
    h = build()
    assert {"n3ds_stopwatch", "n3ds_t_press", "n3ds_t_read"} <= set(h.registry.names())


# ------------------------------------------------------------------------------------------------ status
async def test_status_reports_group_source_shown_hidden_and_the_hint():
    h = status_harness(selection=selection_for("core"))
    data = data_of(await h.text("n3ds_status"))
    tools = data["tools"]
    assert tools["group"] == "core" and tools["source"] == "env" and "error" not in tools
    assert tools["shown"] == len(h.registry.names()) == len(data["server"]["tools"])
    assert "n3ds_stopwatch" in tools["hidden"] and "n3ds_status" not in tools["hidden"]
    assert tools["hidden"] == sorted(tools["hidden"])
    assert "hidden by tools = core" in tools["hint"] and "console.toml" in tools["hint"] and ENV_TOOLS in tools["hint"]
    assert "restart" in tools["hint"]


async def test_status_has_no_hint_when_nothing_is_hidden():
    h = status_harness(selection=ToolSelection(Group.ALL, "default"))
    tools = data_of(await h.text("n3ds_status"))["tools"]
    assert tools["group"] == "all" and tools["source"] == "default" and tools["hidden"] == [] and "hint" not in tools


async def test_a_bad_value_starts_narrow_and_status_names_the_error(monkeypatch):
    monkeypatch.setenv(ENV_TOOLS, "cor")
    h = status_harness()
    assert set(h.registry.names()) == NARROW_TOOLS  # the harness is calibrated, so release is there too
    assert {tool.name for tool in await h.mcp.list_tools()} == NARROW_TOOLS
    tools = data_of(await h.text("n3ds_status"))["tools"]
    assert tools["group"] == "narrow" and tools["source"] == "error"
    error = tools["error"]
    assert "'cor'" in error and "THREEDS_MCP_TOOLS" in error and "core, default, all" in error and "tools" in error
    assert "n3ds_now" in tools["hidden"]
    assert "hidden by tools = narrow" not in tools["hint"]
    assert "'cor'" in tools["hint"] and "core, default or all" in tools["hint"] and "restart" in tools["hint"]


async def test_a_bad_console_toml_value_starts_narrow_and_says_console_toml():
    write_console_config(ConsoleConfig("127.0.0.1", tools="Core"))
    h = status_harness()
    assert set(h.registry.names()) == NARROW_TOOLS
    error = data_of(await h.text("n3ds_status"))["tools"]["error"]
    assert "'Core'" in error and "console.toml" in error


async def test_status_shows_a_bad_console_toml_value_that_the_env_hides():
    write_console_config(ConsoleConfig("127.0.0.1", tools="cor"))
    h = status_harness(selection=select_tools("core", "cor"))
    tools = data_of(await h.text("n3ds_status"))["tools"]
    assert tools["group"] == "core" and tools["source"] == "env" and "error" not in tools
    assert "'cor'" in tools["shadowed_error"] and "console.toml" in tools["shadowed_error"]
    clean = data_of(await status_harness(selection=select_tools("core", "all")).text("n3ds_status"))["tools"]
    assert "shadowed_error" not in clean


async def test_narrow_start_still_stops_and_neutrals():
    h = status_harness(selection=select_tools("bad", None))
    assert (await h.text("n3ds_stop")).startswith("OK") and (await h.text("n3ds_neutral")).startswith("OK")
    assert h.rig.neutral_calls  # the direct neutral path ran


# ------------------------------------------------------------------------------------------------ a hidden tool
def hidden_swipe_harness() -> Harness:
    spec = ToolSpec("n3ds_swipe", n3ds_t_press, Kind.CONSOLE, "test swipe", input_budget(100))  # `default` group
    return build(specs=[spec])


async def test_a_hidden_tool_is_unknown_to_the_sdk_before_the_gate(monkeypatch):
    monkeypatch.setenv(ENV_TOOLS, "core")
    h = hidden_swipe_harness()
    assert "n3ds_swipe" not in {tool.name for tool in await h.mcp.list_tools()}
    with pytest.raises(ToolError, match="Unknown tool: n3ds_swipe"):
        await h.call("n3ds_swipe")  # the SDK's own error
    assert h.rig.guard.plays == [] and h.rig.fence.consumed == [] and h.rig.run.entries == []  # not the gate, no line
    monkeypatch.setenv(ENV_TOOLS, "default")
    h = hidden_swipe_harness()
    assert (await h.text("n3ds_swipe")).startswith("OK")


async def test_the_gate_called_directly_with_a_hidden_name_is_refused_not_registered(monkeypatch):
    monkeypatch.setenv(ENV_TOOLS, "core")
    h = hidden_swipe_harness()
    spec = h.registry._specs["n3ds_swipe"]  # noqa: SLF001

    async def body(session):
        raise AssertionError("the body must not run")

    result = await h.gate.run(spec, {}, body, "toolu_direct")
    assert result.cls is ResultClass.REFUSED and result.reason is not None and result.reason.value == "not_registered"
    assert "n3ds_swipe" in result.render()
    assert h.rig.guard.plays == []  # zero packets
    assert h.rig.fence.consumed == []  # refused at step 1, before the fence


def test_a_hidden_tool_called_by_a_sub_agent_is_still_denied_by_the_hook():
    payload = {"hook_event_name": "PreToolUse", "tool_name": "mcp__3ds-mcp__n3ds_swipe", "tool_use_id": "toolu_1",
               "tool_input": {}, "session_id": "s", "cwd": "/x", "agent_id": "a1", "agent_type": "general-purpose"}  # fmt: skip
    err = io.StringIO()
    assert hook.run(io.BytesIO(json.dumps(payload).encode()), err) == 2
    assert err.getvalue().strip() == hook.DENY_SUB_AGENT


async def test_a_forced_call_over_stdio_gets_the_sdks_error_and_leaves_no_trace(monkeypatch):
    write_state(calibration=calibration_toml())
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools="core"))  # the key in console.toml
    async with e2e_server() as rig:
        listed = {tool.name for tool in (await rig.session.list_tools()).tools}
        assert listed and listed <= CORE_TOOLS and "n3ds_press" in listed and "n3ds_swipe" not in listed
        started = await rig.call("n3ds_run_start", label="groups")
        assert started.startswith("OK"), started
        folder = json.loads(started.partition("\n")[2])["folder"]
        await rig.ir.quiet(0.3)
        mark = rig.ir.mark()
        try:
            forced = await rig.session.call_tool("n3ds_swipe", {"x0": 10, "y0": 10, "x1": 100, "y1": 100, "ms": 200})
            text = " ".join(getattr(block, "text", "") for block in forced.content)
            assert forced.is_error
        except Exception as exc:  # noqa: BLE001 - a client library may raise the JSON-RPC error instead
            text = str(exc)
        assert "Unknown tool" in text and "n3ds_swipe" in text, text
        await rig.ir.quiet(0.3)
        assert rig.ir.since(mark) == []  # the fake console saw zero packets
        status = await rig.call("n3ds_status")
        assert status.startswith("OK")
        assert (await rig.call("n3ds_run_end", verdict="UNPROVEN", note="groups")).startswith("OK")
    lines = [json.loads(line) for line in (Path(folder) / "transcript.jsonl").read_text().splitlines()]
    assert not [line for line in lines if line.get("tool") == "n3ds_swipe"], lines  # zero transcript lines for it


async def test_the_env_variable_reaches_the_server_process(monkeypatch):
    from tests.fakes import e2e

    original = server_env
    monkeypatch.setattr(e2e, "server_env", lambda *ports: {**original(*ports), ENV_TOOLS: "core"})
    write_state(calibration=calibration_toml())
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools="all"))  # the environment beats the file
    async with e2e_server() as rig:
        listed = {tool.name for tool in (await rig.session.list_tools()).tools}
    assert listed and listed <= CORE_TOOLS and "n3ds_press" in listed


async def test_a_bad_value_over_stdio_still_connects_and_serves_the_narrow_set():
    write_state(calibration=calibration_toml())
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools="cor"))
    async with e2e_server() as rig:
        listed = {tool.name for tool in (await rig.session.list_tools()).tools}
        assert listed <= NARROW_TOOLS and {"n3ds_status", "n3ds_stop"} <= listed
        status = await rig.call("n3ds_status")
        assert status.startswith("OK"), status
        tools = json.loads(status.partition("\n")[2])["tools"]  # the real server's status carries the section
        assert tools["group"] == "narrow" and tools["source"] == "error"
        assert "'cor'" in tools["error"] and "'cor'" in tools["hint"] and "restart" in tools["hint"]
        assert (await rig.call("n3ds_stop")).startswith("OK")


# ------------------------------------------------------------------------------------------------ setup --tools
def test_setup_tools_writes_the_key_only_when_given(capsys):
    assert main(["setup", "--host", "127.0.0.1"]) == 0
    assert "tools" not in console_toml_path().read_text() and read_console_config().tools is None
    assert main(["setup", "--host", "127.0.0.1", "--tools", "core"]) == 0
    assert read_console_config().tools == "core"
    assert main(["setup", "--host", "127.0.0.1"]) == 0  # re-running setup keeps what was chosen
    assert read_console_config().tools == "core"
    capsys.readouterr()


def test_setup_tools_alone_changes_the_key_and_keeps_the_rest(capsys):
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", "deny", ("sdmc:/a",), ("/srv/p",)))
    assert main(["setup", "--tools", "default"]) == 0
    config = read_console_config()
    assert config == ConsoleConfig("127.0.0.1", "L+Y", "deny", ("sdmc:/a",), ("/srv/p",), "default")
    capsys.readouterr()


def test_setup_tools_alone_without_a_console_toml_is_refused(capsys):
    assert main(["setup", "--tools", "core"]) == 2
    assert "not found" in capsys.readouterr().err and not console_toml_path().exists()


def test_setup_with_nothing_to_set_is_refused(capsys):
    assert main(["setup"]) == 2
    assert "--tools" in capsys.readouterr().err


def test_setup_tools_refuses_a_typo(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["setup", "--host", "127.0.0.1", "--tools", "cor"])
    assert exc.value.code == 2 and not console_toml_path().exists()
    capsys.readouterr()


# ------------------------------------------------------------------------------------------------ the size per group
async def test_tools_list_size_per_group_is_recorded(capsys):
    """A number to report, not a gate: the bytes of ``tools/list`` for every tool at each group (all flags cleared)."""
    registry = wired(selection_for("all"))
    flags = sorted({flag for spec in registry._specs.values() for flag in spec.required_flags})  # noqa: SLF001
    (state_dir() / "calibration.toml").write_text(
        "".join(f'[flags.{flag}]\non = true\ncleared = "RESULTS.md 2026-10-25"\n' for flag in flags), encoding="utf-8")
    from threeds_mcp.calibration import load_calibration

    record_acceptance(load_calibration(), state_dir())
    sizes: dict[str, tuple[int, int]] = {}
    for value in GROUP_NAMES:
        registry = wired(selection_for(value))
        tools = await registry.build_mcp().list_tools()
        payload = json.dumps([tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools])
        sizes[value] = (len(tools), len(payload.encode()))
    with capsys.disabled():
        print("\ntools/list size per group (tools, bytes): " + ", ".join(f"{k}={v}" for k, v in sizes.items()), file=sys.stderr)
    assert sizes["core"][0] < sizes["default"][0] < sizes["all"][0] == 125
    assert sizes["core"][1] < sizes["default"][1] < sizes["all"][1]
