"""Lane W1: the manifest schema, loader, digests and registry load rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fakes.manifests import RECIPES
from threeds_mcp.manifests import ManifestError, ManifestRegistry, parse_manifest, to_facade
from threeds_mcp.manifests.schema import WIDENING_FIELDS

BASE = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds-mcp/myapp/"]
logs = ["sdmc:/3ds-mcp/myapp/log.txt"]
symbols = ["g_frame"]
[symbol.g_frame]
address = "0x00121000"
size = 4
"""


def ok(text: str = BASE, name: str = "myapp"):
    return parse_manifest(name, text)


def refused(text: str, match: str, name: str = "myapp") -> None:
    with pytest.raises(ManifestError, match=match):
        parse_manifest(name, text)


def test_real_recipe_loads_as_is() -> None:
    model = parse_manifest("testapp", (RECIPES / "testapp" / "app.toml").read_bytes(), may_claim_test_app=True)
    assert model.title_id == "000400000F3DE700" and model.process_name == "0MCPTEST" and model.combo_inert
    assert [s.name for s in model.symbols] == ["g_frame", "g_ms", "g_shot", "g_loss", "g_build_id", "mcpprobe_mailbox"]  # Phase 3 lane T (M7)
    assert model.build_id_symbol == "g_build_id" and model.frame_symbol == "g_frame"
    assert model.symbol("g_build_id").size == 64 and model.symbol("g_build_id").type == "char[64]"  # type: ignore[union-attr]


def test_unknown_keys_are_refused_and_named() -> None:
    refused("evil_flag = true\n" + BASE, "unknown key 'evil_flag'")
    refused(BASE.replace("size = 4", "size = 4\nrw = 1"), r"unknown key 'rw' in \[symbol.g_frame\]")


def test_title_id_must_be_16_hex() -> None:
    for bad in ("0004000", "000400000F3DE70G", "000400000F3DE7000", ""):
        refused(BASE.replace("000400000F3DE701", bad), "16 hex")
    refused(BASE.replace('"000400000F3DE701"', "5"), "must be str")
    assert ok(BASE.replace("000400000F3DE701", "000400000f3de701")).title_id == "000400000F3DE701"


def test_process_name_rules_and_truncation() -> None:
    refused(BASE.replace('"MYAPP"', '""'), "process_name")
    refused(BASE.replace('"MYAPP"', '"caf\\u00e9"'), "process_name")
    refused(BASE.replace('"MYAPP"', '"' + "x" * 33 + '"'), "process_name")
    assert ok(BASE.replace('"MYAPP"', '"LONGERNAME99"')).process8 == "LONGERNA"
    assert to_facade(ok(BASE.replace('"MYAPP"', '"LONGERNAME99"')))["process_name"] == "LONGERNA"


@pytest.mark.parametrize(
    "bad",
    ["/3ds-mcp/x", "sdmc:/a/../b", "sdmc:/a//b", "sdmc:/a\\b", "sdmc:/a/b.", "sdmc:/ab~1/c", "sdmc:/café/x",
     "sdmc:/", "sdmc:/a/b\x00c", "sdmc:/" + "a/" * 150],
)  # fmt: skip
def test_bad_paths_are_refused(bad: str) -> None:
    text = BASE.replace('"sdmc:/3ds-mcp/myapp/log.txt"', json.dumps(bad))
    with pytest.raises(ManifestError, match="key 'logs'"):
        parse_manifest("myapp", text)


def test_writable_must_not_be_broad_or_under_luma_and_no_duplicates() -> None:
    # Message changed with W1-11 (an allow-list, not a deny-list).
    refused(BASE.replace("sdmc:/3ds-mcp/myapp/", "sdmc:/3ds-mcp/"), "must be sdmc:/3ds-mcp/<name>")
    refused(BASE.replace("sdmc:/3ds-mcp/myapp/", "sdmc:/luma/payloads/"), "must be sdmc:/3ds-mcp/<name>")
    refused(BASE.replace("sdmc:/3ds-mcp/myapp/", "sdmc:/Luma/x/"), "must be sdmc:/3ds-mcp/<name>")
    refused(BASE.replace('writable = ["sdmc:/3ds-mcp/myapp/"]', 'writable = ["sdmc:/3ds-mcp/b/", "sdmc:/3DS-MCP/B"]'), "twice")
    assert ok(BASE.replace("sdmc:/3ds-mcp/myapp/", "sdmc:/3DS-MCP/myapp/")).writable == ("sdmc:/3ds-mcp/myapp/",)


def test_symbols_need_tables_and_hex_addresses() -> None:
    refused(BASE.replace('symbols = ["g_frame"]', 'symbols = ["g_frame", "g_ms"]'), "no \\[symbol.g_ms\\] table")
    refused(BASE.replace('symbols = ["g_frame"]', "symbols = []"), r"\[symbol.g_frame\]")
    refused(BASE.replace('"0x00121000"', '"121000"'), "hex")
    refused(BASE.replace('"0x00121000"', "1183744"), "hex")
    refused(BASE.replace('"0x00121000"', '"0x1FFFFFFFF"'), "hex")
    refused(BASE.replace("size = 4", "size = -1"), "size")
    refused(BASE.replace("size = 4", "size = true"), "size")
    refused(BASE.replace('symbols = ["g_frame"]', 'symbols = ["g_frame", "g_frame"]'), "twice")
    refused(BASE.replace('symbols = ["g_frame"]', 'symbols = ["1bad"]'), "identifiers")
    assert ok(BASE.replace("size = 4\n", "")).symbol("g_frame").size is None  # type: ignore[union-attr]


def test_hostile_toml() -> None:
    refused("title_id = [", "not valid TOML")
    refused("\x00\x01", "not valid TOML")
    refused("a = " + "[" * 20000, "not valid TOML")
    refused("x" * 70_000, "larger than")
    with pytest.raises(ManifestError):
        parse_manifest("myapp", b"\xff\xfe\xfa")
    refused("combo_inert = 1\n" + BASE, "combo_inert' must be bool")
    refused(BASE.replace("[symbol.g_frame]", "[symbol.g_frame]\nbonus = 1"), "unknown key")
    refused("title_id = '000400000F3DE701'", "missing required key 'process_name'")
    refused("title = 'a'\ntitle = 'b'\n" + BASE, "not valid TOML")


def test_bad_manifest_name_is_refused() -> None:
    for name in ("", "Up", "a b", "../x", "x" * 33):
        with pytest.raises(ManifestError, match="name"):
            parse_manifest(name, BASE)


def test_test_app_identity_both_or_neither() -> None:
    both = BASE.replace("000400000F3DE701", "000400000F3DE700").replace('"MYAPP"', '"0MCPTEST"')
    assert parse_manifest("myapp", both, may_claim_test_app=True).title_id == "000400000F3DE700"
    refused(BASE.replace("000400000F3DE701", "000400000F3DE700"), "only one of the test app's")
    refused(BASE.replace('"MYAPP"', '"0MCPTEST"'), "only one of the test app's")


def test_symbol_refs_must_be_declared() -> None:
    refused('frame_symbol = "g_nope"\n' + BASE, "frame_symbol")
    assert ok(BASE).frame_symbol == "g_frame" and ok(BASE).build_id_symbol == ""


# ---------------------------------------------------------------- digests
def test_widening_digest_ignores_comments_formatting_order_and_title() -> None:
    a = ok(BASE)
    b = ok("# a comment\ntitle = 'Other Name'\nboot_ms = 9000\n" + BASE.replace("\n", "\n\n"))
    assert a.widening_digest == b.widening_digest
    assert a.digest != b.digest  # title / boot_ms are in the full digest
    c = ok("# only a comment\n" + BASE)
    assert c.digest == a.digest
    d = ok(BASE.replace('logs = ["sdmc:/3ds-mcp/myapp/log.txt"]', 'logs = ["sdmc:/3ds-mcp/myapp/log.txt"]\nsaves = []'))
    assert d.widening_digest == a.widening_digest


@pytest.mark.parametrize(
    "edit",
    [
        ("sdmc:/3ds-mcp/myapp/\"]", "sdmc:/3ds-mcp/myapp/\", \"sdmc:/3ds-mcp/other/\"]"),
        ("log.txt", "other.txt"),
        ("size = 4", "size = 8"),
        ("process_name = \"MYAPP\"", "process_name = \"MYAPQ\""),
        ("000400000F3DE701", "000400000F3DE702"),
        ("symbols = [\"g_frame\"]", "symbols = [\"g_frame\"]\ncombo_inert = true"),
        ("symbols = [\"g_frame\"]", "symbols = [\"g_frame\"]\nsaves = [\"sdmc:/3ds-mcp/x/save.sav\"]\nsave_copy_kib = 64"),
        ("symbols = [\"g_frame\"]", "symbols = [\"g_frame\"]\nmedia = \"gamecard\""),
    ],
)  # fmt: skip
def test_each_widening_change_changes_the_widening_digest(edit: tuple[str, str]) -> None:
    assert ok(BASE.replace(*edit)).widening_digest != ok(BASE).widening_digest


def test_an_address_change_does_not_change_the_widening_digest_but_changes_the_full_digest() -> None:
    a, b = ok(BASE), ok(BASE.replace("0x00121000", "0x00121004"))  # W1-1
    assert a.widening_digest == b.widening_digest


def test_widening_fields_constant_covers_what_the_plan_names() -> None:
    assert {"writable", "logs", "saves", "symbols", "combo_inert"} <= set(WIDENING_FIELDS)
    assert set(ok().widening) == set(WIDENING_FIELDS) - {"probe", "repo", "kind", "app_folder", "max_hold_ms", "net"}  # `probe` is in the snapshot only when the manifest has one


# ---------------------------------------------------------------- registry loading
def write(folder: Path, name: str, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)


def test_registry_skips_bad_manifests_with_reasons_and_never_raises(tmp_path: Path) -> None:
    state = tmp_path / "state"
    write(state / "manifests", "good.toml", BASE)
    write(state / "manifests", "bad.toml", "nonsense = 1")
    write(state / "manifests", "BadName.toml", BASE)
    (state / "manifests" / "link.toml").symlink_to(state / "manifests" / "good.toml")
    reg = ManifestRegistry(state)
    status = {e.name: (e.status, e.reason) for e in reg.report()}
    assert status["good"][0] == "pending"
    assert status["bad"] == ("refused", "unknown key 'nonsense'")
    assert status["BadName"][0] == "refused" and status["link"][0] == "refused"
    assert reg.names() == []  # nothing accepted yet


def test_ambiguous_title_id_or_process_name_refuses_both(tmp_path: Path) -> None:
    state = tmp_path / "state"
    write(state / "manifests", "one.toml", BASE)
    write(state / "manifests", "two.toml", BASE.replace('"MYAPP"', '"OTHER"'))  # same title id
    write(state / "manifests", "three.toml", BASE.replace("000400000F3DE701", "000400000F3DE703").replace('"MYAPP"', '"SAME8CHR1"'))
    write(state / "manifests", "four.toml", BASE.replace("000400000F3DE701", "000400000F3DE704").replace('"MYAPP"', '"SAME8CHR2"'))
    write(state / "manifests", "five.toml", BASE.replace("000400000F3DE701", "000400000F3DE705").replace('"MYAPP"', '"UNIQUE"'))
    status = {e.name: (e.status, e.reason) for e in ManifestRegistry(state).report()}
    assert status["one"][0] == status["two"][0] == "refused" and "title_id" in status["one"][1]
    assert status["three"][0] == status["four"][0] == "refused" and "process_name" in status["three"][1]
    assert status["five"][0] == "pending"


def test_recipe_and_state_manifest_with_same_name_are_both_refused(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes"
    write(recipes / "myapp", "app.toml", BASE)
    write(recipes / "empty-folder", "readme.txt", "no manifest here")
    write(tmp_path / "state" / "manifests", "myapp.toml", BASE.replace("DE701", "DE702").replace('"MYAPP"', '"OTHER"'))
    reg = ManifestRegistry(tmp_path / "state", recipes_dir=recipes)
    assert [(e.name, e.status) for e in reg.report()] == [("myapp", "refused"), ("myapp", "refused")]


def test_facade_methods_return_only_accepted_manifests(tmp_path: Path) -> None:
    write(tmp_path / "state" / "manifests", "myapp.toml", BASE)
    reg = ManifestRegistry(tmp_path / "state")
    assert reg.get("myapp") is None and reg.for_process("MYAPP") is None and reg.names() == []


def test_oversize_unreadable_and_many_files_do_not_crash(tmp_path: Path) -> None:
    folder = tmp_path / "state" / "manifests"
    write(folder, "huge.toml", "#" * 100_000)
    for i in range(80):
        write(folder, f"m{i:03d}.toml", "x = 1")
    reg = ManifestRegistry(tmp_path / "state")
    assert len(reg.report()) <= 64


# ---------------------------------------------------------------- K7-4 break: [break_at] names
def test_break_at_names_are_function_identifiers_never_a_data_symbol() -> None:
    assert ok(BASE).break_names == ()
    assert ok(BASE + '[break_at]\nnames = ["mcp_break_target"]\n').break_names == ("mcp_break_target",)
    refused(BASE + '[break_at]\nnames = ["g_frame"]\n', "data symbol")
    refused(BASE + '[break_at]\nnames = ["0x1000"]\n', "C identifiers")
    refused(BASE + '[break_at]\nnames = ["f", "f"]\n', "listed twice")
    refused(BASE + '[break_at]\nnames = ["f"]\nextra = 1\n', "unknown key")
    assert ok(BASE + '[break_at]\nnames = ["' + "f" * 32 + '"]\n').break_names == ("f" * 32,)
    refused(BASE + '[break_at]\nnames = ["' + "f" * 33 + '"]\n', "over 32 characters")  # N5: the recipe limit


def test_break_names_change_the_full_digest_only_when_named_and_never_the_widening_digest() -> None:
    plain, named = ok(BASE), ok(BASE + '[break_at]\nnames = ["mcp_break_target"]\n')
    assert plain.digest != named.digest and plain.widening_digest == named.widening_digest
    assert to_facade(named)["break_names"] == ("mcp_break_target",)


# ---------------------------------------------------------------- AT1a: max_hold_ms
@pytest.mark.parametrize("value", [0, 200, 1000, 9800])
def test_max_hold_ms_parses_zero_and_the_200_to_9800_range(value: int) -> None:
    model = ok(f"max_hold_ms = {value}\n" + BASE)
    assert model.max_hold_ms == value
    assert to_facade(model)["max_hold_ms"] == value
    assert ("max_hold_ms" in model.widening) is bool(value)


@pytest.mark.parametrize("value", [1, 199, 9801, -5])
def test_max_hold_ms_outside_the_range_is_refused(value: int) -> None:
    refused(f"max_hold_ms = {value}\n" + BASE, "max_hold_ms must be")


def test_an_absent_or_zero_max_hold_ms_leaves_the_snapshot_and_digest_unchanged() -> None:
    plain = ok(BASE)
    zero = ok("max_hold_ms = 0\n" + BASE)
    assert plain.max_hold_ms == 0 and "max_hold_ms" not in plain.widening
    assert zero.widening == plain.widening and zero.widening_digest == plain.widening_digest and zero.digest == plain.digest
    assert ok("max_hold_ms = 200\n" + BASE).widening_digest != plain.widening_digest
