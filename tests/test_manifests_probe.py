"""Lane H2 (fix round, review M3): the manifest fields Phase 3 needs: ``probe`` (widening), ``probe.boot``, a symbol ``type``,
the ``proc8`` rule, and the refusal of probe-folder paths in the write / copy / transient lists at accept."""

from __future__ import annotations

import dataclasses

import pytest

from threeds_mcp.manifests import ManifestError, parse_manifest, to_facade
from threeds_mcp.manifests.accept import AcceptanceStore, changed_fields, probe_tree_paths, question_for
from threeds_mcp.manifests.schema import WIDENING_FIELDS, ManifestModel

BASE = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds-mcp/myapp/"]
logs = ["sdmc:/3ds-mcp/myapp/log.txt", "sdmc:/3ds-mcp/myapp/boot.txt"]
symbols = ["g_frame", "g_name"]
[symbol.g_frame]
address = "0x00121000"
size = 4
type = "u32"
[symbol.g_name]
address = "0x00121010"
size = 16
type = "char[16]"
"""
PROBE = 'probe = {}\n'


def ok(text: str = BASE, name: str = "myapp") -> ManifestModel:
    return parse_manifest(name, text)


def refused(text: str, match: str, name: str = "myapp") -> None:
    with pytest.raises(ManifestError, match=match):
        parse_manifest(name, text)


# ---------------------------------------------------------------------------------------------- probe, widening
def test_probe_is_a_widening_field_present_in_the_snapshot_only_when_the_manifest_has_one():
    plain, probed = ok(), ok(PROBE + BASE)
    assert "probe" in WIDENING_FIELDS
    assert "probe" not in plain.widening and probed.widening["probe"] == {"boot": ""}
    assert plain.probe is False and probed.probe is True and probed.probe_boot == ""
    assert plain.widening_digest != probed.widening_digest  # gaining a probe re-asks Guy
    with_boot = ok('probe = { boot = "sdmc:/3ds-mcp/myapp/boot.txt" }\n' + BASE)
    assert with_boot.probe_boot == "sdmc:/3ds-mcp/myapp/boot.txt" and with_boot.widening_digest != probed.widening_digest


def test_a_manifest_without_probe_keeps_the_digest_it_had_before_phase_3():
    """The snapshot of a manifest accepted before Phase 3 has no ``probe`` key and the new code builds the same one."""
    assert set(ok().widening) == set(WIDENING_FIELDS) - {"probe", "repo", "kind", "app_folder", "max_hold_ms", "net"}
    assert "probe" not in ok().widening


def test_the_guard_question_names_a_gained_or_lost_probe_and_never_fails_on_the_absent_field():
    plain, probed = ok(), ok(PROBE + BASE)
    assert changed_fields(plain.widening, probed.widening) == ["probe"] and changed_fields(probed.widening, plain.widening) == ["probe"]
    assert changed_fields(plain.widening, plain.widening) == []
    assert "- probe:" in question_for(probed, plain.widening) and "removed" in question_for(plain, probed.widening)
    first = question_for(plain, None)  # first sight of a manifest without a probe: no KeyError, no probe line
    assert "probe" not in first
    assert "- probe:" in question_for(probed, None)


def test_probe_keys_and_the_boot_path_are_checked():
    refused("probe = true\n" + BASE, "must be dict")
    refused('probe = { boot = "x", extra = 1 }\n' + BASE, "unknown key 'extra' in \\[probe\\]")
    refused('probe = { boot = "sdmc:/3ds-mcp/other/boot.txt" }\n' + BASE, "also be listed in 'logs'")
    refused('probe = { boot = "sdmc:/3ds-mcp/probe/OTHER/boot.txt" }\n' + BASE, "must be sdmc:/3ds-mcp/probe/MYAPP/boot.txt")
    assert ok('probe = { boot = "sdmc:/3ds-mcp/probe/MYAPP/boot.txt" }\n' + BASE).probe_boot == "sdmc:/3ds-mcp/probe/MYAPP/boot.txt"
    refused('probe = { boot = "sdmc:/3ds-mcp/myapp/" }\n' + BASE, "file|logs")


# ---------------------------------------------------------------------------------------------- the proc8 rule
@pytest.mark.parametrize("name", ["MY APP", "my.app", "a/b", "caf!"])
def test_a_probe_manifest_needs_a_legal_folder_name(name):
    refused(PROBE + BASE.replace('"MYAPP"', f'"{name}"'), "legal probe folder name|process_name")


def test_the_folder_name_is_the_first_eight_characters_and_only_a_probe_manifest_is_held_to_the_rule():
    assert ok(PROBE + BASE.replace('"MYAPP"', '"LONGERNAME99"')).process8 == "LONGERNA"
    refused(PROBE + BASE.replace('"MYAPP"', '"GOOD NAME-X"'), "legal probe folder name")  # the space is inside the first 8 characters
    assert ok(BASE.replace('"MYAPP"', '"GOOD NAME-X"')).probe is False  # no probe: the rule does not apply


# ---------------------------------------------------------------------------------------------- symbol type
def test_a_symbol_type_is_validated_kept_and_not_widening():
    model = ok()
    assert [(s.name, s.type) for s in model.symbols] == [("g_frame", "u32"), ("g_name", "char[16]")]
    untyped = ok(BASE.replace('type = "u32"\n', "").replace('type = "char[16]"\n', ""))
    assert untyped.widening_digest == model.widening_digest  # changes only how allowed bytes are shown
    assert untyped.digest != model.digest  # but the full digest sees it
    for bad, match in (("u128", "type must be"), ("char[0]", "type must be"), ("char[5000]", "longer than 4096"), ("float", "type must be")):
        refused(BASE.replace('type = "u32"', f'type = "{bad}"'), match)
    refused(BASE.replace('type = "u32"', 'type = "u64"'), "needs 8 bytes, the symbol is declared with 4")
    refused(BASE.replace('type = "u32"', "type = 4"), "type must be")
    assert ok(BASE.replace('type = "u32"', 'type = "bytes"')).symbols[0].type == "bytes"
    assert ok(BASE.replace('type = "char[16]"', 'type = "char[4096]"').replace("size = 16", "size = 4096")).symbols[1].type == "char[4096]"


# ---------------------------------------------------------------------------------------------- the probe tree
@pytest.mark.parametrize("key", ["transient", "backup", "saves", "writable", "optional_saves"])
@pytest.mark.parametrize("path", ["sdmc:/3ds-mcp/probe/MYAPP/x.bin", "sdmc:/3ds-mcp/probe/MYAPP/", "sdmc:/3ds-mcp/probe/", "sdmc:/3ds-mcp/PROBE/MYAPP/a", "sdmc:/3ds-mcp/probe/OTHER/"])
def test_a_probe_tree_path_in_a_write_copy_or_transient_list_is_refused_at_accept(key, path):
    extra = f'{key} = ["{path}"]\n'
    text = BASE.replace('writable = ["sdmc:/3ds-mcp/myapp/"]\n', "") if key == "writable" else BASE
    if key in ("saves", "backup", "optional_saves"):
        extra += "save_copy_kib = 64\n"
    refused(extra + text, "probe folder tree")


def test_a_sibling_of_the_probe_tree_and_a_logs_entry_inside_it_are_fine():
    assert ok('transient = ["sdmc:/3ds-mcp/probex/a"]\n' + BASE).transient == ("sdmc:/3ds-mcp/probex/a",)
    assert ok('writable = ["sdmc:/3ds-mcp/probe-notes/"]\n' + BASE.replace('writable = ["sdmc:/3ds-mcp/myapp/"]\n', ""))
    assert ok(BASE.replace('"sdmc:/3ds-mcp/myapp/boot.txt"', '"sdmc:/3ds-mcp/probe/MYAPP/boot.txt"')).logs[1].endswith("probe/MYAPP/boot.txt")


def test_a_hand_built_model_with_a_probe_tree_path_is_never_recorded_as_accepted(tmp_path):
    model = dataclasses.replace(ok(), transient=("sdmc:/3ds-mcp/probe/MYAPP/x",))
    assert probe_tree_paths(model) == ["sdmc:/3ds-mcp/probe/MYAPP/x"] and probe_tree_paths(ok()) == []
    with pytest.raises(ValueError):
        AcceptanceStore(tmp_path).record(model)
    assert AcceptanceStore(tmp_path).load() == {}
    AcceptanceStore(tmp_path).record(ok())
    assert "myapp" in AcceptanceStore(tmp_path).load()


# ---------------------------------------------------------------------------------------------- the facade
def test_to_facade_carries_probe_probe_boot_and_the_typed_symbols():
    made = to_facade(ok('probe = { boot = "sdmc:/3ds-mcp/myapp/boot.txt" }\n' + BASE))
    assert made["probe"] is True and made["probe_boot"] == "sdmc:/3ds-mcp/myapp/boot.txt"
    assert [(s.name, s.size, s.type) for s in made["symbols"]] == [("g_frame", 4, "u32"), ("g_name", 16, "char[16]")]
    plain = to_facade(ok())
    assert plain["probe"] is False and plain["probe_boot"] == ""


def test_the_real_registry_filters_to_the_facade_so_it_works_before_and_after_the_facade_gains_the_fields():
    from threeds_mcp.server.facade import Manifest

    known = {f.name for f in dataclasses.fields(Manifest)}
    made = to_facade(ok(PROBE + BASE))
    Manifest(**{k: v for k, v in made.items() if k in known})  # what ManifestRegistry._facade does
