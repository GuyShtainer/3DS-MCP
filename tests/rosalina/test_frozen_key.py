"""The frozen key (AUTO-UPDATE-PLAN 4.2, test rows P8) over a temp tree, with the host C compiler standing in for arm gcc.

Each row builds a small rosalina-mcp tree (frozen list, patch series, pins, two frozen files and their headers, one file that
is not frozen) and asks `frozen_key.compute_key` for the key before and after one change."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.rosalina.test_build_number import env, make_tree as bn_make_tree  # noqa: F401  (env is a fixture)

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "rosalina-mcp" / "tools" / "frozen_key.py"
_spec = importlib.util.spec_from_file_location("frozen_key", TOOL)
assert _spec is not None and _spec.loader is not None
fk = importlib.util.module_from_spec(_spec)
sys.modules["frozen_key"] = fk  # dataclasses looks the module up by name
_spec.loader.exec_module(fk)

CC = shutil.which("cc")
pytestmark = pytest.mark.skipif(CC is None, reason="no host C compiler")

LIST = """\
early  glue/early.c
source core/seal.c
source core/later.c pending
header glue/frozen.h
handoff handoff_call
allow LightLock_*
"""
P1_TEXT = """\
+COLD_OBJS :=	ini.o page.o
+$(COLD_OBJS): CFLAGS += -flto
"""
FILES = {
    "glue/frozen.h": "#define MARKER \"/luma/mcp/m\"\n#define LIMIT 5\n",
    "glue/early.c": '#include "frozen.h"\n#include <stdint.h>\nvoid LightLock_Init(void*);\nint early(void){ LightLock_Init(0); return LIMIT + seal(); }\n',
    "core/seal.h": "int seal(void);\n",
    "core/seal.c": '#include "seal.h"\n#include "frozen.h"\n/* a comment */\nint seal(void){ return LIMIT; }\n',
    "core/other.c": "int other(void){ return 1; }\n",
}
CFLAGS = "-g -std=gnu11 -Os -D__3DS__ -DMCP_LOSSLESS -DMCP_BUILD_NUMBER=7u -DMCP_SIZE_CAP=204288u"


def make_tree(root: Path) -> Path:
    """Write the fixture under root/rosalina-mcp and return that folder."""
    rm = root / "rosalina-mcp"
    (rm / "patches").mkdir(parents=True)
    (rm / "frozen.list").write_text(LIST)
    (rm / "patches" / "series").write_text("# order\nP1-makefile-mcp-sources.patch\nP2-menu.patch\n")
    (rm / "patches" / "P1-makefile-mcp-sources.patch").write_text(P1_TEXT)
    (rm / "patches" / "P2-menu.patch").write_text("menu patch\n")
    (rm / "pins.env").write_text("LUMA_COMMIT=abc123\nBUILD_NAME=mcp-0  # moves often\nSIZE_CAP=1\n")
    for name, text in FILES.items():
        path = rm / "src" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return rm


def vars_for(rm: Path, cflags: str = CFLAGS, extra_inc: str = "") -> dict[str, str]:
    """The probe's variables as they would look in the checkout that holds `rm`."""
    cur = str(rm)  # stands in for the Luma folder: the real CURDIR holds source/mcp/core, here src/core
    inc = f"-I{cur}/src/core -I{cur}/src/glue -I/opt/dkp/libctru/include {extra_inc}"
    return {"CURDIR": cur, "DEVKITPRO": "/opt/dkp", "CFLAGS": cflags, "INCLUDE": inc}


def key(rm: Path, mv: dict[str, str] | None = None, toolchain: str = "gcc 1;dkp 1", strict: bool = False):
    return fk.compute_key(rm, rm / "src", mv or vars_for(rm), CC, toolchain, strict)


def test_the_same_tree_gives_the_same_key_twice(tmp_path):
    rm = make_tree(tmp_path)
    assert key(rm).key == key(rm).key
    assert len(key(rm).key) == 64


def test_p8_a_frozen_file_edit_changes_the_key(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    (rm / "src/core/seal.c").write_text(FILES["core/seal.c"].replace("return LIMIT;", "return LIMIT + 1;"))
    assert key(rm).key != before


def test_p8_an_included_header_edit_changes_the_key(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    (rm / "src/glue/frozen.h").write_text(FILES["glue/frozen.h"].replace("LIMIT 5", "LIMIT 6"))
    assert key(rm).key != before  # the header is not a frozen file itself: only its expansion carries the change


def test_p8_a_cflags_value_change_changes_the_key(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    assert key(rm, vars_for(rm, CFLAGS.replace("-Os", "-O2"))).key != before
    assert key(rm, vars_for(rm, CFLAGS + " -DMCP_ARM")).key != before  # one more -D changes it too


def test_p8_a_non_frozen_file_edit_does_not_change_the_key(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    (rm / "src/core/other.c").write_text("int other(void){ return 2; }\n")
    (rm / "src/core/new_unfrozen.c").write_text("int n;\n")
    assert key(rm).key == before


def test_p8_the_build_number_and_size_cap_alone_do_not_change_the_key(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    assert key(rm, vars_for(rm, CFLAGS.replace("7u", "8u").replace("204288u", "99999999u"))).key == before


def test_p8_define_order_does_not_change_the_key(tmp_path):
    rm = make_tree(tmp_path)
    shuffled = "-g -std=gnu11 -Os -DMCP_LOSSLESS -D__3DS__ -DMCP_BUILD_NUMBER=7u -DMCP_SIZE_CAP=204288u"
    assert key(rm, vars_for(rm, shuffled)).key == key(rm).key


def test_p8_a_comment_only_edit_does_not_change_the_key(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    (rm / "src/core/seal.c").write_text(FILES["core/seal.c"].replace("a comment", "another comment, longer"))
    assert key(rm).key == before  # the preprocessed text has no comments


def test_p8_one_commit_in_two_worktrees_gives_one_key(tmp_path):
    repo = tmp_path / "main"
    make_tree(repo)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run([*git, "add", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "c"], cwd=repo, check=True)
    other = tmp_path / "second-worktree-with-a-longer-name"
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(other)], cwd=repo, check=True)
    k1 = key(repo / "rosalina-mcp")
    k2 = key(other / "rosalina-mcp")
    assert k1.key == k2.key
    assert vars_for(repo / "rosalina-mcp")["INCLUDE"] != vars_for(other / "rosalina-mcp")["INCLUDE"]  # the paths did differ


def test_p1_a_new_cold_name_does_not_move_the_key_but_a_line_for_a_frozen_object_does(tmp_path):
    """C1: P1 enters the key without the object names of COLD_OBJS; any other line of it moves the key."""
    rm = make_tree(tmp_path)
    p1 = rm / "patches/P1-makefile-mcp-sources.patch"
    before = key(rm).key
    p1.write_text(P1_TEXT.replace("page.o", "page.o cmd_new.o"))
    assert key(rm).key == before  # a name on the same line
    p1.write_text("+COLD_OBJS :=\tini.o page.o \\\n+\t\tcmd_new.o cmd_newer.o\n+$(COLD_OBJS): CFLAGS += -flto\n")
    assert key(rm).key == before  # names on a new line (one more line in the hunk)
    p1.write_text(P1_TEXT + "+trial.o: CFLAGS += -O3\n")
    assert key(rm).key != before  # a frozen object given its own flags
    p1.write_text(P1_TEXT.replace("-flto", "-flto -fno-inline"))
    assert key(rm).key != before  # the flags every cold object gets
    (rm / "patches/P2-menu.patch").write_text("menu patch, changed\n")
    p1.write_text(P1_TEXT)
    assert key(rm).key != before


def test_p1_key_bytes_keep_everything_but_the_object_names_and_the_hunk_counts():
    text = "@@ -24,15 +24,15 @@ x\n+A := 1\n+COLD_OBJS :=\ta.o b.o \\\n+\t\tc.o\n+$(COLD_OBJS): CFLAGS += -flto\n+B := 2\n"
    got = fk.p1_key_bytes(text)
    assert got == "@@ x\n+A := 1\n+COLD_OBJS :=\n+$(COLD_OBJS): CFLAGS += -flto\n+B := 2\n"
    assert fk.p1_key_bytes(text.replace("c.o", "c.o d.o").replace("+24,15", "+24,16")) == got


def test_the_real_p1_is_not_moved_by_a_new_cold_name():
    p1 = (REPO / "rosalina-mcp/patches/P1-makefile-mcp-sources.patch").read_text()
    longer = p1.replace("numtext.o", "numtext.o newcold.o", 1)
    assert longer != p1 and fk.p1_key_bytes(longer) == fk.p1_key_bytes(p1)
    assert fk.p1_key_bytes(p1.replace("-fstack-usage", "-fstack-usage -O1", 1)) != fk.p1_key_bytes(p1)


def test_the_pins_that_enter_are_the_luma_commit_only(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    (rm / "pins.env").write_text("LUMA_COMMIT=abc123\nBUILD_NAME=mcp-9\nSIZE_CAP=777\n")
    assert key(rm).key == before
    (rm / "pins.env").write_text("LUMA_COMMIT=def456\nBUILD_NAME=mcp-0\n")
    assert key(rm).key != before


def test_the_toolchain_line_changes_the_key(tmp_path):
    rm = make_tree(tmp_path)
    assert key(rm).key != key(rm, toolchain="gcc 2;dkp 1").key


def test_a_pending_file_is_recorded_missing_and_its_arrival_changes_the_key(tmp_path):
    rm = make_tree(tmp_path)
    first = key(rm)
    assert first.missing == ["core/later.c"]
    (rm / "src/core/later.c").write_text("int later(void){ return 0; }\n")
    second = key(rm)
    assert second.missing == [] and second.key != first.key


def test_a_listed_file_that_is_missing_is_a_clear_error_not_an_empty_hash(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "src/core/seal.c").unlink()
    with pytest.raises(fk.FrozenError, match=r"missing: core/seal\.c"):
        key(rm)


def test_strict_makes_a_missing_pending_file_an_error(tmp_path):
    rm = make_tree(tmp_path)
    with pytest.raises(fk.FrozenError, match=r"later\.c"):
        key(rm, strict=True)


def test_an_include_path_outside_the_roots_is_refused(tmp_path):
    rm = make_tree(tmp_path)
    with pytest.raises(fk.FrozenError, match="outside CURDIR and DEVKITPRO"):
        key(rm, vars_for(rm, extra_inc="-I/elsewhere/include"))


def test_a_compiler_failure_is_an_error_with_its_text(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "src/core/seal.c").write_text("#include <no_such_header_anywhere.h>\nint seal(void){ return 1; }\n")
    with pytest.raises(fk.FrozenError, match="no_such_header_anywhere"):
        key(rm)


def test_parse_list_refuses_bad_lines(tmp_path):
    for bad in ("source\n", "source a.c b\n", "frobnicate x\n", "waive nothing a.c\n", "header a.h\nheader b.h\n",
                "source a.c\nsource a.c\n", "early a.c\nearly b.c\n"):
        with pytest.raises(fk.FrozenError):
            fk.parse_list(bad)


def test_read_make_vars_needs_curdir_and_cflags():
    with pytest.raises(fk.FrozenError, match="CURDIR"):
        fk.read_make_vars("CFLAGS=-O2\n")
    assert fk.read_make_vars("CURDIR=/a\nCFLAGS=-O2\nINCLUDE=-I/a\n")["INCLUDE"] == "-I/a"


def test_the_cli_prints_one_json_line_and_exit_2_on_a_broken_tree(tmp_path, capsys):
    rm = make_tree(tmp_path)
    mv = tmp_path / "vars.txt"
    vv = vars_for(rm)
    mv.write_text("".join(f"{k}={v}\n" for k, v in vv.items()))
    args = ["key", "--rm", str(rm), "--src-root", str(rm / "src"), "--make-vars", str(mv), "--cc", CC or "cc",
            "--toolchain-line", "gcc 1;dkp 1"]
    assert fk.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["frozen_key"] == key(rm).key and out["missing"] == ["core/later.c"]
    (rm / "src/core/seal.c").unlink()
    assert fk.main(args) == 2
    assert "seal.c" in capsys.readouterr().err


# ---- the real tree -------------------------------------------------------------------------------------------------


def test_the_real_frozen_list_parses_and_its_existing_files_preprocess_the_same_twice():
    rm = REPO / "rosalina-mcp"
    fl = fk.parse_list((rm / "frozen.list").read_text())
    assert {e.path for e in fl.entries if not e.pending} == {"core/trial.c", "core/sha256.c", "core/bootgate.c", "glue/mcp_early.c", "glue/mcp_trial.c", "glue/mcp_frozen.h"}
    mv = {"CURDIR": str(rm), "DEVKITPRO": "/opt/dkp", "CFLAGS": "-std=gnu11 -Os -D__3DS__ -DMCP_BUILD_NUMBER=3u",
          "INCLUDE": f"-I{rm}/src/core -I{rm}/src/glue"}
    a = fk.compute_key(rm, rm / "src", mv, CC or "cc", "t")
    b = fk.compute_key(rm, rm / "src", mv, CC or "cc", "t")
    assert a.key == b.key
    assert a.missing == []  # AU3b2: the early file is joined to the build and nothing in frozen.list is pending any more
    assert len(a.waived) == 0


# C4: the key's first 8 bytes become two defines; both are stamps, so they cannot enter the key they carry
def test_c4_the_key_stamps_leave_the_key_unchanged(tmp_path):
    rm = make_tree(tmp_path)
    before = key(rm).key
    stamped = CFLAGS + " -DMCP_FROZEN_KEY_A=0x12345678u -DMCP_FROZEN_KEY_B=0x9abcdef0u"
    assert key(rm, vars_for(rm, stamped)).key == before
    assert "MCP_FROZEN_KEY_A" in fk.STAMP_DEFINES and "MCP_FROZEN_KEY_B" in fk.STAMP_DEFINES


def test_c4_a_frozen_file_may_not_name_the_key_stamps(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "src/core/seal.c").write_text(FILES["core/seal.c"] + "unsigned k = MCP_FROZEN_KEY_A;\n")
    with pytest.raises(fk.FrozenError, match="uses MCP_FROZEN_KEY_A"):
        key(rm)


def key_defines(env, tmp_path, key_text: str, missing: str):
    tree = bn_make_tree(tmp_path / "t")
    script = f'set -eu; set -- lib; . "$0"; FROZEN_KEY={key_text!r}; FROZEN_MISSING={missing!r}; frozen_key_defines'
    return subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)


HEX = "0123456789abcdef" * 4


def test_c4_the_defines_are_bytes_0_to_3_and_4_to_7_of_the_key(env, tmp_path):
    done = key_defines(env, tmp_path, HEX, "[]")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "-DMCP_FROZEN_KEY_A=0x01234567u -DMCP_FROZEN_KEY_B=0x89abcdefu"


def test_c4_a_missing_frozen_file_gives_zeros_and_a_bad_key_stops(env, tmp_path):
    done = key_defines(env, tmp_path, HEX, '["glue/mcp_trial.c"]')
    assert done.returncode == 0 and done.stdout == "-DMCP_FROZEN_KEY_A=0x0u -DMCP_FROZEN_KEY_B=0x0u"
    for n, bad in enumerate(("", "ABCD" * 16, HEX[:-1])):  # empty, not lower-case hex, 63 characters
        assert key_defines(env, tmp_path / f"bad{n}", bad, "[]").returncode != 0


def test_au1c_an_index_line_of_a_patch_does_not_move_the_key(tmp_path):
    """F8: an unrelated file added to P1 brings a new `index` line; the key must not change."""
    rm = make_tree(tmp_path)
    p1 = rm / "patches/P1-makefile-mcp-sources.patch"
    p2 = rm / "patches/P2-menu.patch"
    p1.write_text("index 1111111..2222222 100644\n" + P1_TEXT)
    p2.write_text("index 3333333..4444444 100644\nmenu patch\n")
    before = key(rm).key
    p1.write_text("index 1111111..9999999 100644\n" + P1_TEXT)
    p2.write_text("index aaaaaaa..bbbbbbb\nmenu patch\n")
    assert key(rm).key == before
    p2.write_text("index aaaaaaa..bbbbbbb\nmenu patch, changed\n")
    assert key(rm).key != before  # a real change still moves it


def test_au1c_a_frozen_object_on_the_cold_list_and_the_waive_lines_enter_the_key(tmp_path):
    """F9: a waived frozen object on the cold list and the waive lines are key components of their own."""
    rm = make_tree(tmp_path)
    (rm / "frozen.list").write_text(LIST + "waive cold core/seal.c\n")
    p1 = rm / "patches/P1-makefile-mcp-sources.patch"
    p1.write_text(P1_TEXT.replace("page.o", "page.o seal.o"))
    on = key(rm)
    assert fk.cold_frozen(fk.parse_list((rm / "frozen.list").read_text()), rm) == ["core/seal.c"]
    assert on.components["cold:frozen"] != fk._digest(b"")  # the name is in the key
    assert on.components["waive"] != fk._digest(b"")  # so is the waive line
    p1.write_text(P1_TEXT)  # seal.o taken off the cold list: the waive is now stale, so the key refuses
    with pytest.raises(fk.FrozenError, match="stale"):
        key(rm)
    (rm / "frozen.list").write_text(LIST)
    assert key(rm).components["cold:frozen"] == fk._digest(b"")  # nothing on the list: the component is empty


def test_au1c_a_pattern_on_the_cold_list_is_refused(tmp_path):
    """F10: `%.o` could hide any frozen object; it is refused, not dropped."""
    rm = make_tree(tmp_path)
    (rm / "patches/P1-makefile-mcp-sources.patch").write_text(P1_TEXT.replace("page.o", "%.o"))
    with pytest.raises(fk.FrozenError, match="not a plain"):
        key(rm)
    with pytest.raises(fk.FrozenError, match="not a plain"):
        fk.check_cold(fk.parse_list(LIST), rm)


# AU3a G9b: the packing tools are part of the key only for a packed build
def add_pack_files(rm: Path) -> Path:
    d = rm.parent / "threeds_mcp" / "rosalina"
    d.mkdir(parents=True)
    for name in fk.PACK_FILES:
        (d / name).write_text(f"# {name}\n")
    return d


def test_g9b_pack_on_and_off_give_different_keys_and_a_pack_file_edit_moves_only_the_packed_key(tmp_path):
    rm = make_tree(tmp_path)
    d = add_pack_files(rm)

    def k(pack):
        return fk.compute_key(rm, rm / "src", vars_for(rm), CC, "gcc 1;dkp 1", False, pack=pack).key

    off, on = k(False), k(True)
    assert off != on
    (d / "blz.py").write_text("# blz.py\n# one byte more\n")
    assert k(False) == off and k(True) != on


def test_g9b_a_packed_key_with_a_missing_pack_file_is_an_error(tmp_path):
    rm = make_tree(tmp_path)
    d = add_pack_files(rm)
    (d / "cxi.py").unlink()
    with pytest.raises(fk.FrozenError):
        fk.compute_key(rm, rm / "src", vars_for(rm), CC, "gcc 1;dkp 1", False, pack=True)


# AU3a: a frozen file under glue/ may include a header of core/ even when the build's own -I list does not reach it
def test_a_glue_file_finds_a_core_header_without_the_build_include_paths(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "src/glue/early.c").write_text('#include "frozen.h"\n#include "seal.h"\nint early(void){ return seal() + LIMIT; }\n')
    mv = vars_for(rm)
    mv["INCLUDE"] = "-I/opt/dkp/libctru/include"
    assert len(key(rm, mv).key) == 64
