"""K11-FIXTURE: the fixture title (``fixtureapp/``) and the test mod's data agree with each other, with ``tools/own_title_ids.txt`` and
with the built ``.cia`` (when one is present: it is made on the PC worker and git-ignored, so those tests skip without it)."""

from __future__ import annotations

import os
import re
import struct
from pathlib import Path

import pytest

from threeds_mcp.install.cia import _locate, parse_cia  # noqa: PLC2701  (the NCCH offset is not public; the codeset name is read from it)
from threeds_mcp.manifests.schema import parse_manifest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtureapp"
TITLE_ID = 0x000400000F3DE900
UNIQUE_ID = 0xF3DE9
SAVE_SIZE = 128 * 1024
MOD_DIR = ROOT / "tests" / "fixtures" / "mods" / f"{TITLE_ID:016X}"
ROMFS_FILE = "data/hello.txt"
EXH_NAME_AT, EXH_SAVE_SIZE_AT, EXH_EXTDATA_AT = 0x0, 0x1C0, 0x230  # exheader offsets (3dbrew "NCCH/Extended Header")


def own_ids() -> set[int]:
    lines = (ROOT / "tools" / "own_title_ids.txt").read_text(encoding="utf-8").splitlines()
    return {int(line.split("#")[0].strip(), 16) for line in lines if line.split("#")[0].strip()}


def make_vars() -> dict[str, str]:
    return dict(re.findall(r"^(\w+)\s*:=\s*(\S+)", (FIXTURE / "Makefile").read_text(encoding="utf-8"), flags=re.MULTILINE))


def built_cia() -> Path:
    found = sorted(FIXTURE.glob("*.cia"))
    if not found:
        if os.environ.get("MCP_REQUIRE_KIT_BUILD") == "1":
            pytest.fail("fixture .cia not built (fixtureapp/*.cia); see fixtureapp/Makefile")
        pytest.skip("fixture .cia not built (no fixtureapp/*.cia); build the ELF on the PC, then make -C fixtureapp cia")
    return found[0]


def test_the_fixture_id_is_ours_and_matches_its_makefile() -> None:
    assert TITLE_ID in own_ids()
    assert int(make_vars()["APP_UNIQUE_ID"], 16) == UNIQUE_ID
    assert TITLE_ID == 0x0004000000000000 | (UNIQUE_ID << 8)  # makerom's formula for a user application


def test_the_fixture_id_is_not_another_own_title() -> None:
    assert len(own_ids()) == len(set(own_ids()))
    assert (UNIQUE_ID << 8) not in {i & 0xFFFFFFFF for i in own_ids() - {TITLE_ID}}


def test_the_fixture_shares_the_test_app_sources_and_forks_no_c() -> None:
    assert not list(FIXTURE.rglob("*.c")) and not list(FIXTURE.rglob("*.h"))
    assert make_vars()["TESTAPP"] == "../testapp"


def test_the_rsf_has_a_save_an_extdata_id_and_a_romfs_root() -> None:
    rsf = (FIXTURE / "app.rsf").read_text(encoding="utf-8")
    assert re.search(r"^\s*UseExtSaveData\s*:\s*true\b", rsf, re.MULTILINE)
    assert re.search(r"^\s*ExtSaveDataId\s*:\s*\$\(APP_EXT_SAVE_ID\)", rsf, re.MULTILINE)
    assert re.search(r"^\s*SaveDataSize\s*:\s*\$\(APP_SAVE_SIZE\)", rsf, re.MULTILINE)
    assert re.search(r"^RomFs:\s*\n\s+RootPath\s*:\s*romfs\b", rsf, re.MULTILINE)
    variables = make_vars()
    assert variables["APP_SAVE_SIZE"] == "128K" and int(variables["APP_EXT_SAVE_ID"], 16) == UNIQUE_ID


def test_the_test_mod_replaces_the_fixtures_romfs_file_with_other_bytes() -> None:
    original, mod = FIXTURE / "romfs" / ROMFS_FILE, MOD_DIR / "romfs" / ROMFS_FILE
    assert original.read_bytes() and mod.read_bytes()
    assert original.read_bytes() != mod.read_bytes()
    assert sorted(p.relative_to(MOD_DIR).as_posix() for p in MOD_DIR.rglob("*") if p.is_file()) == [f"romfs/{ROMFS_FILE}"]
    assert [p.name for p in MOD_DIR.parent.iterdir()] == [MOD_DIR.name]  # the folder name is an own id (R14 (c))


def test_the_manifest_agrees_with_the_ids() -> None:
    model = parse_manifest("fixture", (ROOT / "recipes" / "fixture" / "app.toml").read_text(encoding="utf-8"))
    assert int(model.title_id, 16) == TITLE_ID and model.save_size == SAVE_SIZE
    assert len(model.process_name) <= 8


def test_the_built_cia_carries_the_id_the_save_the_extdata_id_and_the_manifests_process_name() -> None:
    data = built_cia().read_bytes()
    located = _locate(data)
    assert located.title_id == TITLE_ID
    exheader = data[located.content_at + 0x200 : located.content_at + 0x600]
    assert struct.unpack_from("<Q", exheader, EXH_SAVE_SIZE_AT)[0] == SAVE_SIZE
    assert struct.unpack_from("<Q", exheader, EXH_EXTDATA_AT)[0] == UNIQUE_ID
    assert parse_cia(data).save_size == SAVE_SIZE
    process_name = exheader[EXH_NAME_AT : EXH_NAME_AT + 8].rstrip(b"\0").decode("ascii")
    model = parse_manifest("fixture", (ROOT / "recipes" / "fixture" / "app.toml").read_text(encoding="utf-8"))
    assert process_name == model.process_name == "0MCPFIX"
