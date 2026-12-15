"""Lane W1 fix round: one test per decision in docs/phase1/reviews/W1-PREREVIEW.md "Fixes" (beyond the pre-review cases)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fakes.guard import FakeGuard
from tests.fakes.manifests import boot_text, make_elf
from threeds_mcp import guard as guard_module
from threeds_mcp.manifests import ManifestError, ManifestRegistry, parse_elf, parse_manifest, resolve
from threeds_mcp.manifests import accept as accept_module
from threeds_mcp.manifests.accept import ACCEPTED_FILE, QUESTION_TOO_LARGE, AcceptanceStore
from threeds_mcp.manifests.registry import CHANGED_REASON, DECLINED_REASON
from threeds_mcp.manifests.resolve import APP_DATA_RANGE, OUT_OF_RANGE
from threeds_mcp.server.facade import ConfirmResult

pytestmark = pytest.mark.anyio

BASE = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds-mcp/myapp/"]
symbols = ["g_frame", "g_build_id"]
[symbol.g_frame]
address = "0x00121000"
size = 4
[symbol.g_build_id]
address = "0x00100000"
"""
TESTAPP = BASE.replace("000400000F3DE701", "000400000F3DE700").replace('"MYAPP"', '"0MCPTEST"')


def make(tmp_path: Path, text: str = BASE, **kwargs) -> ManifestRegistry:
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "myapp.toml").write_text(text)
    return ManifestRegistry(tmp_path / "state", **kwargs)


def refused(text: str, match: str | None = None) -> None:
    with pytest.raises(ManifestError, match=match):
        parse_manifest("myapp", text)


# ---------------------------------------------------------------- W1-2 the ELF lookup
async def test_w1_2_elf_is_found_by_a_slug_title_and_a_non_slug_title_finds_none(tmp_path: Path) -> None:
    elfs = tmp_path / "elfs"
    (elfs / "a").mkdir(parents=True)
    (elfs / "a" / "b.elf").write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    (elfs / "good_1.elf").write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    reg = make(tmp_path, 'title = "a/b"\n' + BASE, elf_dirs=[elfs])
    assert (await reg.accept("myapp", FakeGuard())).accepted
    assert "matches" not in reg.refresh_boot("myapp", boot_text("bid-A", g_frame=0x121000)).elf_status
    for title in ("..", "a b", "x.elf", "a\\\\b"):
        assert reg._load_elf(parse_manifest("myapp", f'title = "{title}"\n' + BASE)) == (None, False)
    ok = ManifestRegistry(tmp_path / "state", elf_dirs=[elfs])._load_elf(parse_manifest("myapp", 'title = "good_1"\n' + BASE))
    assert ok[0] is not None


async def test_w1_2_symlinked_and_group_writable_elfs_are_not_used(tmp_path: Path) -> None:
    elfs = tmp_path / "elfs"
    elfs.mkdir()
    real = tmp_path / "real.elf"
    real.write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    (elfs / "linked.elf").symlink_to(real)
    model = parse_manifest("myapp", 'title = "linked"\n' + BASE)
    reg = ManifestRegistry(tmp_path / "state", elf_dirs=[elfs])
    assert reg._load_elf(model) == (None, True)
    (elfs / "open.elf").write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    os.chmod(elfs / "open.elf", 0o666)
    assert reg._load_elf(parse_manifest("myapp", 'title = "open"\n' + BASE)) == (None, True)


async def test_w1_14_a_bad_elf_in_one_dir_does_not_stop_the_search(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "myapp.elf").write_bytes(b"junk")
    (second / "myapp.elf").write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    reg = ManifestRegistry(tmp_path / "state", elf_dirs=[first, second])
    elf, unusable = reg._load_elf(parse_manifest("myapp", 'title = "myapp"\n' + BASE))
    assert elf is not None and not unusable


async def test_w1_2_elf_dir_symlink_pointing_elsewhere_is_judged_by_real_path(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "myapp.elf").write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    link = tmp_path / "linkdir"
    link.symlink_to(outside)
    reg = ManifestRegistry(tmp_path / "state", elf_dirs=[link])
    assert reg._load_elf(parse_manifest("myapp", 'title = "myapp"\n' + BASE))[0] is not None  # the dir IS the configured one


# ---------------------------------------------------------------- W1-3 / W1-4 ELF symbols
def test_w1_3_manifest_and_elf_sizes_share_one_cap() -> None:
    from threeds_mcp.manifests.schema import MAX_SYMBOL_SIZE

    text = BASE.replace("size = 4", f"size = {MAX_SYMBOL_SIZE}")
    elf = parse_elf(make_elf({"g_frame": (0x121000, 0x20000)}, "bid-A"))
    model = parse_manifest("myapp", text)
    result = resolve(model, boot_text("bid-A"), elf)
    assert result.symbols["g_frame"][1] == 0x20000  # the smaller of the two, never above the cap


def test_w1_4_only_objects_inside_an_allocated_section_are_placed() -> None:
    elf = parse_elf(make_elf({"g_in": (0x121000, 4)}, "bid-A",
                             extra=(("g_edge", 0x14FFFE, 4, 2), ("g_abs", 0x121000, 4, 0xFFF1))))  # fmt: skip
    assert elf.symbols["g_in"].placed and elf.symbols["g_build_id"].placed
    assert not elf.symbols["g_edge"].placed and not elf.symbols["g_abs"].placed


# ---------------------------------------------------------------- W1-5 range and boot.txt
def test_w1_5_app_data_range_bounds() -> None:
    assert APP_DATA_RANGE == (0x00100000, 0x10000000)
    model = parse_manifest("myapp", BASE)
    for address, expect in ((0x100000, True), (0xFFFFC, False), (0x0FFFFFFC, True), (0x10000000, False), (0x0FFFFFFE, False)):
        result = resolve(model, boot_text("bid-A", g_frame=address), None)
        assert ((address, 4) in result.regions) is expect, hex(address)
        if not APP_DATA_RANGE[0] <= address < APP_DATA_RANGE[1]:
            assert result.unresolved["g_frame"] == OUT_OF_RANGE  # a start inside the range with an end past it keeps the symbol, no region


def test_w1_5_without_an_elf_boot_txt_is_the_truth_inside_the_range() -> None:
    result = resolve(parse_manifest("myapp", BASE), boot_text("bid-A", g_frame=0x300000), None)
    assert result.symbols["g_frame"] == (0x300000, 4, "boot") and (0x300000, 4) in result.regions


# ---------------------------------------------------------------- W1-6 the question length cap
def test_w1_6_the_cap_is_the_guards_own() -> None:
    assert accept_module.GUARD_QUESTION_MAX == guard_module.MAX_QUESTION


async def test_w1_6_an_oversized_question_is_refused_with_a_fixed_reason_and_never_asked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(accept_module, "GUARD_QUESTION_MAX", 200)
    paths = ", ".join(f'"sdmc:/3ds-mcp/myapp/dir{i:02d}/"' for i in range(20))
    reg = make(tmp_path, BASE.replace('writable = ["sdmc:/3ds-mcp/myapp/"]', f"writable = [{paths}]"))
    guard = FakeGuard()
    outcome = await reg.accept("myapp", guard)
    assert not outcome.accepted and outcome.reason == QUESTION_TOO_LARGE and guard.confirms == []
    assert reg.get("myapp") is None


async def test_w1_6_a_question_that_fits_is_shown_whole(tmp_path: Path, monkeypatch) -> None:
    reg = make(tmp_path)
    guard = FakeGuard()
    await reg.accept("myapp", guard)
    question = guard.confirms[0][0]
    monkeypatch.setattr(accept_module, "GUARD_QUESTION_MAX", len(question))  # exactly fits
    reg2 = make(tmp_path / "other")
    guard2 = FakeGuard()
    assert (await reg2.accept("myapp", guard2)).accepted and guard2.confirms[0][0] == question


# ---------------------------------------------------------------- W1-7 remembered no (HF-M: only `key n` is a no)
async def test_w1_7_key_n_is_remembered_status_shows_it_and_a_change_asks_again(tmp_path: Path) -> None:
    class KeyN(FakeGuard):
        async def confirm(self, question: str, tool: str) -> ConfirmResult:
            self.confirms.append((question, tool))
            return ConfirmResult(False, "key n")

    reg = make(tmp_path)
    guard = KeyN()
    await reg.accept("myapp", guard)
    again = await reg.accept("myapp", guard)
    assert len(guard.confirms) == 1 and again.reason == DECLINED_REASON
    assert reg.describe()["manifests"][0]["declined"] is True
    (tmp_path / "state" / "manifests" / "myapp.toml").write_text(BASE.replace("size = 4", "size = 8"))
    reg.reload()
    assert reg.describe()["manifests"][0]["declined"] is False
    await reg.accept("myapp", guard)
    assert len(guard.confirms) == 2


# ---------------------------------------------------------------- W1-8 the record
async def test_w1_8_updates_merge_under_the_lock_not_from_a_stale_read(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first, second = AcceptanceStore(state), AcceptanceStore(state)
    one, two = parse_manifest("one", BASE), parse_manifest("two", BASE.replace("E701", "E702"))
    first.load()
    second.load()  # both have read an empty record
    first.record(one)
    second.record(two)  # must not drop "one"
    assert set(AcceptanceStore(state).load()) == {"one", "two"}
    assert (state / ".manifests-accepted.json.lock").exists()


async def test_w1_8_a_forged_writable_record_is_ignored_with_a_note_and_replaced_on_accept(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert (await reg.accept("myapp", FakeGuard())).accepted
    path = tmp_path / "state" / ACCEPTED_FILE
    os.chmod(path, 0o664)
    reg.reload()
    assert reg.get("myapp") is None and "writable by others" in reg.describe()["acceptance_note"]
    assert (await reg.accept("myapp", FakeGuard())).accepted
    assert path.stat().st_mode & 0o777 == 0o600


def test_w1_8_the_forgery_limit_is_documented() -> None:
    assert "SAME user" in (accept_module.__doc__ or "")


# ---------------------------------------------------------------- W1-9 identity
async def test_w1_9_a_recipe_may_claim_the_test_app_and_a_state_manifest_may_not(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes" / "testapp"
    recipes.mkdir(parents=True)
    (recipes / "app.toml").write_text(TESTAPP)
    reg = make(tmp_path, TESTAPP, recipes_dir=tmp_path / "recipes")
    status = {e.name: (e.status, e.reason) for e in reg.report()}
    assert status["testapp"][0] == "pending"
    assert status["myapp"][0] == "refused" and "recipes/" in status["myapp"][1]


def test_w1_9_the_near_name_is_refused_even_from_recipes() -> None:
    with pytest.raises(ManifestError, match="first 8 characters"):
        parse_manifest("myapp", TESTAPP.replace('"0MCPTEST"', '"0MCPTESTZZ"'), may_claim_test_app=True)


# ---------------------------------------------------------------- W1-10 anchors
@pytest.mark.parametrize("old, new", [('"g_frame", "g_build_id"', '"g_frame", "g_build_id\\n"'), ('"0x00121000"', '"0x00121000\\n"')])
def test_w1_10_trailing_newlines_are_refused_in_symbol_names_and_addresses(old: str, new: str) -> None:
    refused(BASE.replace(old, new))


# ---------------------------------------------------------------- W1-11 path allow-list
@pytest.mark.parametrize("key", ["writable", "saves"])
@pytest.mark.parametrize(
    "path",
    ["sdmc:/3ds-mcp/", "sdmc:/3ds/", "sdmc:/x.bin", "sdmc:/boot.firm", "sdmc:/BOOT9STRAP/x/", "sdmc:/GM9/x/",
     "sdmc:/Nintendo 3DS/ab/", "sdmc:/Luma/x/", "sdmc:/cias/x/", "sdmc:/3dsx/y/"],
)  # fmt: skip
def test_w1_11_outside_the_allow_list_is_refused(key: str, path: str) -> None:
    refused(BASE.replace("symbols =", f'{key} = ["{path}"]\nsymbols =', 1) if key == "saves" else BASE.replace("sdmc:/3ds-mcp/myapp/", path))


@pytest.mark.parametrize("path", ["sdmc:/3ds-mcp/myapp/", "sdmc:/3DS/myapp/", "sdmc:/3ds/myapp/save.sav", "sdmc:/3ds-mcp/myapp"])
def test_w1_11_inside_the_allow_list_is_accepted(path: str) -> None:
    parse_manifest("myapp", BASE.replace("sdmc:/3ds-mcp/myapp/", path))


# ---------------------------------------------------------------- W1-12 system processes and titles
@pytest.mark.parametrize("name", ["Menu", "ROSALINA", "errdisp", "fs ", "loader"])
def test_w1_12_never_attach_names_are_refused_case_insensitively(name: str) -> None:
    refused(BASE.replace('"MYAPP"', f'"{name}"'), "never-attach")


@pytest.mark.parametrize("title_id", ["0004001000021000", "0004800000000001", "0004008C00000001", "0004013000001702", "0004000200000001"])
def test_w1_12_only_ordinary_application_titles_pass(title_id: str) -> None:
    refused(BASE.replace("000400000F3DE701", title_id), "ordinary application")


def test_w1_12_the_denylist_is_imported_not_copied() -> None:
    from threeds_mcp.gdb import policy
    from threeds_mcp.manifests import schema

    assert schema.is_denied is policy.is_denied


# ---------------------------------------------------------------- W1-13 / W1-14
async def test_w1_13_changed_while_asked_reason_is_fixed(tmp_path: Path) -> None:
    class Moving(FakeGuard):
        async def confirm(self, question: str, tool: str) -> ConfirmResult:
            (tmp_path / "state" / "manifests" / "myapp.toml").write_text(BASE.replace("size = 4", "size = 9"))
            return await super().confirm(question, tool)

    outcome = await make(tmp_path).accept("myapp", Moving())
    assert not outcome.accepted and outcome.reason == CHANGED_REASON


async def test_w1_14_regions_reach_the_facade_and_invalidate_clears_them(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert (await reg.accept("myapp", FakeGuard())).accepted
    assert reg.get("myapp").regions == ()  # type: ignore[union-attr]
    reg.refresh_boot("myapp", boot_text("bid-A", g_frame=0x121000))
    assert reg.get("myapp").regions == ((0x121000, 4),)  # type: ignore[union-attr]
    reg.invalidate_regions("myapp")
    assert reg.get("myapp").regions == () and reg.resolution("myapp") is None  # type: ignore[union-attr]
    reg.invalidate_regions("unknown")  # harmless
