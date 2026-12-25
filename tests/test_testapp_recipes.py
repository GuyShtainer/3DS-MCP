"""K7-4 Part B: the test app's shipped recipes (seven there, the soak recipe added by K23) (``recipes/testapp/recipes/*.toml``).

Each one loads through the real ``RecipeLoader``, plans against the real wired specs and the shipped ``app.toml`` facade,
and passes R14 (f) of the public check. The rules the brief names each have their own test below."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from tests.fakes.manifests import RECIPES
from tests.recipe_rf_support import ALL_FLAGS, TESTAPP_TITLE_ID, flags_of, sdk_validator, shipped_manifest
from tests.test_recipe_real_specs import INPUTS, real, shown  # noqa: F401  (``real`` is a fixture)
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.plan import plan, tool_parameters
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.server.groups import Group

ROOT = Path(__file__).resolve().parent.parent
FOLDER = RECIPES / "testapp" / "recipes"
NAMES = ("look", "smoke", "perf", "fail", "probe", "catch", "human", "soak")
GROUP = {"human": Group.DEFAULT}  # every other recipe plans under ``all`` (PLAN section 11)
EVIDENCE = "X"
FORMAT_MD = ROOT / "threeds_mcp" / "recipes" / "FORMAT.md"


def _flags(specs, *, without: str = ""):
    names = {*ALL_FLAGS, "log_read_running", *{f for s in specs.values() for f in s.required_flags}} - {without}
    return flags_of(*names)


def _loaded(name, tmp_path, specs):
    loader = RecipeLoader(RECIPES, tmp_path / "state", log_read_running=_flags(specs)("log_read_running"))
    return loader.find("testapp", name)


def _plan(name, specs, tmp_path, *, group=None, without=""):
    found = _loaded(name, tmp_path, specs)
    flags = _flags(specs, without=without)
    inputs = {k: v for k, v in INPUTS.items() if k in found.recipe.inputs}
    return plan(found.recipe, shipped_manifest(), specs, shown(specs, group or GROUP.get(name, Group.ALL)),
                sdk_validator(), flags, inputs, parameters=tool_parameters)


def _walk(node):
    """Every (key, value) pair of a parsed TOML document, tables and arrays included."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _data(name):
    return tomllib.loads((FOLDER / f"{name}.toml").read_text())


def test_the_folder_holds_exactly_the_shipped_recipes():
    assert sorted(p.stem for p in FOLDER.glob("*.toml")) == sorted(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_each_recipe_loads_clean_through_the_real_loader(name, tmp_path, real):
    found = _loaded(name, tmp_path, real)
    assert (found.source, found.recipe.name, found.recipe.app, found.recipe.revision) == ("repo", name, "testapp", 2 if name == "probe" else 1)
    assert found.recipe.title_id == TESTAPP_TITLE_ID
    listing = [e for e in RecipeLoader(RECIPES, tmp_path / "state").listing() if e.name == name]
    assert [e.status for e in listing] == ["ok"], listing


@pytest.mark.parametrize("name", NAMES)
def test_each_recipe_plans_against_the_real_specs_under_its_group(name, tmp_path, real):
    got = _plan(name, real, tmp_path)
    assert got.groups_needed == GROUP.get(name, Group.ALL).value
    assert "n3ds_kill" in got.tools_called  # every recipe ends with a close
    if name == "smoke":
        assert "n3ds_title_install" in got.tools_called
    else:
        assert "n3ds_title_install" not in got.tools_called
    assert ("n3ds_quiet" in got.tools_called) == (name == "perf")


@pytest.mark.parametrize("name", ("look", "catch"))
def test_look_and_catch_are_hidden_under_the_default_group(name, tmp_path, real):
    with pytest.raises(RecipeError) as info:
        _plan(name, real, tmp_path, group=Group.DEFAULT)
    assert info.value.code == "hidden"


@pytest.mark.parametrize("name", NAMES)
def test_each_finally_fits_the_300_s_cap_and_look_smoke_fail_are_above_180(name, tmp_path, real):
    got = _plan(name, real, tmp_path)
    assert 0 < got.finally_budget_s <= 300.0
    if name in ("look", "smoke", "fail"):
        assert got.finally_budget_s > 180.0, "a finally this long needs the 300 s cap (K7-4 A1)"


def test_catch_is_refused_flag_off_naming_gdb_kill(tmp_path, real):
    """K7-4 break: the break pair on the never-called function is what makes catch need gdb_kill (a break needs it)."""
    with pytest.raises(RecipeError, match="gdb_kill") as info:
        _plan("catch", real, tmp_path, without="gdb_kill")
    assert info.value.code == "flag_off"


def test_every_shipped_break_at_is_a_declared_function_and_never_a_data_symbol_of_app_toml():
    app = tomllib.loads((RECIPES / "testapp" / "app.toml").read_text())
    data_symbols, functions = set(app["symbol"]), set(app["break_at"]["names"])
    assert functions and not functions & data_symbols  # n3ds_break takes a function only
    breaks = [step for name in NAMES for step in _data(name)["step"] if step["do"] == "break"]
    assert breaks, "the catch recipe breaks on the never-called function"
    for step in breaks:
        assert step["at"] in functions and step["at"] not in data_symbols, step


def _break_source_check(names: list[str], source: str) -> None:
    """Each declared break name is defined as a function in ``source`` and its only call sits behind the ``g_mode`` guard."""
    lines = source.splitlines()
    for name in names:
        assert re.search(rf"\b(?:void|int)\s+{re.escape(name)}\s*\(\s*void\s*\)\s*\{{", source), f"{name} is not defined"
        calls = [i for i, line in enumerate(lines) if re.search(rf"\b{re.escape(name)}\s*\(", line) and not re.search(rf"\b(?:void|int)\s+{re.escape(name)}\s*\(", line)]
        assert len(calls) == 1, f"{name}: {len(calls)} call sites"
        assert "g_mode" in lines[calls[0] - 1], f"{name} is called outside the g_mode guard"


def test_every_break_at_name_is_defined_in_the_test_app_and_called_only_behind_the_g_mode_guard():
    """N1: a rename in main.c or app.toml leaves the other stale; the hardware run would be REFUSED at the break step."""
    names = tomllib.loads((RECIPES / "testapp" / "app.toml").read_text())["break_at"]["names"]
    source = (ROOT / "testapp" / "source" / "main.c").read_text()
    assert names
    _break_source_check(names, source)
    renamed = [n + "_x" for n in names]  # fail-without: a name that main.c does not define is refused
    with pytest.raises(AssertionError, match="is not defined"):
        _break_source_check(renamed, source)
    with pytest.raises(AssertionError, match="outside the g_mode guard"):  # a second guard-free call is refused too
        _break_source_check(names, source.replace("if (g_mode > MODE_3D) {", "if (1) {"))


def test_the_makefile_build_record_sed_reads_back_what_the_build_id_printf_writes():
    """K7-4 C3 S2: build-record's sed must match the printf that writes build_id.c (a drift makes every build id empty)."""
    lines = (ROOT / "testapp" / "Makefile").read_text().splitlines()
    printf = next(line for line in lines if "printf 'const char g_build_id[" in line)
    sed = next(line for line in lines if "id=$$(sed -n 's/" in line)
    written = re.search(r"printf '(const char g_build_id\[[^']*\] = \"%s\";)\\n'", printf)
    found = re.search(r"sed -n 's/(.*)/\\1/p'", sed)
    assert written and found, (printf, sed)
    sample = "0123abc-20261202T020000Z+fsmatrix"
    text = written.group(1).replace("%s", sample)
    pattern = found.group(1).replace(r"\(", "(").replace(r"\)", ")")  # sed's basic regex groups with \( \); [ ] ( ) otherwise match as written
    got = re.fullmatch(pattern, text)
    assert got and got.group(1) == sample, (pattern, text)


def test_catch_finally_ends_the_catch_without_kill_if_stopped():
    finals = _data("catch")["finally"]
    assert [f["do"] for f in finals] == ["catch_end", "close"]
    assert "kill_if_stopped" not in finals[0]
    assert not any("kill_if_stopped" in s for s in _data("catch")["step"])


@pytest.mark.parametrize("name", NAMES)
def test_no_recipe_carries_a_console_key(name):
    assert "console" not in {k for k, _ in _walk(_data(name))}


FORBIDDEN_DO = {"override", "override_clear", "script", "health", "audio", "kit_save"}
FORBIDDEN_KEYS = {"drops_link", "diff", "console"}


@pytest.mark.parametrize("name", NAMES)
def test_no_recipe_uses_a_forbidden_kind_or_key(name):
    data = _data(name)
    steps = [*data.get("step", []), *data.get("finally", []), *[s for block in data.get("repeat", []) for s in block.get("step", [])]]  # N8: the repeat body too
    assert not FORBIDDEN_DO & {s["do"] for s in steps}
    assert not FORBIDDEN_KEYS & {k for k, _ in _walk(data)}
    assert data["title_id"] == TESTAPP_TITLE_ID


@pytest.mark.parametrize("name", NAMES)
def test_a_recipe_with_a_build_rule_never_notes_it_can_only_end_unproven(name, tmp_path, real):
    """N3 held by A2: only ``expect = "none"`` recipes may be unprovable; the rest observe a build."""
    got = _plan(name, real, tmp_path)
    expect = got.recipe.build.expect
    notes = " ".join(got.notes)
    if expect != "none":
        assert "can only end UNPROVEN" not in notes, (name, notes)
    assert (expect == "none") == (name in ("catch", "human", "soak")), (name, expect)


def test_the_evidence_key_is_x_everywhere_and_never_y():
    for name in ("look", "smoke", "fail"):
        data = _data(name)
        presses = [s["buttons"] for s in data["step"] if s["do"] == "press"]
        counts = [s["check"]["csv_count"]["where"]["input"] for s in data["step"]
                  if s["do"] == "expect_log" and "csv_count" in s["check"]]
        assert presses == [[EVIDENCE]] and counts == [EVIDENCE], name
        checks = [s["check"] for s in data["step"] if s["do"] == "expect_log" and "csv_count" in s["check"]]
        assert checks == [{"csv_count": {"where": {"input": EVIDENCE, "edge": "down"}, "op": "==", "value": 1}}], name
        assert "evidence key is X" in (FOLDER / f"{name}.toml").read_text()
    assert "## Evidence key" in FORMAT_MD.read_text()


def test_perf_counts_sixty_a_presses_in_one_timed_window():
    steps = _data("perf")["step"]
    window = [s for s in steps if s.get("timed") == "w"]
    assert [s["do"] for s in window].count("sequence") == 6 and [s["do"] for s in window].count("sleep") == 5
    assert all(len([x for x in s["steps"] if x["buttons"] == ["A"]]) == 10 for s in window if s["do"] == "sequence")
    count = next(s for s in steps if s["do"] == "expect_log")["check"]["csv_count"]
    assert (count["where"], count["value"]) == ({"input": "A", "edge": "down"}, 60)


def test_fail_is_look_plus_one_check_that_must_fail():
    look, fail = _data("look")["step"], _data("fail")["step"]
    extra = [s for s in fail if s not in look]
    assert extra == [{"do": "expect_memory", "symbol": "g_frame", "check": {"op": "==", "value": 0}}]
    assert fail[[s["do"] for s in fail].index("screenshot") + 1] == extra[0]


# ---------------------------------------------------------------- R14 (f) of the public check
def _r14(tmp_path, files):
    lst = tmp_path / "list.txt"
    lst.write_text("".join(f"{path}\t{content}\n" for path, content in files))
    cmd = ["python3", "-I", str(ROOT / "tools" / "r14_recipes.py"), "--recipes", str(ROOT / "tools" / "r14_kinds.txt"),
           str(ROOT / "tools" / "own_title_ids.txt"), str(lst)]
    return subprocess.run(cmd, capture_output=True, text=True)


def _shipped_list():
    manifest = [("recipes/testapp/app.toml", RECIPES / "testapp" / "app.toml")]
    return manifest + [(f"recipes/testapp/recipes/{n}.toml", FOLDER / f"{n}.toml") for n in NAMES]


def test_r14_f_passes_on_the_shipped_files(tmp_path):
    done = _r14(tmp_path, _shipped_list())
    assert done.returncode == 0, done.stdout + done.stderr


def test_r14_f_refuses_the_catch_recipe_under_a_title_id_that_is_not_own(tmp_path):
    text = (FOLDER / "catch.toml").read_text()
    assert 'title_id = "000400000F3DE700"' in text and 'do = "break"' in text
    copy = tmp_path / "catch.toml"
    made_up = "000400000ABCDE00"  # a listed fake id (tools/r14_fake_ids.txt), not a real title's
    copy.write_text(text.replace("000400000F3DE700", made_up))
    done = _r14(tmp_path, [("recipes/testapp/app.toml", RECIPES / "testapp" / "app.toml"),
                           ("recipes/testapp/recipes/catch.toml", copy)])
    assert done.returncode == 1 and "recipes/testapp/recipes/catch.toml" in done.stdout, done.stdout + done.stderr


# ---- K23: the soak recipe, priced with the REAL tools (review S1, ruling 4) -------------------------------------------
def _plan_text(text, specs):
    from threeds_mcp.recipes.schema import parse_recipe  # noqa: PLC0415

    flags = _flags(specs)
    recipe = parse_recipe("soak", text.encode(), log_read_running=flags("log_read_running"))
    return plan(recipe, shipped_manifest(), specs, shown(specs, Group.ALL), sdk_validator(), flags, {}, parameters=tool_parameters)


def test_the_soak_recipe_is_priced_by_the_real_probe_hang_and_preflight_budgets(tmp_path, real):
    """No fake budgets: pass 0 (probe, hang and preflight) costs 202.5 s and the others (probe and hang) 163 s, both over every_s = 60, so
    each pass "may be late"; every call fits the 600 s cap and the lease fits ``LEASE_MAX_MINUTES``. These figures move with the real tools.
    The lease is 1447.5 s: it was 1363.5 s until the ``n3ds_kill`` budget took a second close and a HOME press (+42 s, m5, LF-7c1), and 1405.5 s until the ``n3ds_catch_end`` budget was re-derived from its real exchanges and close route (+42 s, LF-9)."""
    got = _plan("soak", real, tmp_path)
    rep = got.repeat
    assert rep is not None and (rep.times, rep.every_s) == (5, 60)
    assert rep.pass_worst_s == pytest.approx((202.5, 163.0, 163.0, 163.0, 163.0))
    assert rep.late_risk == (0, 1, 2, 3, 4) and any("may be late" in n for n in got.notes)
    assert all(rep.every_s + w + got.finally_budget_s <= 600 for w in rep.pass_worst_s)
    assert got.lease_required_s == pytest.approx(1447.5) and got.lease_required_s <= 120 * 60
    assert {"n3ds_probe_counters", "n3ds_hang_check", "n3ds_preflight", "n3ds_soak_summary"} <= set(got.tools_called)


def test_the_hp2_1_shape_at_default_calibration_is_not_plannable_with_the_real_tools(tmp_path, real):
    """Review S1: 40 passes of 90 s with a shot and the battery every fifth is RECIPE_INVALID before calibration (a pass call over 600 s)."""
    text = (FOLDER / "soak.toml").read_text().replace("times = 5", "times = 40").replace("every_s = 60", "every_s = 90")
    text = text.replace('[[repeat.step]]\ndo = "preflight"', '[[repeat.step]]\ndo = "screenshot"\nevery = 5\n[[repeat.step]]\ndo = "preflight"')
    with pytest.raises(RecipeError) as info:
        _plan_text(text, real)
    assert info.value.code == "invalid" and "a call holds 600 s" in str(info.value)


def test_the_emulator_still_launches_look_and_the_probe_recipe_catches_a_crash(tmp_path, real):
    """NOHANDS C: with a catch the emulator would skip the launch of ``look``, its shipped example; ``probe`` is a console recipe."""
    from threeds_mcp.recipes.backend_emu import skip_unsupported  # noqa: PLC0415

    marked, _ = skip_unsupported(_plan("look", real, tmp_path))
    assert [p.skipped for p in marked.steps if p.step.do == "launch"] == [""]
    launch = next(c for p in _plan("probe", real, tmp_path).main_steps for c in p.calls if c.tool == "n3ds_launch")
    assert dict(launch.args)["catch"] is True
