"""Lane I2: the init renderers and the check (B1 plan sections 4 and 8). Hand-built ``Derived`` values, made-up ids."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from threeds_mcp.initcmd.check import catalog, check
from threeds_mcp.initcmd.model import Derived, SymbolLine
from threeds_mcp.initcmd.render import (
    comment,
    render_build_record,
    render_manifest,
    render_recipe,
    toml_str,
)
from threeds_mcp.manifests.schema import parse_manifest
from threeds_mcp.recipes.schema import parse_recipe

CIA_ID = "000400000F3DE7E0"
TWO_CORE_ID = "00040000000AAA01"
PLUGIN_ID = "0004000000123500"
SDX_ID = "0004000000AABBCC"


@pytest.fixture(scope="module")
def cat():
    return catalog()


def _cia(tmp_path: Path, **over) -> Derived:
    base = {
        "name": "myapp", "kind": "cia", "title": "myapp", "title_id": CIA_ID, "process_name": "MYCIAAPP", "save_size": 0,
        "repo": tmp_path / "proj", "logs": ("sdmc:/3ds-mcp/myapp/boot.txt",), "install_proof": "title_list",
    }  # fmt: skip
    base.update(over)
    return Derived(**base)


def _two_core(tmp_path: Path, **over) -> Derived:
    base = {"name": "twoapp", "kind": "two-core", "title": "twoapp", "title_id": TWO_CORE_ID, "process_name": "TWOCORE",
            "logs": ("sdmc:/3ds-mcp/twoapp/boot.txt",)}  # fmt: skip
    base.update(over)
    return _cia(tmp_path, **base)


def _plugin() -> Derived:
    return Derived(name="plug", kind="plugin-target", title="plug", title_id=PLUGIN_ID, process_name="PLGTARGT", save_size=0,
                   repo=None, install_proof="title_list")  # fmt: skip


def _sdx(tmp_path: Path) -> Derived:
    return Derived(name="sdx", kind="3dsx", title="sdx", title_id=SDX_ID, process_name="MY3DSX", save_size=0, repo=tmp_path / "proj")


def _parse(d: Derived, *, shown: bool = False):
    return parse_manifest(d.name, render_manifest(d, shown=shown))


# ---------------------------------------------------------------- escaping
def test_toml_str_round_trips_quotes_backslashes_controls_and_unicode():
    for text in ['a"b', "a\\b", 'x"\\"\\\\y', "line\nbreak", "tab\t", "nul\x00x", "café", "\U0001f600", "\x7f"]:
        assert tomllib.loads(f"v = {toml_str(text)}")["v"] == text


def test_comment_is_printable_ascii_on_one_line():
    got = comment("a\nkill_safe = true\r\né\x00" + "z" * 300)
    assert "\n" not in got and "\r" not in got
    assert all(0x20 <= ord(c) < 0x7F for c in got)
    assert len(got) <= 120


def test_a_hostile_menu_name_stays_one_comment_line(tmp_path):
    hostile = 'x"\nkill_safe = true\ntitle_id = "0004000000AABBCC"\n'
    text = render_manifest(_cia(tmp_path, menu_name=hostile), shown=False)
    menu_lines = [line for line in text.splitlines() if "kill_safe = true" in line]
    assert len(menu_lines) == 1 and menu_lines[0].startswith("#")
    model = parse_manifest("myapp", text)
    assert model.kill_safe is False and model.title_id == CIA_ID


def test_quotes_and_backslashes_in_name_values_and_repo_round_trip(tmp_path):
    repo = tmp_path / 'we"ird\\dir'
    d = _cia(tmp_path, title='A "quoted" \\ title', repo=repo)
    model = _parse(d)
    assert model.title == 'A "quoted" \\ title'
    assert model.repo == str(repo)


def test_shown_prints_the_placeholder_and_no_absolute_path(tmp_path):
    text = render_manifest(_cia(tmp_path), shown=True)
    assert 'repo = "<repo>"' in text
    assert str(tmp_path) not in text
    assert str(tmp_path) in render_manifest(_cia(tmp_path), shown=False)


# ---------------------------------------------------------------- per kind
def test_each_kind_renders_a_manifest_and_recipe_that_parse(tmp_path):
    for d in (_cia(tmp_path), _two_core(tmp_path), _two_core(tmp_path, probe=True, install_proof="title_list"), _plugin(), _sdx(tmp_path)):
        model = _parse(d)
        assert model.title_id == d.title_id and model.process_name == d.process_name
        got = render_recipe(d)
        assert got is not None  # every kind has a recipe, the .3dsx one included
        name, text = got
        recipe = parse_recipe(name, text.encode())
        assert recipe.app == d.name and recipe.title_id == d.title_id and name == "smoke"


def test_manifest_fields_per_kind(tmp_path):
    cia = _parse(_cia(tmp_path))
    assert cia.writable == ("sdmc:/3ds-mcp/myapp/",) and cia.save_size == 0 and cia.kill_safe is False and cia.install_proof == "title_list"
    plug = _parse(_plugin())
    assert plug.writable == () and plug.logs == () and plug.repo == ""
    sdx = _parse(_sdx(tmp_path))
    assert sdx.writable == ("sdmc:/3ds-mcp/sdx/",) and sdx.repo


def test_kill_safe_only_when_asked(tmp_path):
    assert _parse(_cia(tmp_path, kill_safe=True)).kill_safe is True


def test_the_probe_lines_parse(tmp_path):
    boot = "sdmc:/3ds-mcp/probe/TWOCORE/boot.txt"
    plain = _parse(_two_core(tmp_path, probe=True))
    assert plain.probe is True and plain.probe_boot == ""
    with_boot = _parse(_two_core(tmp_path, probe=True, probe_boot=boot, logs=()))
    assert with_boot.probe_boot == boot


def test_elf_symbols_parse_to_symbol_specs(tmp_path):
    symbols = (SymbolLine("g_build_id", 0x00121000, 64, "char[64]"), SymbolLine("g_frame", 0x00121040, 4, "u32"))
    d = _two_core(tmp_path, probe=True, symbols=symbols, build_id_symbol="g_build_id", frame_symbol="g_frame", install_proof="build_id")
    model = _parse(d)
    got = {s.name: s for s in model.symbols}
    assert (got["g_build_id"].address, got["g_build_id"].size, got["g_build_id"].type) == (0x00121000, 64, "char[64]")
    assert (got["g_frame"].address, got["g_frame"].size, got["g_frame"].type) == (0x00121040, 4, "u32")
    assert model.build_id_symbol == "g_build_id" and model.frame_symbol == "g_frame"


def test_build_record_lines_name_the_kind_and_say_when_target_is_unknown():
    class Mk:
        values = {"TARGET": "app"}

    class MkUnknown:
        values: dict = {}

    cia = Derived(name="a", kind="cia", title="a", title_id=CIA_ID, process_name="A", save_size=0, repo=None)
    sdx = Derived(name="a", kind="3dsx", title="a", title_id=SDX_ID, process_name="A", save_size=0, repo=None)
    text = render_build_record(cia, Mk())
    assert "build-record: $(TARGET).cia" in text and "TARGET" in text and "does not define" not in text
    assert "\n\t@root=" in text
    assert "build-record: $(TARGET).3dsx" in render_build_record(sdx, Mk())
    assert "does not define TARGET" in render_build_record(cia, MkUnknown())
    assert "/Users/" not in text


# ---------------------------------------------------------------- the check
def _check(d: Derived, cat, *, recipe: bool = True):
    return check(d, render_manifest(d, shown=False), render_recipe(d) if recipe else None, cat)


def test_the_cia_and_plugin_pairs_pass_the_check(tmp_path, cat):
    for d in (_cia(tmp_path), _plugin(), _two_core(tmp_path)):
        got = _check(d, cat)
        assert got.ok, got.lines
        assert got.lines[0].startswith("plans: ") and "steps, lease" in got.lines[0]


def test_the_three_proof_rows_each_pass_the_check(tmp_path, cat):
    boot_log = _two_core(tmp_path, probe=True, install_proof="build_id", logs=("sdmc:/3ds-mcp/twoapp/boot.txt",), build_id_symbol="g_build_id",
                         symbols=(SymbolLine("g_build_id", 0x00121000, 64, "char[64]"),))  # fmt: skip
    probe_only = _two_core(tmp_path, probe=True, install_proof="build_id", logs=(), build_id_symbol="mcpprobe_build_id",
                           probe_boot="sdmc:/3ds-mcp/probe/TWOCORE/boot.txt", symbols=(SymbolLine("mcpprobe_build_id", 0x00122000, 32, "char[32]"),))  # fmt: skip
    title_list = _two_core(tmp_path, probe=True, install_proof="title_list", logs=())
    for d in (boot_log, probe_only, title_list):
        got = _check(d, cat)
        assert got.ok, got.lines


def test_a_manifest_only_kind_checks_the_manifest(tmp_path, cat):
    got = check(_sdx(tmp_path), render_manifest(_sdx(tmp_path), shown=False), None, cat)
    assert got.ok and "no recipe" in got.lines[0]


def test_a_broken_manifest_or_recipe_is_not_ok_and_does_not_raise(tmp_path, cat):
    d = _cia(tmp_path)
    bad = render_manifest(d, shown=False).replace("title_id = ", "bogus = 1\ntitle_id = ")
    got = check(d, bad, render_recipe(d), cat)
    assert not got.ok and got.lines[0].startswith("manifest refused")
    name, text = render_recipe(d)
    got = check(d, render_manifest(d, shown=False), (name, text.replace('do = "launch"', 'do = "nope"')), cat)
    assert not got.ok and got.lines[0].startswith("recipe refused")
    other = _cia(tmp_path, title_id="0004000000AABBCC")
    got = check(d, render_manifest(d, shown=False), render_recipe(other), cat)
    assert not got.ok and got.lines[0].startswith("plan refused")


def test_catalog_leaves_the_environment_and_the_real_folders_alone(tmp_path, monkeypatch):
    real_config, real_state = tmp_path / "real-config", tmp_path / "real-state"
    monkeypatch.setenv("THREEDS_MCP_CONFIG_DIR", str(real_config))
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(real_state))
    monkeypatch.delenv("THREEDS_MCP_TOOLS", raising=False)
    monkeypatch.delenv("THREEDS_MCP_GUARD_SOCK", raising=False)
    before = dict(os.environ)
    specs, validate, parameters = catalog()
    assert dict(os.environ) == before
    assert not real_config.exists() and not real_state.exists()
    assert "n3ds_status" in specs or specs
    assert callable(validate) and callable(parameters)


def test_check_module_imports_nothing_from_tests():
    source = (Path(__file__).resolve().parent.parent / "threeds_mcp" / "initcmd" / "check.py").read_text()
    assert "tests" not in {line.split()[1].split(".")[0] for line in source.splitlines() if line.startswith(("import ", "from "))}
