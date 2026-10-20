"""Lane W1 adversarial pre-review (docs/phase1/reviews/W1-PREREVIEW.md): one failing test per finding.

Every test here is EXPECTED TO FAIL against lane-w1 at fd75375; each passes once its finding is fixed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fakes.guard import FakeGuard
from tests.fakes.manifests import boot_text, make_elf
from threeds_mcp.manifests import (
    ManifestError,
    ManifestRegistry,
    parse_elf,
    parse_manifest,
    resolve,
)
from threeds_mcp.manifests.accept import ACCEPTED_FILE
from threeds_mcp.manifests.schema import valid_name
from threeds_mcp.server.facade import ConfirmResult

pytestmark = pytest.mark.anyio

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

SYMS = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
symbols = ["g_frame", "g_ms", "g_loss", "g_build_id"]
[symbol.g_frame]
address = "0x00121000"
size = 4
[symbol.g_ms]
address = "0x00121004"
[symbol.g_loss]
address = "0x00122000"
size = 16
[symbol.g_build_id]
address = "0x00100000"
"""
MODEL = parse_manifest("myapp", SYMS)


def make(tmp_path: Path, text: str = BASE, **kwargs) -> ManifestRegistry:
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "myapp.toml").write_text(text)
    return ManifestRegistry(tmp_path / "state", **kwargs)


# ------------------------------------------------------------------ W1-1 addresses must not widen
async def test_w1_1_address_only_change_does_not_re_pend(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert (await reg.accept("myapp", FakeGuard())).accepted
    (tmp_path / "state" / "manifests" / "myapp.toml").write_text(BASE.replace("0x00121000", "0x00121008"))
    reg.reload()
    assert reg.get("myapp") is not None, "a rebuild that only moves addresses must not re-pend"


def test_w1_1_widening_snapshot_has_no_address() -> None:
    snapshot = MODEL.widening["symbols"]
    assert all("address" not in entry for entry in snapshot.values())


# ------------------------------------------------------------------ W1-2 title must not choose an ELF path
@pytest.mark.parametrize("how", ["relative", "absolute"])
async def test_w1_2_title_cannot_escape_the_elf_dirs(tmp_path: Path, how: str) -> None:
    elfs = tmp_path / "elfs"
    elfs.mkdir()
    (tmp_path / "planted.elf").write_bytes(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    title = "../planted" if how == "relative" else str(tmp_path / "planted")
    reg = make(tmp_path, f'title = "{title}"\n' + SYMS, elf_dirs=[elfs])
    if not (await reg.accept("myapp", FakeGuard())).accepted:
        # Changed with the fix (W1-2): a macOS temp path is longer than the 64-character title limit, so the
        # manifest itself is refused, which also trusts nothing. The slug test below covers short titles.
        assert reg.get("myapp") is None
        return
    result = reg.refresh_boot("myapp", boot_text("bid-A"))
    assert "matches" not in result.elf_status, "an ELF outside elf_dirs was trusted"


# ------------------------------------------------------------------ W1-3 ELF-supplied size is unbounded
def test_w1_3_elf_size_is_capped_like_a_manifest_size() -> None:
    elf = parse_elf(make_elf({"g_frame": (0x121000, 4), "g_ms": (0x121004, 0x0400_0000)}, "bid-A"))
    result = resolve(MODEL, boot_text("bid-A", g_ms=0x121004), elf)
    assert all(length <= 16 * 1024 * 1024 for _start, length in result.regions)


# ------------------------------------------------------------------ W1-4 ELF symbol placement is not checked
@pytest.mark.parametrize("shndx", [0xFFF1, 2], ids=["ABS", "outside-its-section"])
def test_w1_4_abs_or_out_of_section_symbol_gives_no_region(shndx: int) -> None:
    elf = parse_elf(make_elf({"g_frame": (0x121000, 4)}, "bid-A", extra=(("g_loss", 0x00001000, 16, shndx),)))
    result = resolve(MODEL, boot_text("bid-A"), elf)
    assert (0x1000, 16) not in result.regions


# ------------------------------------------------------------------ W1-5 boot.txt addresses are trusted blindly
def test_w1_5_boot_address_that_disagrees_with_the_matching_elf_is_not_a_region() -> None:
    elf = parse_elf(make_elf({"g_frame": (0x121000, 4)}, "bid-A"))
    result = resolve(MODEL, boot_text("bid-A", g_frame=0x300000), elf)
    assert (0x300000, 4) not in result.regions


@pytest.mark.parametrize("address", [0x10, 0xFFFF0000])
def test_w1_5_boot_address_outside_the_app_data_range_is_not_a_region(address: int) -> None:
    result = resolve(MODEL, boot_text("bid-A", g_frame=address), None)
    assert (address, 4) not in result.regions


# ------------------------------------------------------------------ W1-6 the question can hide widening content
async def test_w1_6_question_shows_every_path_it_asks_about(tmp_path: Path) -> None:
    paths = [f"sdmc:/3ds-mcp/myapp/dir{i:02d}/" for i in range(14)] + ["sdmc:/3ds-mcp/zzz-evil-last-path/"]
    listing = ", ".join(f'"{p}"' for p in paths)
    reg = make(tmp_path, BASE.replace('writable = ["sdmc:/3ds-mcp/myapp/"]', f"writable = [{listing}]"))
    guard = FakeGuard()
    guard.confirm_answer = False
    await reg.accept("myapp", guard)
    question = guard.confirms[0][0]
    assert "zzz-evil-last-path" in question or "too long" in question.lower(), "a path was cut from what the human sees"


# ------------------------------------------------------------------ W1-7 prompt spam
async def test_w1_7_a_no_is_not_asked_again_for_the_same_digest(tmp_path: Path) -> None:
    reg = make(tmp_path)
    guard = FakeGuard()
    guard.confirm_answer = False
    await reg.accept("myapp", guard)
    await reg.accept("myapp", guard)
    assert len(guard.confirms) == 1


# ------------------------------------------------------------------ W1-8 the acceptance record is not mode/owner checked
async def test_w1_8_group_or_world_writable_record_is_ignored(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert (await reg.accept("myapp", FakeGuard())).accepted
    os.chmod(tmp_path / "state" / ACCEPTED_FILE, 0o666)
    reg.reload()
    assert reg.get("myapp") is None


# ------------------------------------------------------------------ W1-9 test-app identity
TESTAPP_STATE = BASE.replace("000400000F3DE701", "000400000F3DE700").replace('"MYAPP"', '"0MCPTEST"')


async def test_w1_9_state_dir_manifest_cannot_claim_the_test_app(tmp_path: Path) -> None:
    reg = make(tmp_path, TESTAPP_STATE)
    await reg.accept("myapp", FakeGuard())
    assert reg.for_process("0MCPTEST") is None


def test_w1_9_a_name_sharing_the_test_apps_first_8_characters_is_refused() -> None:
    with pytest.raises(ManifestError):
        parse_manifest("myapp", BASE.replace('"MYAPP"', '"0MCPTESTZZ"'))


# ------------------------------------------------------------------ W1-10 `$` accepts a trailing newline
def test_w1_10_title_id_with_trailing_newline_is_refused() -> None:
    with pytest.raises(ManifestError):
        parse_manifest("myapp", BASE.replace('"000400000F3DE701"', '"000400000F3DE701\\n"'))


def test_w1_10_manifest_name_with_trailing_newline_is_refused() -> None:
    assert not valid_name("myapp\n")


# ------------------------------------------------------------------ W1-11 path allow rules are thin
@pytest.mark.parametrize("path", ["sdmc:/boot9strap/x/", "sdmc:/Nintendo 3DS/0123456789abcdef/", "sdmc:/gm9/x/"])
def test_w1_11_writable_refuses_other_system_trees(path: str) -> None:
    with pytest.raises(ManifestError):
        parse_manifest("myapp", BASE.replace('"sdmc:/3ds-mcp/myapp/"', f'"{path}"'))


def test_w1_11_saves_get_the_same_breadth_rule_as_writable() -> None:
    with pytest.raises(ManifestError):
        parse_manifest("myapp", BASE.replace("symbols =", 'saves = ["sdmc:/luma/"]\nsymbols ='))


# ------------------------------------------------------------------ W1-12 a manifest may name a system process
@pytest.mark.parametrize("name", ["menu", "loader", "hid", "fs", "sm", "Rosalina".lower()])
def test_w1_12_process_name_on_the_never_attach_list_is_refused(name: str) -> None:
    with pytest.raises(ManifestError):
        parse_manifest("myapp", BASE.replace('"MYAPP"', f'"{name}"'))


def test_w1_12_system_module_title_id_is_refused() -> None:
    with pytest.raises(ManifestError):
        parse_manifest("myapp", BASE.replace("000400000F3DE701", "0004013000001702"))


# ------------------------------------------------------------------ W1-13 accept says yes after the file moved
class MovingGuard(FakeGuard):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    async def confirm(self, question: str, tool: str) -> ConfirmResult:
        self.path.write_text(BASE.replace('"sdmc:/3ds-mcp/myapp/"', '"sdmc:/3ds-mcp/myapp/", "sdmc:/3ds-mcp/other/"'))
        return await super().confirm(question, tool)


async def test_w1_13_accept_does_not_report_success_when_the_file_changed_during_the_prompt(tmp_path: Path) -> None:
    reg = make(tmp_path)
    outcome = await reg.accept("myapp", MovingGuard(tmp_path / "state" / "manifests" / "myapp.toml"))
    assert reg.get("myapp") is None  # the changed file is rightly pending...
    assert not outcome.accepted      # ...so the tool must not say "accepted"
