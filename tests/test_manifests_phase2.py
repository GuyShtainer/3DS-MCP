"""Lane E (Phase 2): the new manifest fields, the widening set, the game-image refusal, the recipes."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.manifests import RECIPES
from threeds_mcp.manifests import ManifestError, parse_manifest
from threeds_mcp.manifests.schema import WIDENING_FIELDS

BASE = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds-mcp/myapp/"]
"""
SAVED = BASE + 'saves = ["sdmc:/3ds-mcp/myapp/a.sav"]\nsave_copy_kib = 64\n'
DOCS = Path(__file__).resolve().parents[1] / "docs" / "phase2"


def ok(text: str = BASE, name: str = "myapp"):
    return parse_manifest(name, text)


def refused(text: str, match: str) -> None:
    with pytest.raises(ManifestError, match=match):
        parse_manifest("myapp", text)


def test_defaults_of_the_new_fields() -> None:
    m = ok()
    assert (m.kill_safe, m.save_copy_kib, m.optional_saves, m.backup, m.transient) == (False, 0, (), (), ())
    assert (m.install_proof, m.boot_ms, m.quiet_ms, m.save_size) == ("fbi_notify", 6000, 0, 0)


def test_all_new_fields_parse() -> None:
    m = ok(
        SAVED
        + 'kill_safe = true\noptional_saves = ["sdmc:/3ds-mcp/myapp/b.sav"]\nbackup = ["sdmc:/3ds-mcp/myapp/cfg.ini"]\n'
        + 'transient = ["sdmc:/3ds-mcp/myapp/tmp.sav"]\ninstall_proof = "build_id"\nboot_ms = 9000\nquiet_ms = 1500\n'
    )
    assert m.kill_safe and m.install_proof == "build_id" and m.boot_ms == 9000 and m.quiet_ms == 1500
    assert m.optional_saves == ("sdmc:/3ds-mcp/myapp/b.sav",) and m.backup == ("sdmc:/3ds-mcp/myapp/cfg.ini",)
    assert m.transient == ("sdmc:/3ds-mcp/myapp/tmp.sav",) and m.save_copy_kib == 64


def test_widening_fields_gain_exactly_the_four_named() -> None:
    assert {"save_size", "kill_safe", "backup", "transient", "optional_saves", "save_copy_kib"} <= set(WIDENING_FIELDS)
    assert set(ok().widening) == set(WIDENING_FIELDS)


@pytest.mark.parametrize(
    "extra",
    [
        "kill_safe = true\n",
        "save_size = 5\n",
        'backup = ["sdmc:/3ds-mcp/myapp/cfg.ini"]\nsave_copy_kib = 8\n',
        'transient = ["sdmc:/3ds-mcp/myapp/t.sav"]\n',
        'optional_saves = ["sdmc:/3ds-mcp/myapp/o.sav"]\nsave_copy_kib = 8\n',  # E-2
        "save_copy_kib = 8\n",  # E-2
    ],
)
def test_each_widening_phase2_field_changes_the_widening_digest(extra: str) -> None:
    assert ok(BASE + extra).widening_digest != ok().widening_digest


@pytest.mark.parametrize(
    "extra",
    [
        "boot_ms = 9000\n",
        "quiet_ms = 100\n",
        'install_proof = "build_id"\n',
    ],
)
def test_non_widening_fields_leave_the_widening_digest_but_change_the_full_digest(extra: str) -> None:
    a, b = ok(), ok(BASE + extra)
    assert a.widening_digest == b.widening_digest and a.digest != b.digest


def test_backup_and_transient_order_does_not_change_the_digest() -> None:
    one = 'transient = ["sdmc:/3ds-mcp/myapp/a", "sdmc:/3ds-mcp/myapp/b"]\n'
    two = 'transient = ["sdmc:/3ds-mcp/myapp/b", "sdmc:/3ds-mcp/myapp/a"]\n'
    assert ok(BASE + one).widening_digest == ok(BASE + two).widening_digest


def test_save_copy_kib_is_required_when_a_copied_list_is_non_empty() -> None:
    for line in ('saves = ["sdmc:/3ds-mcp/myapp/a.sav"]', 'optional_saves = ["sdmc:/3ds-mcp/myapp/a.sav"]',
                 'backup = ["sdmc:/3ds-mcp/myapp/a.ini"]'):  # fmt: skip
        refused(BASE + line + "\n", "save_copy_kib is required")
        assert ok(BASE + line + "\nsave_copy_kib = 4\n").save_copy_kib == 4


def test_transient_alone_needs_no_save_copy_kib() -> None:
    assert ok(BASE + 'transient = ["sdmc:/3ds-mcp/myapp/t"]\n').save_copy_kib == 0


@pytest.mark.parametrize("value", ["0", "-1", "65537", '"8"', "true", "1.5"])
def test_save_copy_kib_range_and_type(value: str) -> None:
    refused(SAVED.replace("save_copy_kib = 64", f"save_copy_kib = {value}"), "save_copy_kib|must be int")


@pytest.mark.parametrize("value", ["bad", "BUILD_ID", "1"])
def test_install_proof_values(value: str) -> None:
    refused(BASE + f'install_proof = "{value}"\n' if value != "1" else BASE + "install_proof = 1\n", "install_proof|must be str")


def test_install_proof_code_match_is_refused_with_the_new_values_named() -> None:  # E-K1
    refused(BASE + 'install_proof = "code_match"\n', "code_match.*no longer exists.*fbi_notify.*build_id")


def test_install_proof_accepts_exactly_fbi_notify_and_build_id() -> None:  # E-K1
    assert ok(BASE + 'install_proof = "fbi_notify"\n').install_proof == "fbi_notify"
    assert ok(BASE + 'install_proof = "build_id"\n').install_proof == "build_id"


@pytest.mark.parametrize("line", ["boot_ms = 0", "boot_ms = 120001", "boot_ms = -5", "quiet_ms = -1", "quiet_ms = 60001", 'boot_ms = "9"'])
def test_boot_and_quiet_ranges(line: str) -> None:
    refused(BASE + line + "\n", "boot_ms|quiet_ms|must be int")


def test_kill_safe_must_be_a_bool() -> None:
    refused(BASE + "kill_safe = 1\n", "must be bool")


@pytest.mark.parametrize("key", ["saves", "optional_saves", "logs", "backup", "transient"])
@pytest.mark.parametrize("ext", [".nds", ".gba", ".3ds", ".cci", ".cia", ".3dsx", ".GBA", ".Cia"])
def test_game_images_are_refused_in_every_list(key: str, ext: str) -> None:
    base = BASE + "save_copy_kib = 4\n"
    refused(base + f'{key} = ["sdmc:/3ds-mcp/myapp/thing{ext}"]\n', f"key '{key}'.*game image")


def test_a_lookalike_extension_is_not_a_game_image() -> None:
    m = ok(BASE + 'logs = ["sdmc:/3ds-mcp/myapp/a.gbasave", "sdmc:/3ds-mcp/myapp/x.ndsx"]\n')
    assert len(m.logs) == 2


def test_the_same_path_in_two_copied_lists_is_refused() -> None:
    refused(SAVED + 'backup = ["sdmc:/3ds-mcp/myapp/A.sav"]\n', "twice")


def test_new_path_lists_use_the_writable_root_rule() -> None:
    refused(BASE + 'backup = ["sdmc:/luma/config.ini"]\nsave_copy_kib = 4\n', "must be sdmc:/3ds-mcp")
    refused(BASE + 'transient = ["sdmc:/elsewhere/x"]\n', "must be sdmc:/3ds-mcp")


def test_unknown_keys_are_still_refused() -> None:
    refused(BASE + "kill_safe_ish = true\n", "unknown key")


def test_testapp_recipe_is_kill_safe_with_no_saves() -> None:
    m = parse_manifest("testapp", (RECIPES / "testapp" / "app.toml").read_bytes(), may_claim_test_app=True)
    assert m.kill_safe and m.saves == () and m.save_size == 0 and m.install_proof == "build_id"  # boot.txt build id


def test_the_3dgba_example_manifest_parses_and_is_about_3dgba_only() -> None:
    text = (DOCS / "3dgba-manifest.example.toml").read_text()
    m = parse_manifest("3dgba", text)
    assert m.process_name == m.title and m.title_id.endswith("DBA00") and m.save_size == 0
    assert not m.saves and not m.kill_safe and m.install_proof == "fbi_notify"  # E-K1: no boot.txt build id
    for banned in (".gba", ".sav", ".nds"):
        assert banned not in "".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_widening_snapshot_carries_the_new_fields() -> None:
    m = ok(BASE + 'kill_safe = true\ntransient = ["sdmc:/3ds-mcp/myapp/t"]\n')
    assert m.widening["kill_safe"] is True and m.widening["transient"] == ["sdmc:/3ds-mcp/myapp/t"]


# ---------------------------------------------------------------- review fixes
@pytest.mark.parametrize("key", ["saves", "optional_saves", "logs", "backup", "transient"])
@pytest.mark.parametrize(
    "ext", [".gb", ".gbc", ".app", ".cxi", ".elf", ".sfc", ".smc", ".z64", ".n64", ".nes", ".rom", ".zip", ".7z", ".GBC", ".Elf"]
)
def test_more_rom_and_image_extensions_are_refused_in_every_list(key: str, ext: str) -> None:  # E-8
    refused(BASE + "save_copy_kib = 4\n" + f'{key} = ["sdmc:/3ds-mcp/myapp/thing{ext}"]\n', "game image")


def test_a_save_named_like_a_save_is_not_a_game_image() -> None:  # E-8
    assert ok(SAVED).saves and ok(BASE + 'logs = ["sdmc:/3ds-mcp/myapp/data.bin"]\n').logs


@pytest.mark.parametrize("line", ["boot_ms = true", "quiet_ms = true", "save_copy_kib = true"])
def test_a_bool_is_not_an_int(line: str) -> None:  # E-9
    refused(SAVED.replace("save_copy_kib = 64\n", "") + "save_copy_kib = 8\n" + line + "\n" if "save_copy" not in line else
            BASE + 'saves = ["sdmc:/3ds-mcp/myapp/a.sav"]\n' + line + "\n", "must be int")  # fmt: skip


@pytest.mark.parametrize("line,good", [("boot_ms = 99", False), ("boot_ms = 100", True), ("boot_ms = 120000", True),
                                       ("boot_ms = 120001", False), ("quiet_ms = -1", False), ("quiet_ms = 60000", True)])  # fmt: skip
def test_boot_and_quiet_edges(line: str, good: bool) -> None:  # E-9
    if good:
        ok(BASE + line + "\n")
    else:
        refused(BASE + line + "\n", "boot_ms|quiet_ms")


@pytest.mark.parametrize("kib,good", [(0, False), (1, True), (65536, True), (65537, False)])
def test_save_copy_kib_edges(kib: int, good: bool) -> None:  # E-9
    text = BASE + f'saves = ["sdmc:/3ds-mcp/myapp/a.sav"]\nsave_copy_kib = {kib}\n'
    if good:
        assert ok(text).save_copy_kib == kib
    else:
        refused(text, "save_copy_kib")


def test_a_save_and_an_optional_save_differing_only_in_case_are_refused() -> None:  # E-9
    refused(SAVED + 'optional_saves = ["sdmc:/3ds-mcp/myapp/A.SAV"]\n', "twice")


def _make(build_id: str):
    import subprocess

    root = Path(__file__).resolve().parents[1] / "testapp"
    return subprocess.run(["make", "-n", "-C", str(root), f"BUILD_ID={build_id}"], capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(__import__("shutil").which("make") is None, reason="needs make")
@pytest.mark.parametrize(
    "bad", ["", "abc", "0123456789abc", "0123456789AB", "0123456789ag", '"; echo PWNED; "', "0123 456789ab", "$(id)12345678", "a;b;c;d;e;f;"]
)
def test_build_id_is_checked_by_make_before_the_shell_sees_it(bad: str) -> None:  # E-7
    result = _make(bad)
    if bad == "":
        assert "BUILD_ID must be" not in result.stderr  # unset = the git-derived id (-n still runs the sub-make)
        return
    assert result.returncode != 0 and "BUILD_ID must be exactly 12 lower-case hex digits" in result.stderr
    assert "PWNED" not in result.stdout


@pytest.mark.skipif(__import__("shutil").which("make") is None, reason="needs make")
def test_a_twelve_hex_build_id_is_used() -> None:  # E-7
    result = _make("0123456789ab")
    assert "BUILD_ID must be" not in result.stderr and 'id="0123456789ab"' in result.stdout
