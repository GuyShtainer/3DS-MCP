"""K11-FIXTURE / K11-FIXTURE-FIX: the fixture title (``fixtureapp/``) and the test mod's data agree with each other, with ``tools/own_title_ids.txt`` and
with the built ``.cia`` (when one is present: it is made on the PC worker and git-ignored, so those tests skip without it)."""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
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


def own_id_lines() -> list[int]:
    lines = (ROOT / "tools" / "own_title_ids.txt").read_text(encoding="utf-8").splitlines()
    return [int(line.split("#")[0].strip(), 16) for line in lines if line.split("#")[0].strip()]


def own_ids() -> set[int]:
    return set(own_id_lines())


def make_vars() -> dict[str, str]:
    return dict(re.findall(r"^(\w+)\s*:=\s*(\S+)", (FIXTURE / "Makefile").read_text(encoding="utf-8"), flags=re.MULTILINE))


def built_cia() -> Path:
    found = sorted(FIXTURE.glob("*.cia"))
    if not found:
        if os.environ.get("MCP_REQUIRE_FIXTURE_BUILD") == "1":
            pytest.fail("fixture .cia not built (fixtureapp/*.cia); see fixtureapp/Makefile")
        pytest.skip("fixture .cia not built (no fixtureapp/*.cia); build the ELF on the PC, then make -C fixtureapp cia")
    return found[0]


def test_the_fixture_id_is_ours_and_matches_its_makefile() -> None:
    assert TITLE_ID in own_ids()
    assert int(make_vars()["APP_UNIQUE_ID"], 16) == UNIQUE_ID
    assert TITLE_ID == 0x0004000000000000 | (UNIQUE_ID << 8)  # makerom's formula for a user application


def test_the_fixture_id_is_not_another_own_title() -> None:
    ids = own_id_lines()  # the lines as a list: a duplicated line must fail
    assert len(ids) == len(set(ids))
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
    files = sorted(p.relative_to(MOD_DIR).as_posix() for p in MOD_DIR.rglob("*") if p.is_file() and not p.name.startswith("."))
    assert files == [f"romfs/{ROMFS_FILE}"]
    assert MOD_DIR.is_dir() and TITLE_ID in own_ids() and MOD_DIR.name == f"{TITLE_ID:016X}"  # the folder name is an own id (R14 (c))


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


# ---- K11-FIXTURE-FIX: the fixture's own switch, own files, own manifest lines ----

TESTAPP = ROOT / "testapp"
FIXTURE_ELF = FIXTURE / "0MCPFIX.elf"


def run_make(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs the test app's Makefile with `-pn clean` (prints its variables, builds nothing) against an empty stand-in for devkitARM."""
    make = shutil.which("make")
    if make is None:
        pytest.skip("no make on this machine")
    (tmp_path / "3ds_rules").write_text("", encoding="utf-8")
    env = {**os.environ, "DEVKITARM": str(tmp_path)}
    return subprocess.run([make, "-pn", "-C", str(TESTAPP), *args, "clean"], capture_output=True, text=True, env=env, check=False, timeout=60)


def cfiles_of(result: subprocess.CompletedProcess[str]) -> set[str]:
    assert result.returncode == 0, result.stderr
    found = re.findall(r"^CFILES\s*:?=\s*(.*)$", result.stdout, flags=re.MULTILINE)
    assert found, "no CFILES in the make database"
    return set(found[-1].split())


def test_the_fixture_makefile_passes_the_fixture_switch() -> None:
    text = (FIXTURE / "Makefile").read_text(encoding="utf-8")
    overrides = re.search(r"^OVERRIDES\s*:=(.*?)(?:\n\n|\Z)", text, flags=re.MULTILINE | re.DOTALL)
    assert overrides
    body = overrides.group(1).replace("\\\n", " ")
    assert re.search(r"(^|\s)FIXTURE=1(\s|$)", body)
    assert "BUILD_ID=$(BUILD_ID)" in body  # the commit's 12 hex digits ride through (m4)


def test_the_release_test_app_build_leaves_out_fixture_c_and_the_fixture_build_has_it(tmp_path: Path) -> None:
    assert (TESTAPP / "source" / "fixture.c").is_file()
    assert "fixture.c" not in cfiles_of(run_make(tmp_path))
    assert "fixture.c" in cfiles_of(run_make(tmp_path, "FIXTURE=1"))


@pytest.mark.parametrize("extra", ["KITCMDS=1", "MCPPROBE=1", "FSMATRIX=1"])
def test_the_fixture_switch_is_refused_with_the_kit_probe_or_matrix_switches(tmp_path: Path, extra: str) -> None:
    result = run_make(tmp_path, "FIXTURE=1", extra)
    assert result.returncode != 0 and "FIXTURE=1 excludes" in result.stderr


@pytest.mark.parametrize("bad", ["0", "2", "yes"])
def test_the_fixture_switch_is_unset_or_exactly_one(tmp_path: Path, bad: str) -> None:
    result = run_make(tmp_path, f"FIXTURE={bad}")
    assert result.returncode != 0 and "FIXTURE must be unset or exactly 1" in result.stderr


def test_the_fixture_has_its_own_log_folder_and_the_release_app_keeps_the_test_apps() -> None:
    ident = (TESTAPP / "source" / "appident.h").read_text(encoding="utf-8")
    assert re.search(r'#ifdef MCP_FIXTURE\s+#define MCP_LOG_DIR "sdmc:/3ds-mcp/fixture"', ident)
    assert '#define MCP_LOG_DIR "sdmc:/3ds-mcp/testapp"' in ident
    for name in ("main.c", "peerctr.c", "kitrun.c"):  # no source spells a log folder itself any more
        assert "3ds-mcp/testapp" not in (TESTAPP / "source" / name).read_text(encoding="utf-8"), name
    assert "FIXTURE(" in (TESTAPP / "source" / "main.c").read_text(encoding="utf-8")


def test_the_fixture_manifest_names_its_own_folder_and_is_not_kill_safe() -> None:
    model = parse_manifest("fixture", (ROOT / "recipes" / "fixture" / "app.toml").read_text(encoding="utf-8"))
    assert list(model.writable) == ["sdmc:/3ds-mcp/fixture/"]
    assert list(model.logs) == ["sdmc:/3ds-mcp/fixture/boot.txt"]
    assert model.kill_safe is False  # a kill during a save commit is not safe


def test_the_built_fixture_elf_never_names_the_test_apps_folder() -> None:
    if not FIXTURE_ELF.is_file():
        if os.environ.get("MCP_REQUIRE_FIXTURE_BUILD") == "1":
            pytest.fail("fixture ELF not built (fixtureapp/0MCPFIX.elf)")
        pytest.skip("fixture ELF not built; build it on the PC (make -C fixtureapp elf)")
    data = FIXTURE_ELF.read_bytes()
    assert b"3ds-mcp/testapp" not in data
    assert b"3ds-mcp/fixture" in data


def test_the_fixture_formats_only_on_the_not_formatted_result() -> None:
    src = (TESTAPP / "source" / "fixture.c").read_text(encoding="utf-8")
    body = src[src.index("static Result open_save"):]
    body = body[: body.index("\n}\n")]
    guard = body.index("FIXTURE_FS_NOT_FORMATTED_DESC")
    assert guard < body.index("FSUSER_FormatSaveData"), "the format must come after the not-formatted test"
    assert 'set_status(g_fix.save_status, "save open", rc);' in body[guard:body.index("FSUSER_FormatSaveData")]


def _fixture_src() -> str:
    return (TESTAPP / "source" / "fixture.c").read_text(encoding="utf-8")


def test_save_and_ext_write_their_own_status_lines() -> None:
    src = _fixture_src()
    assert "char save_status[" in src and "char ext_status[" in src
    save = src[src.index("static void save_step"):src.index("static Result open_ext")]
    ext = src[src.index("static void ext_step"):src.index("void fixture_init")]
    assert "g_fix.save_status" in save and "g_fix.ext_status" not in save
    assert "g_fix.ext_status" in ext and "g_fix.save_status" not in ext
    assert 'printf("save: %s' in src and 'printf("ext: %s' in src


def test_the_not_formatted_guard_is_pinned_at_340_and_the_fs_module() -> None:
    src = _fixture_src()
    assert "#define FIXTURE_FS_NOT_FORMATTED_DESC 340\n" in src
    assert "R_MODULE(rc) != RM_FS || R_DESCRIPTION(rc) != FIXTURE_FS_NOT_FORMATTED_DESC" in src
    assert "src/core/file_sys/errors.h" in src and "source/processes/fs.cpp" in src
    assert "3dbrew" not in src


def test_a_counter_read_failure_is_shown_never_a_fresh_counter() -> None:
    src = _fixture_src()
    assert "static int counter_missing(Result rc)" in src
    for step, line in (("static void save_step", "save_status"), ("static void ext_step", "ext_status")):
        body = src[src.index(step):]
        body = body[: body.index("\n}\n")]
        assert "if (!counter_missing(rc))" in body, step
        assert f'set_status(g_fix.{line}, "' in body[body.index("counter_missing"):], step
        assert "if (R_FAILED(read_counter(" not in body, step


def test_the_still_card_ignores_the_fixture_keys() -> None:
    assert "a->mode != MODE_STILL" in (TESTAPP / "source" / "main.c").read_text(encoding="utf-8")
    assert "if (!fixture_active)" in _fixture_src()
