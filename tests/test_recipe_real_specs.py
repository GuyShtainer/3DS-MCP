"""K7-1 fix round (Opus review S1, N2, N8): recipes planned against the REAL wired specs and tool groups, not the fakes."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.recipe_rf_support import ALL_FLAGS, MINI, SMOKE, TESTAPP_TITLE_ID, flags_of, make_manifest, sdk_validator, shipped_manifest
from threeds_mcp.config import ConsoleConfig, config_dir, write_console_config
from threeds_mcp.manifests.schema import SymbolSpec
from threeds_mcp.recipes.plan import plan, tool_parameters
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.recipes.steps import STEP_TYPES
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.groups import Group, ToolSelection
from threeds_mcp.server.wiring import build_wiring

IDENT = ServerIdentity(4711, "test", "KQZT")
INPUTS = {"cia": "/work/build/testapp.cia", "build_id": "20261102-abc"}
HEADER = MINI.split("[[step]]")[0]


async def _no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


@pytest.fixture
def real():
    """The real wiring (every lane's specs) around a loopback console.toml: the registry's own spec table."""
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    registry, _ = app.assemble_wiring(build_wiring(neutral=_no_neutral), identity=IDENT)
    return registry._specs  # noqa: SLF001


def shown(specs, group: Group) -> set[str]:
    selection = ToolSelection(group, "test")
    return {name for name in specs if selection.shows(name)}


def run(specs, text, name="mini", group=Group.ALL, inputs=None, manifest=None):
    flags = flags_of(*ALL_FLAGS, "log_read_running", *{f for spec in specs.values() for f in spec.required_flags})  # every flag the real specs name: on
    recipe = parse_recipe(name, text.encode(), log_read_running=flags("log_read_running"))
    return plan(recipe, manifest or make_manifest(), specs, shown(specs, group), sdk_validator(), flags, inputs or {}, parameters=tool_parameters)


WINDOW = HEADER + '[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = "w"\n[[step]]\ndo = "sleep"\nseconds = 2\ntimed = "w"\n'
DROPS = HEADER + '[[step]]\ndo = "ask_human"\nsay = "Pull the cable"\ndrops_link = true\n'


def test_s1_a_press_and_sleep_window_lists_quiet_and_needs_all_against_the_real_specs(real):
    got = run(real, WINDOW)
    assert "n3ds_quiet" in got.tools_called and got.groups_needed == "all"
    first, last = got.main_steps[-2], got.main_steps[-1]
    assert first.calls[0].tool == "n3ds_quiet" and first.calls[0].args["seconds"] > 0
    assert last.calls[-1].tool == "n3ds_quiet" and last.calls[-1].args == {"seconds": 0}
    for group in (Group.CORE, Group.DEFAULT):
        with pytest.raises(RecipeError, match="n3ds_quiet") as info:
            run(real, WINDOW, group=group)
        assert info.value.code == "hidden"


@pytest.mark.parametrize("group", [Group.CORE, Group.DEFAULT])
def test_n2_a_drops_link_ask_human_names_preflight_under_the_real_core_and_default_groups(real, group):
    with pytest.raises(RecipeError, match="n3ds_preflight") as info:
        run(real, DROPS, group=group)
    assert info.value.code == "hidden"
    assert run(real, DROPS).groups_needed == "all"


# one step per built kind that SMOKE does not already carry; each planned alone against the real specs
EXTRA = {
    "catch": ('do = "catch"', '[[finally]]\ndo = "catch_end"\n'),
    "catch_end": ('do = "catch"\n[[step]]\ndo = "catch_end"', '[[finally]]\ndo = "catch_end"\n'),
    "processes": ('do = "processes"', ""),
    "context": ('do = "context"\nname = "test_app"', ""),
    "sequence": ('do = "sequence"\nsteps = [{ buttons = ["A"], ms = 100 }]', ""),
    "touch": ('do = "touch"\nx = 10\ny = 10', ""),
    "swipe": ('do = "swipe"\nx0 = 10\ny0 = 10\nx1 = 50\ny1 = 50\nms = 300', ""),
    "expect_screen": ('do = "expect_screen"\ntemplate = "title_screen"', ""),
    "home": ('do = "home"', ""),
    "home_back": ('do = "home_back"\naway_s = 5', ""),
    "hold": ('do = "hold"\nsteps = [{ buttons = ["A"], ms = 500 }]', ""),
    "wait_value": ('do = "wait_value"\nname = "g_frame"\nvalue = 1', ""),
    "health": ('do = "health"', ""),
    "sleep": ('do = "sleep"\nseconds = 2', ""),
    "list": ('do = "list"\npath = "sdmc:/3ds-mcp/testapp/"', ""),
    "save_copy": ('do = "save_copy"', ""),
    "camera": ('do = "camera"', ""),
    "crash_check": ('do = "crash_check"', ""),
    "preflight": ('do = "preflight"', ""),
    "ask_human": ('do = "ask_human"\nsay = "Press the button"', ""),
    "expect_probe": ('do = "expect_probe"\nwhat = "status"', ""),
    "hang": ('do = "catch"\n[[step]]\ndo = "hang"', '[[finally]]\ndo = "catch_end"\n'),
    "break": ('do = "catch"\n[[step]]\ndo = "break"\nat = "mcp_break_target"', '[[finally]]\ndo = "catch_end"\n'),
    "watchpoint": ('do = "catch"\n[[step]]\ndo = "watchpoint"\nvar = "g_frame"', '[[finally]]\ndo = "catch_end"\n'),
    "var": ('do = "catch"\n[[step]]\ndo = "var"\nname = "g_frame"\ncheck = { op = "==", value = 1 }', '[[finally]]\ndo = "catch_end"\n'),
    "override": ('do = "override"\nvalues = { slider = 40 }', '[[finally]]\ndo = "override_clear"\n'),
    "override_clear": ('do = "override_clear"', ""),
    "audio": ('do = "audio"\nseconds = 5', ""),
    "net_fixture": ('do = "net_fixture"\nscript = "basic"', ""),
    "expect_net": ('do = "net_fixture"\nscript = "basic"\n[[step]]\ndo = "expect_net"\nservice = "api"', ""),
    "soak_summary": ('do = "soak_summary"', ""),
    "picture": ('do = "picture"\nqr_text = "hello"\nseconds = 5', ""),
    "sound": ('do = "sound"\ntone_hz = 440\nseconds = 2', ""),
    "wait_global": ('do = "catch"\n[[step]]\ndo = "wait_global"\nname = "g_frame"\nvalue = 1\ntimeout_s = 10', '[[finally]]\ndo = "catch_end"\n'),
}


NET_KINDS = ("net_fixture", "expect_net")
NET_MANIFEST = make_manifest(net_address_file="sdmc:/3ds-mcp/testapp/net.txt")


def test_n8_every_built_kind_plans_against_the_real_wired_specs(real):
    """The recipe SMOKE plus one step per remaining built kind."""
    smoke = run(real, SMOKE, name="smoke", inputs=INPUTS)
    carried = {p.step.do for p in smoke.steps}
    built = {d for d, t in STEP_TYPES.items() if t.built and not t.refused}
    assert not (built - carried - set(EXTRA)) - {"script", "reset", "threedsx"}, built - carried - set(EXTRA)
    for kind, (step, final) in EXTRA.items():
        # a net recipe's fixture step goes before the first launch, so it cannot follow MINI's; only its manifest has a net key
        base, manifest = (HEADER, NET_MANIFEST) if kind in NET_KINDS else (MINI, None)
        got = run(real, base + f"[[step]]\n{step}\n{final}", manifest=manifest)
        assert got.main_steps[-1].budget_s >= 0 and got.tools_called, kind
    text = MINI.replace("[build]", '[inputs.f]\nkind = "text"\n[build]') + '[[step]]\ndo = "script"\nfile = { input = "f" }\n'
    assert run(real, text, inputs={"f": "/work/script.bin"}).tools_called


IRREV = MINI.replace("[build]", 'needs = ["irreversible"]\n[inputs.f]\nkind = "text"\n[build]')


def test_n8_reset_and_threedsx_plan_against_the_real_wired_specs_under_the_irreversible_guard(real):
    """A3: the two irreversible kinds the SMOKE does not carry (they need ``needs = ["irreversible"]``)."""
    (config_dir() / "profiles").mkdir()
    (config_dir() / "profiles" / "p1.toml").write_text('app = "testapp"\n', encoding="utf-8")
    got = run(real, IRREV + '[[step]]\ndo = "reset"\nprofile = "p1"\n', inputs={"f": "x"})
    assert got.steps[-1].calls[0].tool == "n3ds_reset_to" and got.steps[-1].calls[0].args == {"profile": "p1", "app": "testapp"}
    got = run(real, IRREV + '[[step]]\ndo = "threedsx"\nfile = { input = "f" }\n', inputs={"f": "/work/tool.3dsx"})
    call = got.steps[-1].calls[0]
    assert call.tool == "n3ds_3dsx_run" and call.args["route"] == "3dslink" and call.args["local_file"] == "/work/tool.3dsx"


# ---------------------------------------------------------------- AT5b: the worked example of FORMAT.md, planned
FORMAT_MD = Path(__file__).resolve().parents[1] / "threeds_mcp" / "recipes" / "FORMAT.md"


def test_the_worked_example_of_format_md_plans_against_the_real_specs(real):
    """Read from the file, so it cannot go stale: the app `demo` is invented, its title id a listed fake."""
    text = next(block for block in re.findall(r"```toml\n(.*?)```", FORMAT_MD.read_text(), re.S) if "format = 1" in block)
    manifest = make_manifest(
        name="demo", title_id="000400000F3DE7E0", process_name="demoapp", max_hold_ms=9800,
        logs=("sdmc:/3ds-mcp/demo/speed.txt",),
        symbols=(SymbolSpec("g_score", 0x121000, 4, "u32"), SymbolSpec("g_build_id", 0x11F1A8, 64, "char[64]")),
    )  # fmt: skip
    flags = flags_of(*ALL_FLAGS, "log_read_running", *{f for spec in real.values() for f in spec.required_flags})
    recipe = parse_recipe("speed", text.encode(), log_read_running=True)
    got = plan(recipe, manifest, real, shown(real, Group.ALL), sdk_validator(), flags, {}, parameters=tool_parameters)
    kinds = [p.step.do for p in got.main_steps]
    assert kinds == ["launch", "screenshot", "build", "hold"] + ["mark", "hold", "expect_log"] * 2
    holds = [p.step for p in got.main_steps if p.step.do == "hold"]
    assert [sum(s["ms"] for s in h.params["steps"]) for h in holds] == [5000, 9500, 9500]
    assert [bool(h.params.get("samples")) for h in holds] == [True, False, False]


# ---------------------------------------------------------------- K7-4 A1: the finally cap is 300 s
FINALLY_CLOSE_PULL = '[[finally]]\ndo = "close"\n[[finally]]\ndo = "pull"\nlogs = "all"\n'


def test_s4_the_look_finally_close_and_pull_all_plans_at_the_300_s_cap(real):
    """close + pull of the four test-app logs is above the old 180 s and under the 300 s cap (Guy, mcp-307)."""
    got = run(real, MINI + FINALLY_CLOSE_PULL)
    assert 180.0 < got.finally_budget_s <= 300.0


def test_a_finally_just_over_300_s_is_refused(real):
    pulls = '[[finally]]\ndo = "pull"\nlogs = "all"\n' * 6
    with pytest.raises(RecipeError, match="cap is 300 s") as info:
        run(real, MINI + FINALLY_CLOSE_PULL + pulls)
    assert info.value.code == "invalid"


# ---------------------------------------------------------------- K7-4 A3: the shipped app.toml sizes g_build_id
def test_a_build_step_plans_against_the_shipped_app_toml(real):
    """Without ``size`` on ``[symbol.g_build_id]`` a ``build`` step is RECIPE_MISMATCH "has no size" (plan.py)."""
    manifest = shipped_manifest()
    symbol = next(s for s in manifest.symbols if s.name == "g_build_id")
    assert (symbol.size, symbol.type) == (64, "char[64]")
    flags = flags_of(*ALL_FLAGS, "log_read_running", *{f for spec in real.values() for f in spec.required_flags})
    recipe = parse_recipe("mini", (MINI + '[[step]]\ndo = "build"\n').encode(), log_read_running=flags("log_read_running"))
    got = plan(recipe, manifest, real, shown(real, Group.ALL), sdk_validator(), flags, {}, parameters=tool_parameters)
    assert "n3ds_peek" in got.tools_called


# ---------------------------------------------------------------- K15: the picture and sound steps are real LOCAL H steps
def test_k15_picture_and_sound_plan_their_tools_against_the_real_specs(real):
    got = run(real, MINI + '[[step]]\ndo = "picture"\nqr_text = "hi"\nseconds = 5\n[[step]]\ndo = "sound"\ntone_hz = 440\n')
    assert {"n3ds_show_picture", "n3ds_play_sound"} <= set(got.tools_called)
    pic, snd = got.main_steps[-2], got.main_steps[-1]
    assert pic.calls[0].tool == "n3ds_show_picture" and pic.calls[0].args["qr_text"] == "hi" and pic.calls[0].args["seconds"] == 5
    assert snd.calls[0].tool == "n3ds_play_sound" and snd.calls[0].args["tone_hz"] == 440
    assert got.groups_needed == "all"


@pytest.mark.parametrize("step, match", [
    ('do = "picture"', "exactly one of file or qr_text"),
    ('do = "picture"\nfile = "/a/a.png"\nqr_text = "x"', "exactly one of file or qr_text"),
    ('do = "sound"', "exactly one of file or tone_hz"),
    ('do = "sound"\nfile = "/a/a.wav"\ntone_hz = 440', "exactly one of file or tone_hz"),
    ('do = "sound"\ntone_hz = 10', "tone_hz"),
    ('do = "sound"\ntone_hz = 440\nseconds = 61', "seconds"),
    ('do = "picture"\nqr_text = "x"\nseconds = 0', "seconds"),
    ('do = "picture"\nfile = "shot.png"', "absolute path"),
    ('do = "sound"\nfile = "beep.wav"', "absolute path"),
])
def test_k15_picture_and_sound_refuse_a_bad_step(real, step, match):
    with pytest.raises(RecipeError, match=match):
        run(real, MINI + f"[[step]]\n{step}\n")
