"""``recipes.plan`` (PLAN 4.11 steps 2-4): ``RECIPE_MISMATCH`` per field including ``build``'s size rule,
``RECIPE_HIDDEN`` per group, flag and tool not built, the test-app-only types, ``validate_args`` per step, the budgets
(each shield value equals its named constant), segments, the lease with the boundary margin, ``tools_called`` and the
guard questions."""

from __future__ import annotations

import dataclasses

import pytest

import threeds_mcp.recipes.plan as plan_module
from threeds_mcp.server import deadlines
from tests.recipe_rf_support import (
    ALL_FLAGS,
    EDGES,
    LOGS,
    MINI,
    SMOKE,
    TESTAPP_TITLE_ID,
    flags_of,
    make_specs,
    sdk_validator,
    make_manifest,
)
from threeds_mcp.gdb.client import CLEANUP_BOUND_S
from threeds_mcp.gdb.tools import RESUME_PROOF_LIMIT_S
from threeds_mcp.manifests.schema import SymbolSpec
from threeds_mcp.recipes import steps as steps_module
from threeds_mcp.recipes.plan import (
    plan,
    resolve_inputs,
    tool_parameters,
)
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.recipes.steps import STEP_TYPES
from threeds_mcp.screens.timing import CLEANUP_LIMIT_S, SHIELD_MARGIN_S
from threeds_mcp.server.spec import Kind

INPUTS = {"cia": "/work/build/testapp.cia", "build_id": "20261102-abc"}


def registered_for(specs, flags):
    return {n for n, s in specs.items() if all(flags(f) for f in s.required_flags)}


def run_plan(text=SMOKE, name="smoke", manifest=None, specs=None, flags=None, inputs=..., **kw):
    inputs = (INPUTS if name == "smoke" else {}) if inputs is ... else inputs
    flags = flags or flags_of(*ALL_FLAGS)
    specs = specs if specs is not None else make_specs()
    recipe = parse_recipe(name, text.encode(), log_read_running=flags("log_read_running"))
    return plan(recipe, manifest or make_manifest(), specs, kw.pop("registered", registered_for(specs, flags)),
                kw.pop("validate", sdk_validator()), flags, inputs, **kw)  # fmt: skip


def refused(code, match, **kw):
    with pytest.raises(RecipeError, match=match) as info:
        run_plan(**kw)
    assert info.value.code == code
    return info.value


# ---------------------------------------------------------------- the constants
def test_the_recipe_constants_are_plan_8s():
    assert deadlines.RECIPE_STEP_OVERHEAD_S == 9.5  # 0.5 + 2 * 3 + 1 + 1 + 1
    assert (deadlines.RECIPE_STEP_MAX_S, deadlines.RECIPE_FINALLY_MAX_S, deadlines.RECIPE_BOUNDARY_MARGIN_S) == (1800.0, 300.0, 10.0)
    assert not hasattr(plan_module, "RECIPE_SEGMENT_MAX_S")  # v5 cut (a): one step per call, no segment cap
    assert plan_module.RECIPE_STEP_OVERHEAD_S is deadlines.RECIPE_STEP_OVERHEAD_S  # imported by name, not copied


def test_each_overrun_equals_its_named_constants():
    gdb = RESUME_PROOF_LIMIT_S + CLEANUP_BOUND_S
    screen = SHIELD_MARGIN_S + CLEANUP_LIMIT_S
    assert (gdb, screen) == (11.0, 4.0)
    expected = {
        **dict.fromkeys(["expect_memory", "build", "processes", "launch", "catch", "catch_end", "close", "context", "clock", "hang",
                         "break", "watchpoint", "var", "crash_check", "wait_value", "home_back", "hold"], gdb),
        **dict.fromkeys(["screenshot", "wait_change", "expect_screen"], screen),
        "install": steps_module.INSTALL_OVERRUN_S,
        **dict.fromkeys(["press", "sequence", "touch", "swipe", "home", "health", "mark", "expect_log", "pull", "list",
                         "save_copy", "sleep", "camera", "expect_probe", "override", "override_clear", "script", "audio",
                         "preflight", "ask_human"], 0.0),
    }
    for do, value in expected.items():
        assert STEP_TYPES[do].overrun_s == value, do
    assert steps_module.INSTALL_OVERRUN_S == gdb  # numerically equal today; its own derivation is pinned below


def test_every_step_type_names_its_tools_and_kind_as_the_table_does():
    kinds = {t.do: t.kind for t in STEP_TYPES.values()}
    assert kinds["install"] == "irreversible" and kinds["close"] == "irreversible" and kinds["sleep"] == "host"
    assert all(kinds[d] == "act" for d in ("launch", "catch", "context", "press", "sequence", "touch", "swipe", "home", "hang", "home_back", "hold"))
    assert kinds["wait_value"] == "observe"
    assert STEP_TYPES["mark"].tools == ("n3ds_exists", "n3ds_get")
    assert {d for d, t in STEP_TYPES.items() if t.held} == {"health", "mark", "expect_log", "pull"}
    assert {d for d, t in STEP_TYPES.items() if t.proves_closed} == {"install", "close", "processes"}
    assert {d for d, t in STEP_TYPES.items() if t.timed_ok} == {"press", "sequence", "touch", "swipe", "home", "sleep", "launch"}
    assert {d for d, t in STEP_TYPES.items() if t.test_app_only} == {"clock"}
    assert {d for d, t in STEP_TYPES.items() if t.needs_catch} == {"hang", "break", "watchpoint", "var", "wait_global"}
    assert {d for d, t in STEP_TYPES.items() if t.no_catch} == {"install", "save_copy", "kit_save", "reset", "threedsx"}
    assert {d for d, t in STEP_TYPES.items() if t.may_stop_catch} == {"break", "watchpoint"}


# ---------------------------------------------------------------- the smoke recipe, planned
def test_smoke_plans_against_the_make_manifest():
    result = run_plan(widening_digest="ab" * 32, digest="cd" * 32)
    assert result.manifest_name == "testapp" and result.widening_digest == "ab" * 32 and result.digest == "cd" * 32
    assert len(result.main_steps) == 14 and len(result.final_steps) == 2
    assert result.groups_needed == "default"
    assert result.segments == 14  # one step per call (v5 cut (a))
    assert result.inputs_checked and result.held_rule == "enforced"
    names = [c.tool for p in result.main_steps for c in p.calls]
    assert names[:3] == ["n3ds_launch", "n3ds_clock_refresh", "n3ds_screenshot"]
    install = next(c for p in result.main_steps for c in p.calls if c.tool == "n3ds_title_install")
    assert dict(install.args) == {"path": INPUTS["cia"], "app": "testapp", "replace": "own", "apps_closed": False}
    assert [p.step.do for p in result.final_steps] == ["close", "pull"]


def test_tools_called_is_sorted_unique_and_lists_every_tool_d2():
    result = run_plan()
    assert result.tools_called == tuple(sorted(set(result.tools_called)))
    assert set(result.tools_called) == {
        "n3ds_launch", "n3ds_clock_refresh", "n3ds_screenshot", "n3ds_kill", "n3ds_exists", "n3ds_get",
        "n3ds_title_install", "n3ds_peek", "n3ds_press", "n3ds_wait_for_change"}  # fmt: skip


def test_close_plans_n3ds_kill_of_the_manifests_process_name():
    result = run_plan()
    closes = [dict(c.args) for p in result.steps if p.step.do == "close" for c in p.calls]
    assert closes and all(a == {"target": "0MCPTEST"} for a in closes)
    refused("mismatch", "no process_name", text=MINI + '[[step]]\ndo = "close"\n', name="mini", manifest=make_manifest(process_name=""))


def test_each_step_is_one_segment_and_a_window_is_one_whole_segment():
    result = run_plan()
    assert [p.segment for p in result.main_steps] == list(range(result.segments))
    assert all(p.segment == -1 for p in result.final_steps)
    for index in range(result.segments):
        assert result.segment_budget_s(index) == sum(p.budget_s for p in result.segment_steps(index)) + result.finally_budget_s


def test_the_lease_is_the_whole_worst_case_plus_a_margin_per_boundary():
    result = run_plan()
    whole = sum(p.budget_s for p in result.steps)
    assert result.total_budget_s == whole
    assert result.lease_required_s == whole + 10.0 * (result.segments - 1) + 2.0
    assert result.finally_budget_s == sum(p.budget_s for p in result.final_steps)


def test_the_strict_cap_refuses_a_finally_over_300_s_with_the_tools_own_budgets():
    pulls = '[[finally]]\ndo = "pull"\nlogs = "all"\n' * 6
    error = refused("invalid", r"\[\[finally\]\] list's worst case", text=SMOKE + pulls)
    assert "cap is 300 s" in error.text


# ---------------------------------------------------------------- budgets
def mini_plan(steps: str, **kw):
    head = MINI.split("[[step]]")[0]
    return run_plan(head + steps, "mini", **kw)


def one(step_text: str, **kw):
    result = mini_plan(f"[[step]]\ndo = \"launch\"\n[[step]]\ndo = \"context\"\nname = \"test_app\"\n[[step]]\n{step_text}\n", **kw)
    return result.main_steps[-1]


def test_a_calls_budget_is_the_tools_deadline_plus_overrun_plus_the_overhead():
    p = one('do = "press"\nbuttons = ["A"]')
    assert p.budget_s == 2.5 + 0 + 9.5 == p.calls[0].budget_s  # input_budget(500) = 2.5 s
    p = one('do = "processes"')
    assert p.budget_s == 5.0 + 11.0 + 9.5
    p = one('do = "screenshot"')
    assert p.budget_s == 15.0 + 4.0 + 9.5
    p = one('do = "build"')
    assert p.budget_s == 8.0 + 11.0 + 9.5


def test_sleep_is_seconds_plus_one_and_has_no_call():
    p = one('do = "sleep"\nseconds = 2.5')
    assert p.calls == () and p.budget_s == 3.5


def test_advances_is_two_peeks_and_the_gap():
    p = one('do = "expect_memory"\nsymbol = "g_frame"\ncheck = { op = "advances", gap_ms = 500 }')
    assert len(p.calls) == 2 and [c.tool for c in p.calls] == ["n3ds_peek"] * 2
    assert p.budget_s == 2 * (8.0 + 11.0 + 9.5) + 0.5
    assert dict(p.calls[0].args) == {"app": "testapp", "names": ["g_frame"]}
    q = one('do = "expect_memory"\nsymbol = "g_frame"\ncheck = { op = ">", value = 0 }')
    assert len(q.calls) == 1


def test_mark_is_exists_then_get_and_pull_is_one_get_per_file():
    head = "[[step]]\ndo = \"close\"\n[[step]]\n"
    result = mini_plan(head + f'do = "mark"\nlog = "{EDGES}"\n[[step]]\ndo = "pull"\nlogs = "all"\n')
    mark, pull = result.main_steps[1], result.main_steps[2]
    assert [c.tool for c in mark.calls] == ["n3ds_exists", "n3ds_get"]
    assert mark.budget_s == (4.0 + 9.5) + (30.0 + 9.5)
    assert [dict(c.args)["path"] for c in pull.calls] == list(LOGS)
    assert pull.budget_s == 4 * (30.0 + 9.5)
    explicit = mini_plan(head + f'do = "pull"\nlogs = ["{LOGS[0]}"]\n').main_steps[1]
    assert len(explicit.calls) == 1


def test_a_step_above_the_step_cap_is_refused(monkeypatch):
    specs = make_specs()
    from threeds_mcp.server.deadlines import ToolBudget

    specs["n3ds_title_install"] = type(specs["n3ds_title_install"])("n3ds_title_install", specs["n3ds_title_install"].fn, Kind.CONSOLE, "", ToolBudget.of(1900.0))
    refused("invalid", "above the 1800 s a step may take", specs=specs, inputs=INPUTS)


def test_a_budget_function_that_refuses_the_arguments_is_bad_argument():
    specs = make_specs()
    spec = specs["n3ds_press"]

    def budget(args):
        raise ValueError("hold_ms out of range")

    specs["n3ds_press"] = type(spec)("n3ds_press", spec.fn, Kind.CONSOLE, "", budget)
    with pytest.raises(RecipeError, match="hold_ms out of range") as info:
        mini_plan('[[step]]\ndo = "press"\nbuttons = ["A"]\n', specs=specs)
    assert info.value.code == "bad_argument"


def test_timed_windows_stay_in_one_segment_and_need_quiet():
    window = 'steps = [{ buttons = ["A"], ms = 100 }, { ms = 400 }]'
    text = f'[[step]]\ndo = "sequence"\ntimed = "w"\n{window}\n[[step]]\ndo = "sleep"\nseconds = 1\ntimed = "w"\n[[step]]\ndo = "home"\n'
    result = mini_plan(text)
    assert [p.segment for p in result.main_steps] == [0, 0, 1]
    # a window larger than a call is invalid: it never spans a boundary
    big = "".join('[[step]]\ndo = "sleep"\nseconds = 60\ntimed = "w"\n' for _ in range(40))
    refused("invalid", "a call holds 1800 s", text=MINI.split("[[step]]")[0] + big, name="mini")
    # the same steps without a label are one call each
    plain = "".join('[[step]]\ndo = "sleep"\nseconds = 60\n' for _ in range(10))
    assert mini_plan(plain).segments == 10


def test_a_timed_step_whose_tool_uses_gdb_is_refused():
    specs = make_specs()
    spec = specs["n3ds_press"]
    specs["n3ds_press"] = type(spec)("n3ds_press", spec.fn, Kind.CONSOLE, "", spec.budget, needs_gdb=True)
    with pytest.raises(RecipeError, match="uses GDB") as info:
        mini_plan('[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = "w"\n', specs=specs)
    assert info.value.code == "invalid"


def test_a_timed_window_under_default_or_core_is_hidden_naming_quiet():
    text = '[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = true\n'
    specs = make_specs()
    assert mini_plan(text)
    for keep in (lambda n: n != "n3ds_quiet",):
        error = refused("hidden", "n3ds_quiet", text=MINI.split("[[step]]")[0] + text, name="mini", registered={n for n in specs if keep(n)})
        assert "in the all group" in error.text


def test_a_timed_launch_passes_catch_false_whatever_is_written():
    text = MINI.split("[[step]]")[0].replace("revision = 1", "revision = 1\ncatch = true") + '[[step]]\ndo = "launch"\ntimed = true\n'
    assert dict(run_plan(text, "mini").main_steps[0].calls[1].args) == {"app": "testapp", "catch": False}


def test_a_long_step_is_a_segment_alone_and_each_boundary_adds_the_10_s_margin():
    text = 'do = "wait_change"\nregion = [0, 0, 10, 10]\ntimeout = 150'
    specs = make_specs()
    from threeds_mcp.server.deadlines import ToolBudget

    spec = specs["n3ds_wait_for_change"]
    specs["n3ds_wait_for_change"] = type(spec)("n3ds_wait_for_change", spec.fn, Kind.CONSOLE, "", ToolBudget.of(700.0))
    result = mini_plan(f'[[step]]\ndo = "launch"\n[[step]]\ndo = "context"\nname = "test_app"\n[[step]]\n{text}\n[[step]]\ndo = "home"\n', specs=specs)
    assert [p.segment for p in result.main_steps] == [0, 1, 2, 3]
    assert result.lease_required_s == result.total_budget_s + 3 * 10.0 + 2.0


def test_a_lease_above_the_guards_cap_is_refused_named():
    big = "".join('[[step]]\ndo = "sleep"\nseconds = 60\n' for _ in range(64))
    text = MINI.split("[[step]]")[0] + big
    # 64 minutes of sleeps fit; with max_run it is the 120-minute lease cap that matters, so lengthen with 3 recipes' worth
    result = run_plan(text, "mini")
    assert result.lease_required_s < 7200
    specs = make_specs()
    from threeds_mcp.server.deadlines import ToolBudget

    spec = specs["n3ds_press"]
    specs["n3ds_press"] = type(spec)("n3ds_press", spec.fn, Kind.CONSOLE, "", ToolBudget.of(1700.0))
    many = "".join('[[step]]\ndo = "press"\nbuttons = ["A"]\n' for _ in range(5))
    error = refused("invalid", "the guard grants at most 120", text=MINI.split("[[step]]")[0] + many, name="mini", specs=specs)
    assert "needs a lease of" in error.text and "min" in error.text


# ---------------------------------------------------------------- RECIPE_MISMATCH (the manifest)
def test_mismatch_app_and_title_id():
    refused("mismatch", "is not manifest", manifest=make_manifest(name="other"))
    refused("mismatch", "title_id", manifest=make_manifest(title_id="000400000F3DE701"), text=MINI, name="mini")
    assert run_plan(MINI, "mini", manifest=make_manifest(title_id=TESTAPP_TITLE_ID.lower()))  # case-insensitive


def test_mismatch_manifest_digest():
    pinned = MINI.replace("revision = 1", f'revision = 1\nmanifest_digest = "{"AB" * 32}"')
    assert run_plan(pinned, "mini", widening_digest="ab" * 32).widening_digest == "ab" * 32
    refused("mismatch", "widening digest is not the one", text=pinned, name="mini", widening_digest="cd" * 32)
    refused("mismatch", "not available to compare", text=pinned, name="mini")
    assert run_plan(MINI, "mini")  # no pin, no digest needed


def test_mismatch_a_symbol_or_log_the_manifest_does_not_list():
    def check(symbol):
        return MINI + f'[[step]]\ndo = "expect_memory"\nsymbol = "{symbol}"\ncheck = {{ op = "==", value = 1 }}\n'

    refused("mismatch", "symbol g_nope is not in the manifest", text=check("g_nope"), name="mini")
    refused("mismatch", "g_unsized has no declared size and type", text=check("g_unsized"), name="mini")
    close = MINI + '[[step]]\ndo = "close"\n'
    refused("mismatch", "is not in the manifest's logs", text=close + '[[step]]\ndo = "mark"\nlog = "sdmc:/3ds-mcp/testapp/other.csv"\n', name="mini")
    refused("mismatch", "is not in the manifest's logs", text=close + '[[step]]\ndo = "pull"\nlogs = ["sdmc:/3ds-mcp/other/x.txt"]\n', name="mini")
    # the manifest's spelling is used whatever the case of the recipe's
    ok = run_plan(close + f'[[step]]\ndo = "mark"\nlog = "{EDGES.replace("edges", "EDGES")}"\n', "mini")
    assert dict(ok.main_steps[-1].calls[0].args)["path"] == EDGES


def test_mismatch_build_needs_a_sized_char_or_bytes_symbol():
    build = MINI + '[[step]]\ndo = "build"\n'
    assert run_plan(build, "mini")  # g_build_id is char[64], size 64
    other = make_manifest(build_id_symbol="")
    refused("mismatch", "declares no build_id_symbol", text=build, name="mini", manifest=other)
    refused("mismatch", "not in the manifest", text=build, name="mini", manifest=make_manifest(build_id_symbol="g_gone"))
    no_size = make_manifest(symbols=(SymbolSpec("g_build_id", 0x11F1A8, None, ""),))
    refused("mismatch", "no declared size and type", text=build, name="mini", manifest=no_size)  # review M7: an address-only symbol
    wrong_type = make_manifest(symbols=(SymbolSpec("g_build_id", 0x11F1A8, 4, "u32"),))
    refused("mismatch", "other than char\\[n\\] or bytes", text=build, name="mini", manifest=wrong_type)
    as_bytes = make_manifest(symbols=(SymbolSpec("g_build_id", 0x11F1A8, 32, "bytes"),))
    assert run_plan(build, "mini", manifest=as_bytes)


def test_mismatch_probe_needs_a_manifest_probe():
    probe = MINI + '[[step]]\ndo = "expect_probe"\nwhat = "status"\n'
    assert run_plan(probe, "mini").main_steps[-1].calls[0].tool == "n3ds_probe_status"
    refused("mismatch", "declares no probe", text=probe, name="mini", manifest=make_manifest(probe=False))
    for what, tool in (("counters", "n3ds_probe_counters"), ("log", "n3ds_probe_log")):
        assert run_plan(MINI + f'[[step]]\ndo = "expect_probe"\nwhat = "{what}"\n', "mini").main_steps[-1].calls[0].tool == tool


@pytest.mark.parametrize("check,match", [
    ('{ op = "advances", gap_ms = 200 }', None),
    ('{ op = "==", value = 3 }', None),
    ('{ op = ">", value = 2.0 }', None),
    ('{ op = "==", value = "x" }', "must be a number"),
    ('{ op = "==", value = 1.5 }', "whole number"),
])
def test_mismatch_expect_memory_value_against_an_integer_symbol(check, match):
    text = MINI + f'[[step]]\ndo = "expect_memory"\nsymbol = "g_frame"\ncheck = {check}\n'
    if match is None:
        assert run_plan(text, "mini")
    else:
        refused("mismatch", match, text=text, name="mini")


def test_mismatch_expect_memory_against_text_and_bytes_symbols():
    def text(symbol, check):
        return MINI + f'[[step]]\ndo = "expect_memory"\nsymbol = "{symbol}"\ncheck = {check}\n'

    assert run_plan(text("g_build_id", '{ op = "==", value = "abc" }'), "mini")
    refused("mismatch", "must be text", text=text("g_build_id", '{ op = "==", value = 3 }'), name="mini")
    refused("mismatch", "only == and != apply", text=text("g_build_id", '{ op = "<", value = "a" }'), name="mini")
    refused("mismatch", "advances needs an integer", text=text("g_build_id", '{ op = "advances", gap_ms = 200 }'), name="mini")
    refused("mismatch", "advances needs an integer", text=text("g_shot", '{ op = "advances", gap_ms = 200 }'), name="mini")


def test_mismatch_a_list_path_must_lie_under_the_app_tree():
    head = MINI + '[[step]]\n'
    tail = '\n'
    assert run_plan(head + 'do = "list"\npath = "sdmc:/3ds-mcp/testapp/"' + tail, "mini")
    assert run_plan(head + 'do = "list"\npath = "sdmc:/3ds-mcp"' + tail, "mini")
    refused("mismatch", "not under sdmc:/3ds-mcp/", text=head + 'do = "list"\npath = "sdmc:/Nintendo 3DS"' + tail, name="mini")


# ---------------------------------------------------------------- RECIPE_HIDDEN (the server)
def test_hidden_when_a_tool_is_not_built():
    specs = make_specs(without=("n3ds_kill",))
    error = refused("hidden", "n3ds_kill is not built in this server", specs=specs)
    assert "step" in error.text


def test_hidden_when_a_flag_is_off_names_the_flag():
    flags = flags_of("gdb_attach", "vrun_titles")  # probe_files off
    probe = MINI + '[[step]]\ndo = "expect_probe"\nwhat = "status"\n'
    error = refused("hidden", "needs the flag probe_files", text=probe, name="mini", flags=flags)
    assert "n3ds_probe_status" in error.text
    refused("hidden", "needs the flag gdb_attach", text=MINI + '[[step]]\ndo = "build"\n', name="mini", flags=flags_of())


def test_hidden_by_the_tool_group_names_the_group():
    specs = make_specs()
    only = {n for n in specs if n != "n3ds_peek"}
    error = refused("hidden", "is not registered", text=MINI + '[[step]]\ndo = "build"\n', name="mini", registered=only)
    assert "in the default group" in error.text


def test_core_group_hides_a_default_and_an_all_tool():
    specs = make_specs()
    core = {"n3ds_press", "n3ds_exists", "n3ds_get", "n3ds_context", "n3ds_screenshot", "n3ds_sequence", "n3ds_touch", "n3ds_home"}
    refused("hidden", "n3ds_launch", registered=core)


def test_test_app_only_types_are_hidden_for_another_app():
    other = make_manifest(name="otherapp", title_id="000400000ABCDE00")
    clock = MINI.replace("testapp", "otherapp").replace(TESTAPP_TITLE_ID, "000400000ABCDE00") + '[[step]]\ndo = "clock"\n'
    refused("hidden", "the clock step exists for the test app only", text=clock, name="mini", manifest=other)
    assert run_plan(MINI + '[[step]]\ndo = "clock"\n', "mini")


def test_launch_and_catch_pass_the_resolved_catch():
    assert dict(run_plan(MINI, "mini").main_steps[0].calls[0].args) == {"app": "testapp", "catch": False}
    fin = '[[finally]]\ndo = "catch_end"\n'
    cat = run_plan(MINI + '[[step]]\ndo = "catch"\n' + fin, "mini")
    assert dict(cat.main_steps[-1].calls[0].args) == {"app": "testapp", "catch": True}
    assert dict(cat.final_steps[0].calls[0].args) == {"kill_if_stopped": False}
    on = run_plan(MINI.replace('do = "launch"', 'do = "launch"\ncatch = true') + fin, "mini")
    assert dict(on.main_steps[0].calls[0].args)["catch"] is True


def test_a_key_the_tool_lacks_is_hidden_not_dropped_silently():
    """Review 2 m4: the SDK's model drops an unknown key, so plan() compares keys with the wrapped signature."""
    specs = make_specs()
    spec = specs["n3ds_launch"]

    async def n3ds_launch(session, app: str = "testapp"): ...

    specs["n3ds_launch"] = type(spec)("n3ds_launch", n3ds_launch, Kind.CONSOLE, "", spec.budget, needs_gdb=True)
    with pytest.raises(RecipeError, match="n3ds_launch has no parameter 'catch'") as info:
        run_plan(MINI, "mini", specs=specs)
    assert info.value.code == "hidden"
    # a tool from before AMENDMENT-1 wave 1: no settle, image
    old = make_specs()
    spec = old["n3ds_wait_for_change"]

    async def n3ds_wait_for_change(session, region: list[int], timeout: float = 30.0): ...

    old["n3ds_wait_for_change"] = type(spec)("n3ds_wait_for_change", n3ds_wait_for_change, Kind.CONSOLE, "", spec.budget)
    wait = MINI + '[[step]]\ndo = "wait_change"\nregion = [0, 0, 10, 10]\nsettle = true\n'
    with pytest.raises(RecipeError, match="n3ds_wait_for_change has no parameter 'settle'") as info:
        run_plan(wait, "mini", specs=old)
    assert info.value.code == "hidden"
    assert run_plan(MINI + '[[step]]\ndo = "wait_change"\nregion = [0, 0, 10, 10]\n', "mini", specs=old)  # without the key it plans


def test_the_wrapped_signature_skips_the_session_parameter():
    specs = make_specs()
    assert tool_parameters(specs["n3ds_peek"]) == {"app", "names"}
    assert tool_parameters(specs["n3ds_screenshot"]) == {"which", "right_eye", "inline_all", "scale"}
    assert tool_parameters(specs["n3ds_home"]) == frozenset()
    assert plan_module.tool_parameters(specs["n3ds_camera_frame"]) == frozenset()  # SAFETY tools take the session first as well

    async def local(path: str): ...

    assert tool_parameters(type(specs["n3ds_get"])("n3ds_x", local, Kind.LOCAL)) == {"path"}


def test_a_registry_parameters_callable_replaces_the_default():
    seen = []

    def parameters(spec):
        seen.append(spec.name)
        return tool_parameters(spec)

    run_plan(MINI, "mini", parameters=parameters)
    assert "n3ds_launch" in seen and "n3ds_press" in seen


def test_camera_with_skip_if_hidden_is_planned_as_skipped_when_unregistered():
    text = MINI + '[[step]]\ndo = "camera"\nskip_if_hidden = true\n'
    specs = make_specs()
    skipped = run_plan(text, "mini", registered={n for n in specs if n != "n3ds_camera_frame"}).main_steps[-1]
    assert skipped.calls == () and skipped.budget_s == 0.0 and "not registered" in skipped.skipped
    shown = run_plan(text, "mini").main_steps[-1]
    assert shown.skipped == "" and shown.calls[0].tool == "n3ds_camera_frame"
    refused("hidden", "n3ds_camera_frame is not registered", text=MINI + '[[step]]\ndo = "camera"\n', name="mini",
            registered={n for n in specs if n != "n3ds_camera_frame"})


# ---------------------------------------------------------------- BAD_ARGUMENT: validate_args and the inputs
def test_each_step_passes_the_sdk_argument_check():
    class Rejecting:
        def __call__(self, spec, args):
            if spec.name == "n3ds_press":
                raise ValueError("buttons: not a list")
            return dict(args)

    with pytest.raises(RecipeError, match="n3ds_press: buttons: not a list") as info:
        run_plan(MINI, "mini", validate=Rejecting())
    assert info.value.code == "bad_argument" and "step 's2'" in info.value.text


def test_the_real_sdk_path_refuses_an_ill_typed_argument_and_the_plan_stores_what_the_body_receives():
    # a descriptor the tool's own annotation rejects: scale must be 1, 2 or 4 (the schema accepts the number 2 only)
    result = run_plan(MINI + '[[step]]\ndo = "screenshot"\nwhich = "both"\nscale = 2\n', "mini")
    assert dict(result.main_steps[-1].calls[0].args) == {"which": "both", "right_eye": False, "inline_all": False, "scale": 2}
    specs = make_specs()
    spec = specs["n3ds_press"]

    async def n3ds_press(session, buttons: int): ...  # a tool whose argument model rejects a list

    specs["n3ds_press"] = type(spec)("n3ds_press", n3ds_press, Kind.CONSOLE, "", spec.budget)
    with pytest.raises(RecipeError) as info:
        run_plan(MINI, "mini", specs=specs)
    assert info.value.code == "bad_argument" and "n3ds_press" in info.value.text


def test_inputs_given_are_substituted_and_checked():
    result = run_plan()
    assert result.inputs_checked
    for bad, match in (
        ({"cia": "/x/a.cia"}, "input 'build_id' .* is required"),
        ({**INPUTS, "extra": "1"}, "input 'extra' is not declared"),
        ({**INPUTS, "build_id": "has space"}, "a build id is 1 to 64"),
        ({**INPUTS, "build_id": "x" * 65}, "a build id is 1 to 64"),
        ({**INPUTS, "cia": "/x/a.bin"}, "a host path to a .cia file"),
        ({**INPUTS, "cia": ""}, "a host path"),
        ({**INPUTS, "cia": 3}, "must be text"),
    ):
        with pytest.raises(RecipeError, match=match) as info:
            run_plan(inputs=bad)
        assert info.value.code == "bad_argument"


def test_text_inputs_and_optional_inputs():
    recipe = parse_recipe("mini", (MINI.replace("[build]", '[inputs.t]\nkind = "text"\n[inputs.o]\nkind = "text"\nrequired = false\n[build]')).encode())
    values, checked = resolve_inputs(recipe, {"t": "hello"})
    assert values == {"t": "hello"} and checked
    for bad in ("", "x" * 201, "tab\there"):
        with pytest.raises(RecipeError, match="text is 1 to 200"):
            resolve_inputs(recipe, {"t": bad})
    with pytest.raises(RecipeError, match="required"):
        resolve_inputs(recipe, {})


def test_without_inputs_placeholders_stand_in_and_the_plan_says_so():
    result = run_plan(inputs=None)
    assert not result.inputs_checked
    assert any("placeholders" in note for note in result.notes)
    install = next(c for p in result.main_steps for c in p.calls if c.tool == "n3ds_title_install")
    assert dict(install.args)["path"].endswith(".cia")


def test_unused_inputs_and_an_unobserved_build_are_noted_not_refused():
    text = MINI.replace("[build]", '[inputs.t]\nkind = "text"\n[build]')
    notes = run_plan(text, "mini", inputs={"t": "x"}).notes
    assert any("input 't' is not used" in n for n in notes)
    assert any("PASS (build not identified)" in n for n in notes)
    any_build = MINI.replace('expect = "none"', 'expect = "any"')
    assert any("can only end UNPROVEN" in n for n in run_plan(any_build, "mini").notes)  # N2: a launch reports no build id yet
    with_build = any_build + '[[step]]\ndo = "build"\n'
    assert not any("can only end UNPROVEN" in n for n in run_plan(with_build, "mini").notes)
    no_obs = any_build.replace('do = "launch"', 'do = "context"\nname = "test_app"', 1)
    assert any("can only end UNPROVEN" in n for n in run_plan(no_obs, "mini").notes)


# ---------------------------------------------------------------- guard questions (PLAN 4.6.2)
def test_guard_questions():
    def asked(step, flags=None):
        text = MINI.split("[[step]]")[0] + f"[[step]]\n{step}\n"
        return run_plan(text, "mini", flags=flags).main_steps[-1].guard_question

    assert asked('do = "context"\nname = "test_app"') == ""  # gdb_attach on
    assert "confirm in the guard window" in asked('do = "context"\nname = "test_app"', flags=flags_of("probe_files", "vrun_titles"))
    assert "confirm in the guard window" in asked('do = "context"\nname = "home"')
    assert "guard window" in asked('do = "home"')
    assert asked('do = "press"\nbuttons = ["A"]') == ""
    assert asked('do = "ask_human"\nsay = "Is the cable in?"') == "asks you: Is the cable in?"


# ---------------------------------------------------------------- the held-step rule at plan time
def test_plan_re_checks_the_held_order_with_the_flag_as_it_stands():
    mark = MINI + f'[[step]]\ndo = "mark"\nlog = "{EDGES}"\n'
    recipe = parse_recipe("mini", mark.encode(), log_read_running=True)  # parsed with the flag on
    specs = make_specs()
    off = flags_of(*ALL_FLAGS)
    with pytest.raises(RecipeError, match="proven closed first"):
        plan(recipe, make_manifest(), specs, registered_for(specs, off), sdk_validator(), off, None)
    on = flags_of(*ALL_FLAGS, "log_read_running")
    result = plan(recipe, make_manifest(), specs, registered_for(specs, on), sdk_validator(), on, None)
    assert result.held_rule == "reported" and any("log_read_running is on" in n for n in result.notes)


def test_pull_all_is_always_held_when_the_manifest_lists_fsmatrix_csv():
    pull = MINI + '[[step]]\ndo = "pull"\nlogs = "all"\n'
    on = flags_of(*ALL_FLAGS, "log_read_running")
    recipe = parse_recipe("mini", pull.encode(), log_read_running=True)  # "all" cannot be expanded at parse time
    specs = make_specs()
    with pytest.raises(RecipeError, match="proven closed first"):
        plan(recipe, make_manifest(), specs, registered_for(specs, on), sdk_validator(), on, None)
    no_matrix = make_manifest(logs=LOGS[:3])
    assert plan(recipe, no_matrix, specs, registered_for(specs, on), sdk_validator(), on, None)


# ---------------------------------------------------------------- a loaded plan is deterministic
def test_planning_twice_gives_the_same_plan():
    assert run_plan() == run_plan()


# ---------------------------------------------------------------- the v5/v6 rules the K7-1 lane adds
TAIL_END = '[[finally]]\ndo = "catch_end"\n'
NO_KILL = flags_of("gdb_attach", "probe_files", "vrun_titles")


def catching(*steps: str, final: str = TAIL_END, **kw):
    body = "".join(f"[[step]]\n{s}\n" for s in steps)
    return run_plan(MINI + '[[step]]\ndo = "catch"\n' + body + final, "mini", **kw)


@pytest.mark.parametrize("step", ['do = "break"\nat = "mcp_break_target"', 'do = "watchpoint"\nvar = "g_frame"', 'do = "catch_end"\nkill_if_stopped = true'])
def test_s1_a_step_that_can_stop_the_catch_needs_gdb_kill(step):
    refused("flag_off", "gdb_kill", text=MINI + '[[step]]\ndo = "catch"\n[[step]]\n' + step + "\n" + TAIL_END, name="mini", flags=NO_KILL)
    assert catching(step).recipe.name == "mini"  # the same recipe plans with the flag on


def test_s1_a_watchpoint_off_and_a_plain_catch_end_need_no_flag():
    assert catching('do = "watchpoint"\nvar = "g_frame"\non = false', flags=NO_KILL)
    assert catching('do = "catch_end"', final='[[finally]]\ndo = "close"\n', flags=NO_KILL)


def test_s8_crash_check_plans_both_legs_and_prices_the_larger():
    step = run_plan(MINI + '[[step]]\ndo = "crash_check"\n', "mini").main_steps[-1]
    assert [c.tool for c in step.calls] == ["n3ds_catch_log", "n3ds_errf_check"]
    assert dict(step.calls[0].args) == {"kind": "stops", "tail": 200, "since": 0}
    assert step.budget_s == max(c.budget_s for c in step.calls) == step.calls[1].budget_s


def test_s3_a_drops_link_ask_human_needs_preflight_registered():
    text = MINI + '[[step]]\ndo = "ask_human"\nsay = "Pull the cable"\ndrops_link = true\n'
    specs = make_specs()
    ok = run_plan(text, "mini")
    assert ok.groups_needed == "all" and {"n3ds_catch_end", "n3ds_preflight"} <= set(ok.tools_called)
    error = refused("hidden", "n3ds_preflight", text=text, name="mini", registered={n for n in specs if n != "n3ds_preflight"})
    assert "in the all group" in error.text
    plain = run_plan(MINI + '[[step]]\ndo = "ask_human"\nsay = "Press the button"\n', "mini")
    assert plain.main_steps[-1].calls == ()
    assert plain.main_steps[-1].budget_s == 120.0 + 10.0  # the confirm at its cap: timeout_s + the reply margin


def test_k9b_override_and_script_plan_with_the_apps_name():
    fin = '[[finally]]\ndo = "override_clear"\n'
    over = run_plan(MINI + '[[step]]\ndo = "override"\nvalues = { slider = 40 }\n' + fin, "mini")
    assert dict(over.main_steps[-1].calls[0].args) == {"app": "testapp", "values": {"slider": 40}}
    assert dict(over.final_steps[0].calls[0].args) == {"app": "testapp"}
    text = MINI.replace("[build]", '[inputs.f]\nkind = "text"\n[build]') + '[[step]]\ndo = "script"\nfile = { input = "f" }\n'
    script = run_plan(text, "mini", inputs={"f": "run.bin"})
    assert dict(script.main_steps[-1].calls[0].args) == {"app": "testapp", "file": "run.bin"}


def test_audio_is_priced_by_the_tools_own_budget_not_a_constant():
    short = run_plan(MINI + '[[step]]\ndo = "audio"\nseconds = 2\n', "mini").main_steps[-1].budget_s
    long = run_plan(MINI + '[[step]]\ndo = "audio"\nseconds = 20\n', "mini").main_steps[-1].budget_s
    assert long - short == 18.0


def test_break_at_names_a_declared_function_never_a_data_symbol_or_an_undeclared_name():
    """K7-4 break: ``break.at`` is checked against the manifest's ``[break_at] names``, not against the data ``[symbol.*]`` table."""
    def brk(at: str) -> str:
        return MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "break"\nat = "{at}"\n' + TAIL_END

    assert run_plan(brk("mcp_break_target"), "mini")  # a declared function plans
    refused("mismatch", "g_frame is a data symbol", text=brk("g_frame"), name="mini")  # a data symbol is refused with a clear message
    refused("mismatch", "mcp_other is not declared", text=brk("mcp_other"), name="mini")  # an undeclared name is refused
    refused("mismatch", "is not declared", text=brk("mcp_break_target"), name="mini", manifest=make_manifest(break_names=()))


def test_watchpoint_var_names_must_be_manifest_symbols():
    for step in ('do = "watchpoint"\nvar = "g_nope"', 'do = "var"\nname = "g_nope"\ncheck = { op = "==", value = 1 }'):
        refused("mismatch", "g_nope is not in the manifest", text=MINI + '[[step]]\ndo = "catch"\n[[step]]\n' + step + "\n" + TAIL_END, name="mini")


def test_a_var_check_must_be_a_whole_number_on_a_1_2_4_or_8_byte_read():
    """K7-4 C3 S3: n3ds_var returns the raw unsigned integer, so a text or fractional value, or a read of another size, is a check-time error."""
    def var(name: str, check: str, extra: str = "") -> str:
        return MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "var"\nname = "{name}"\n{extra}check = {check}\n' + TAIL_END

    assert run_plan(var("g_frame", '{ op = ">", value = 0 }'), "mini")
    refused("mismatch", "whole number", text=var("g_frame", '{ op = "==", value = "ready" }'), name="mini")
    refused("mismatch", "whole number", text=var("g_frame", '{ op = "==", value = 1.5 }'), name="mini")
    refused("mismatch", "1, 2, 4 or 8 byte", text=var("g_shot", '{ op = ">", value = 0 }'), name="mini")
    assert run_plan(var("g_shot", '{ op = ">", value = 0 }', "length = 4\n"), "mini")  # a 4-byte slice of the 44-byte variable is fine


def test_a_var_check_sizes_the_read_as_n3ds_var_does_and_refuses_a_negative_value():
    """K7-4 tail S-A and N-B: the size is ``length or symbol.size - offset``; the compare is unsigned, so a negative value is refused."""
    def var(name: str, check: str, extra: str = "") -> str:
        return MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "var"\nname = "{name}"\n{extra}check = {check}\n' + TAIL_END

    refused("mismatch", "1, 2, 4 or 8 byte", text=var("g_frame", '{ op = ">", value = 0 }', "offset = 1\n"), name="mini")  # reads 3 bytes
    assert run_plan(var("g_shot", '{ op = ">", value = 0 }', "offset = 40\n"), "mini")  # reads the last 4 of 44
    assert run_plan(var("g_frame", '{ op = ">", value = 0 }', "length = 0\n"), "mini")  # 0 is the whole symbol
    refused("mismatch", "0 or more", text=var("g_frame", '{ op = ">", value = -1 }'), name="mini")
    refused("mismatch", "0 or more", text=var("g_frame", '{ op = "!=", value = -1 }'), name="mini")


# ---------------------------------------------------------------- D21: the kinds that are not built or not registered
UNBUILT = sorted(d for d, t in STEP_TYPES.items() if not t.built)
REFUSED = sorted((d, t.refused) for d, t in STEP_TYPES.items() if t.refused)


@pytest.mark.parametrize("do", UNBUILT)
def test_d21_an_unbuilt_kind_is_hidden_naming_its_tool(do):
    error = refused("hidden", STEP_TYPES[do].tools[0], text=MINI + f'[[step]]\ndo = "{do}"\nsome_key = 1\n', name="mini")
    assert do in error.text


@pytest.mark.parametrize("do,text", REFUSED)
def test_d21_a_refused_kind_is_invalid_with_its_text(do, text):
    with pytest.raises(RecipeError, match=text) as info:
        parse_recipe("mini", (MINI + f'[[step]]\ndo = "{do}"\n').encode())
    assert info.value.code == "invalid"


ONE_STEP = {
    "install": 'do = "install"\npath = { input = "c" }', "launch": 'do = "launch"', "close": 'do = "close"', "processes": 'do = "processes"',
    "context": 'do = "context"\nname = "test_app"', "press": 'do = "press"\nbuttons = ["A"]', "home": 'do = "home"',
    "override_clear": 'do = "override_clear"', "preflight": 'do = "preflight"', "crash_check": 'do = "crash_check"',
}


@pytest.mark.parametrize("do", sorted(ONE_STEP))
def test_d21_a_built_kind_whose_tool_is_not_registered_is_hidden_naming_it(do):
    text = MINI.replace("[build]", '[inputs.c]\nkind = "cia"\n[build]') + "[[step]]\n" + ONE_STEP[do] + "\n"
    specs = make_specs()
    tool = STEP_TYPES[do].tools[0]
    error = refused("hidden", tool, text=text, name="mini", inputs={"c": "/x/a.cia"}, registered={n for n in specs if n != tool})
    assert "step" in error.text


# ---------------------------------------------------------------- K7-1 fix round (Opus review S1, S2, S3, N5)
WINDOW = MINI + '[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = "w"\n[[step]]\ndo = "sleep"\nseconds = 2\ntimed = "w"\n'


def test_s1_a_timed_window_plans_its_quiet_open_and_close():
    import math

    got = run_plan(WINDOW, "mini")
    first, last = got.main_steps[-2], got.main_steps[-1]
    quiet = make_specs()["n3ds_quiet"]
    one = quiet.budget_for({"seconds": 0}).deadline_s + deadlines.RECIPE_STEP_OVERHEAD_S
    inner = sum(c.budget_s for c in first.calls[1:]) + last.budget_s - one  # the press and the sleep alone
    assert [c.tool for c in first.calls][:2] == ["n3ds_quiet", "n3ds_press"] and first.calls[0].args == {"seconds": math.ceil(inner) + 2}
    assert last.calls[-1].tool == "n3ds_quiet" and last.calls[-1].args == {"seconds": 0}
    assert "n3ds_quiet" in got.tools_called and got.groups_needed == "all"
    assert got.segment_steps(first.segment) == (first, last)
    assert got.segment_budget_s(first.segment) == first.budget_s + last.budget_s + got.finally_budget_s
    assert first.budget_s + last.budget_s == pytest.approx(inner + 2 * one)  # both quiet calls are priced


def test_s1_a_one_step_window_gets_both_quiet_calls_on_that_step():
    got = run_plan(MINI + '[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = true\n', "mini")
    assert [c.tool for c in got.main_steps[-1].calls] == ["n3ds_quiet", "n3ds_press", "n3ds_quiet"]



def test_s2_the_step_cap_counts_the_finally_reserve_at_its_edge(monkeypatch):
    text = MINI + '[[step]]\ndo = "sleep"\nseconds = 60\n[[finally]]\ndo = "close"\n'
    base = run_plan(text, "mini")
    biggest = max(p.budget_s for p in base.main_steps)
    edge = biggest + base.finally_budget_s
    monkeypatch.setattr(plan_module, "RECIPE_STEP_MAX_S", edge)
    assert run_plan(text, "mini")  # exactly the cap: allowed
    monkeypatch.setattr(plan_module, "RECIPE_STEP_MAX_S", edge - 0.5)
    refused("invalid", "finally reserve", text=text, name="mini")


def test_s2_the_window_cap_counts_the_finally_reserve_at_its_edge(monkeypatch):
    text = WINDOW + '[[finally]]\ndo = "close"\n'
    base = run_plan(text, "mini")
    window = sum(p.budget_s for p in base.segment_steps(base.main_steps[-1].segment))
    edge = window + base.finally_budget_s
    monkeypatch.setattr(plan_module, "RECIPE_STEP_MAX_S", edge)
    assert run_plan(text, "mini")
    monkeypatch.setattr(plan_module, "RECIPE_STEP_MAX_S", edge - 0.5)
    refused("invalid", "finally reserve", text=text, name="mini")


def test_s3_the_audio_seconds_bound_is_the_tools_own_cable_cap(monkeypatch):
    """K13b ruling 1: a recipe's audio step is the cable's (the room is K14's), so its bound is ``MAX_CABLE_SECONDS``, read at check time."""
    from threeds_mcp.screens import audio

    def text(seconds, extra=""):
        return MINI + f'[[step]]\ndo = "audio"\nseconds = {seconds}\n{extra}'

    assert parse_recipe("mini", text(300).encode())  # the cable's cap
    with pytest.raises(RecipeError, match="seconds"):
        parse_recipe("mini", text(300.5).encode())
    with pytest.raises(RecipeError):  # the room stays refused (K14's), and its own cap (30 s) is never the recipe's
        parse_recipe("mini", text(31, 'input = "room"\n').encode())
    monkeypatch.setattr(audio, "MAX_CABLE_SECONDS", 120.0)  # a retuned cap reaches recipes with no edit here
    with pytest.raises(RecipeError, match="seconds"):
        parse_recipe("mini", text(200).encode())


def test_s3_a_300_s_cable_step_fits_the_step_budget_with_the_real_audio_budget():
    from threeds_mcp.screens import audio
    from threeds_mcp.server.deadlines import RECIPE_STEP_MAX_S

    specs = make_specs()
    specs["n3ds_audio_capture"] = dataclasses.replace(specs["n3ds_audio_capture"], budget=audio.audio_budget)
    got = run_plan(MINI + '[[step]]\ndo = "audio"\nseconds = 300\n', "mini", specs=specs)
    assert got.main_steps[-1].budget_s >= 358.0 and got.main_steps[-1].budget_s < RECIPE_STEP_MAX_S


def test_n5_the_ask_human_default_timeout_is_the_named_constant(monkeypatch):
    text = MINI + '[[step]]\ndo = "ask_human"\nsay = "Press the button"\n'
    assert run_plan(text, "mini").main_steps[-1].budget_s == 130.0
    monkeypatch.setattr(plan_module, "ASK_HUMAN_TIMEOUT_DEFAULT_S", 40.0)
    assert run_plan(text, "mini").main_steps[-1].budget_s == 50.0


def test_n6_the_loader_listing_names_the_hidden_status():
    from threeds_mcp.recipes.loader import LoadEntry

    assert "hidden" in LoadEntry.__doc__


# ---------------------------------------------------------------- K7-1 N4 and ruling 4, built by K7-2b
def test_n4_crash_check_records_its_check_time_leg():
    """PLAN 4.6.1 v6: a live catch (opened, not yet ended) gives the catch leg; none gives the errf leg."""
    errf = run_plan(MINI + '[[step]]\ndo = "crash_check"\n', "mini").main_steps[-1]
    assert errf.crash_leg == "errf"
    live = catching('do = "crash_check"').main_steps[-1]
    assert live.crash_leg == "catch"
    ended = catching('do = "catch_end"', 'do = "crash_check"', final='[[finally]]\ndo = "close"\n').main_steps[-1]
    assert ended.crash_leg == "errf"
    assert run_plan(MINI, "mini").main_steps[0].crash_leg == ""  # other steps carry none


def test_n4_the_plan_records_both_finally_orders():
    """PLAN 4.7.1 v6: override_clear, catch_end, close, the rest (running or none); catch_end first for a stopped catch."""
    fin = '[[finally]]\ndo = "processes"\n[[finally]]\ndo = "close"\n[[finally]]\ndo = "override_clear"\n[[finally]]\ndo = "catch_end"\n'
    planned = run_plan(MINI + '[[step]]\ndo = "catch"\n' + fin, "mini")
    ids = {p.step.do: p.step.id for p in planned.final_steps}
    assert planned.finally_order == tuple(ids[d] for d in ("override_clear", "catch_end", "close", "processes"))
    assert planned.finally_order_stopped == tuple(ids[d] for d in ("catch_end", "override_clear", "close", "processes"))


def test_install_overrun_comes_from_the_link_tools_own_bounds():
    """K7-1 ruling 4: the install runs in an uncuttable link worker, so its overrun is one read wait plus one poll."""
    from threeds_mcp.link import client as link

    assert steps_module.INSTALL_OVERRUN_S == link.IO_TIMEOUT_S + link.POLL_S == 11.0
    assert STEP_TYPES["install"].overrun_s == steps_module.INSTALL_OVERRUN_S


def test_a_wait_global_step_plans_the_tool_call_and_prices_the_tools_bound_plus_the_shield():
    """K22-STEP: ``wait_global`` calls ``n3ds_wait_for_global`` with its fields; the price is the tool's bound (timeout + 4 RSP + halt, 22 s
    in the fake as in the server) plus the GDB shield and the step overhead, so it grows one for one with ``timeout_s``."""
    def wait(extra: str) -> str:
        return MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "wait_global"\nname = "g_frame"\n{extra}' + TAIL_END

    short = run_plan(wait("value = 3\ntimeout_s = 20\nop = \"ge\"\npoll_ms = 500\n"), "mini")
    step = short.main_steps[-1]
    assert step.calls[0].tool == "n3ds_wait_for_global"
    assert dict(step.calls[0].args) == {"symbol": "g_frame", "value": 3, "timeout_s": 20, "op": "ge", "poll_ms": 500}
    assert step.budget_s == 20 + 22 + steps_module.GDB_OVERRUN_S + deadlines.RECIPE_STEP_OVERHEAD_S
    long = run_plan(wait("value = 3\ntimeout_s = 50\n"), "mini").main_steps[-1].budget_s
    assert long - step.budget_s == 30
    assert run_plan(wait('op = "changed"\n'), "mini").main_steps[-1].calls[0].args["value"] == 0  # changed ignores the value


def test_a_wait_global_step_needs_a_manifest_symbol_and_a_value_unless_changed():
    def wait(extra: str) -> str:
        return MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "wait_global"\n{extra}' + TAIL_END

    refused("mismatch", "g_nope is not in the manifest", text=wait('name = "g_nope"\nvalue = 1\n'), name="mini")
    refused("invalid", "needs a value unless op is changed", text=wait('name = "g_frame"\n'), name="mini")


@pytest.mark.parametrize("extra, code, words", [
    ('name = "g_shot"\nvalue = 1\n', "mismatch", "reads 1, 2, 4 or 8 bytes; g_shot is 44"),
    ('name = "g_frame"\nvalue = -1\nop = "ge"\n', "invalid", "ge and le need a value of 0 or more"),
    ('name = "g_frame"\nvalue = -1\nop = "le"\n', "invalid", "ge and le need a value of 0 or more"),
    ('name = "g_frame"\nvalue = 4294967296\n', "mismatch", "does not fit g_frame's 4 byte"),
    ('name = "g_frame"\nvalue = -2147483649\n', "mismatch", "does not fit g_frame's 4 byte"),
])
def test_a_wait_global_step_the_tool_would_refuse_is_refused_at_plan_time(extra, code, words):
    """K22-STEP S2: as strict as ``var``: the symbol size, the sign for ge/le and the value's fit are checked before the launch."""
    text = MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "wait_global"\n{extra}' + TAIL_END
    refused(code, words, text=text, name="mini")


def test_a_wait_global_step_at_the_edges_of_the_symbol_size_still_plans():
    def wait(extra: str) -> str:
        return MINI + f'[[step]]\ndo = "catch"\n[[step]]\ndo = "wait_global"\nname = "g_frame"\n{extra}' + TAIL_END

    for extra in ("value = 4294967295\n", "value = -2147483648\n", 'value = 0\nop = "ge"\n', 'value = 99\nop = "changed"\n'):
        run_plan(wait(extra), "mini")


def test_the_test_doubles_wait_price_equals_the_real_wait_budget():
    """K22-STEP N2: the fake ``_wait_budget`` in the support module follows the real tool's budget at default calibration."""
    from pathlib import Path

    from tests.recipe_rf_support import _wait_budget
    from threeds_mcp.calibration import default_flags, default_params, Calibration
    from threeds_mcp.gdb.inspect import build_inspect_tools

    calibration = Calibration(path=Path("unused"), inert=True, reason="defaults", digest="", params=default_params(), flags=default_flags())
    real = next(spec for spec in build_inspect_tools(None, None, calibration) if spec.name == "n3ds_wait_for_global")
    for timeout in (1, 30, 120):
        args = {"timeout_s": timeout}
        assert _wait_budget(args).deadline_s == real.budget_for(args).deadline_s == timeout + 22


# ---------------------------------------------------------------- AT5b.1: wait_value and home_back
def _typed_manifest():
    base = make_manifest()
    return dataclasses.replace(base, symbols=(*base.symbols, SymbolSpec("g_score", 0x123000, 4, "i32"), SymbolSpec("g_flag", 0x123004, 1, "u8"),
                                              SymbolSpec("g_name", 0x123008, 8, "char[8]")))


def _wait_text(body: str) -> str:
    return MINI + f'[[step]]\ndo = "wait_value"\n{body}\n'


def test_wait_value_takes_a_negative_value_of_a_signed_symbol_and_never_sends_already_ok():
    got = run_plan(_wait_text('name = "g_score"\nop = "ge"\nvalue = -1\nalready_ok = true'), "mini", manifest=_typed_manifest())
    (call,) = got.main_steps[-1].calls
    assert call.tool == "n3ds_wait_value" and "already_ok" not in call.args
    assert {k: call.args[k] for k in ("app", "name", "op", "value")} == {"app": "testapp", "name": "g_score", "op": "ge", "value": -1}


@pytest.mark.parametrize("body, words", [
    ('name = "g_flag"\nvalue = 256', "does not fit"),
    ('name = "g_flag"\nop = "ge"\nvalue = -1', "does not fit"),
    ('name = "g_name"\nvalue = 1', "takes an integer symbol.*a hold with check op changed or same"),
    ('name = "g_shot"\nop = "changed"', "takes an integer symbol"),
])
def test_wait_value_refuses_at_plan_time_what_the_tool_would(body, words):
    refused("mismatch", words, text=_wait_text(body), name="mini", manifest=_typed_manifest())


def test_wait_value_needs_a_value_unless_changed():
    refused("invalid", "needs a value", text=_wait_text('name = "g_score"'), name="mini", manifest=_typed_manifest())
    assert run_plan(_wait_text('name = "g_score"\nop = "changed"'), "mini", manifest=_typed_manifest())


def test_home_back_asks_what_home_asks():
    got = run_plan(MINI + '[[step]]\ndo = "home_back"\naway_s = 5\n', "mini")
    step = got.main_steps[-1]
    assert dict(step.calls[0].args) == {"app": "testapp", "away_s": 5}
    assert step.guard_question == "n3ds_home_and_back asks you to confirm in the guard window (the home context)"


def test_the_ranges_the_step_table_copies_are_the_tools_own():
    from threeds_mcp.gdb import comeback, waitvalue

    assert steps_module.WAIT_VALUE_POLL_MS == (waitvalue.POLL_MS_MIN, waitvalue.POLL_MS_MAX)
    assert steps_module.AWAY_S == (comeback.AWAY_MIN_S, comeback.AWAY_MAX_S)


# ---------------------------------------------------------------- AT5b.2: hold
def _hold_text(body: str, ms: int = 2000) -> str:
    return MINI + f'[[step]]\ndo = "hold"\nsteps = [{{ buttons = ["A"], ms = {ms} }}, {{ touch = [10, 10], ms = 50 }}]\n{body}\n'


TWO_READS = 'samples = [{ ms = 500, read = ["g_frame"] }, { ms = 1500, read = ["g_frame"] }]\n'


def test_a_hold_plans_and_never_sends_its_check():
    got = run_plan(_hold_text(TWO_READS + 'check = { symbol = "g_frame", op = "changed" }'), "mini")
    (call,) = got.main_steps[-1].calls
    assert call.tool == "n3ds_hold" and "check" not in call.args and len(call.args["samples"]) == 2


@pytest.mark.parametrize("body, code, words", [
    ('check = { symbol = "g_frame", op = "==", value = 1 }', "invalid", "needs g_frame in at least 1"),
    ('samples = [{ ms = 500, read = ["g_frame"] }]\ncheck = { symbol = "g_frame", op = "same" }', "invalid", "at least 2"),
    (TWO_READS + 'check = { symbol = "g_frame", op = "==", value = "x" }', "mismatch", "must be a number"),
    ('samples = [{ ms = 500, read = ["g_nothing"] }]', "mismatch", "not in the manifest"),
    ('samples = [{ ms = 9000, read = ["g_frame"] }]', "invalid", "ms is a whole number"),
])
def test_a_hold_is_refused_at_plan_time(body, code, words):
    refused(code, words, text=_hold_text(body), name="mini")


def test_a_hold_over_the_manifests_max_hold_ms_is_refused_and_zero_means_no_plan_limit():
    refused("mismatch", "max_hold_ms is 1000", text=_hold_text(""), name="mini", manifest=make_manifest(max_hold_ms=1000))
    assert run_plan(_hold_text(""), "mini", manifest=make_manifest(max_hold_ms=0))


@pytest.mark.parametrize("step, words", [
    ('steps = [{ buttons = ["HOME"], ms = 100 }]', "HOME"),
    ('steps = [{ buttons = ["A"], ms = 2001 }]', "from 17 to 2000"),
    ('steps = [{ buttons = ["A"], ms = 100 }]\ncheck = { symbol = "g_frame", op = "same", value = 1 }', "takes no value"),
])
def test_a_bad_hold_step_does_not_parse(step, words):
    refused("invalid", words, text=MINI + f'[[step]]\ndo = "hold"\n{step}\n', name="mini")


@pytest.mark.parametrize("step, words", [
    ('steps = [{ ms = 2000 }]', "nothing is held"),
    ('steps = [{ cpad = [0, 0], ms = 2000 }]', "nothing is held"),
    ('steps = [{ buttons = ["A"], ms = 100 }, { ms = 1800 }]\nsamples = [{ ms = 700, read = ["g_frame"] }]',
     "sample 1 at 700 ms lies in no held stretch \\(held: 0-100 ms\\)"),
])
def test_a_hold_with_nothing_held_where_it_looks_is_not_planned(step, words):
    refused("invalid", words, text=MINI + f'[[step]]\ndo = "hold"\n{step}\n', name="mini")


@pytest.mark.parametrize("step, words", [
    ('steps = [{ buttons = ["L", "DOWN", "SELECT"], ms = 100 }]', "holds the menu combo DOWN\\+L\\+SELECT"),
    ('steps = [{ buttons = ["A"], ms = 2000 }]\nsamples = [{ ms = 500, read = ["g_wide"] }]', "g_wide: type u64 needs 8 bytes"),
])
def test_what_the_hold_tool_would_refuse_is_refused_at_plan_time(step, words):
    symbols = (*make_manifest().symbols, SymbolSpec("g_wide", 0x131000, 4, "u64"))
    refused("invalid", words, text=MINI + f'[[step]]\ndo = "hold"\n{step}\n', name="mini", manifest=make_manifest(symbols=symbols))


def test_a_launch_without_a_catch_is_noted_also_when_the_build_is_not_identified():
    caught = MINI.replace("[build]", "catch = true\n[build]", 1) + '[[finally]]\ndo = "catch_end"\n'
    any_build = MINI.replace('expect = "none"', 'expect = "any"')
    for text, noted in ((any_build, True), (MINI, True), (caught, False)):
        assert any("leaves no registers" in n for n in run_plan(text, "mini").notes) is noted


# ---------------------------------------------------------------- GAPS-1228: the author states that no app is open
@pytest.mark.parametrize("stated", [None, True, False])
def test_the_install_step_passes_apps_closed_true_only_when_the_author_states_it(stated):
    line = "" if stated is None else f"\napps_closed = {str(stated).lower()}"
    text = MINI.replace("[build]", '[inputs.c]\nkind = "cia"\n[build]') + "[[step]]\n" + ONE_STEP["install"] + line + "\n"
    args = run_plan(text, "mini", inputs={"c": "/x/a.cia"}).main_steps[-1].calls[0].args
    assert args["apps_closed"] is bool(stated)  # unstated is the tool's own default, false: nothing fills in a true
