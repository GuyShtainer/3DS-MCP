"""The rules that keep the frozen key honest (AUTO-UPDATE-PLAN 4.2): one test per rule, each fails when its rule is broken."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.rosalina.test_frozen_key import CC, FILES, LIST, REPO, fk, key, make_tree, vars_for

pytestmark = pytest.mark.skipif(CC is None, reason="no host C compiler")


def write(rm: Path, name: str, text: str) -> None:
    path = rm / "src" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def run_rules(rm: Path) -> list[str]:
    fl = fk.parse_list((rm / "frozen.list").read_text())
    dirs = [rm / "src" / "core", rm / "src" / "glue"]
    return fk.check_all(fl, rm / "src", rm, include_dirs=dirs)


def test_the_clean_fixture_passes(tmp_path):
    assert run_rules(make_tree(tmp_path)) == []


# rule 1: one dedicated frozen header
def test_rule1_a_frozen_file_including_another_project_header_fails(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/cmd.h", "#define CMD 1\n")
    write(rm, "core/seal.c", FILES["core/seal.c"] + '#include "cmd.h"\n')
    with pytest.raises(fk.FrozenError, match=r"include: core/cmd\.h"):
        run_rules(rm)


def test_rule1_the_walk_is_transitive_through_the_allowed_headers(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/cmd.h", "#define CMD 1\n")
    write(rm, "core/seal.h", '#include "cmd.h"\nint seal(void);\n')  # the pair header drags a project header in
    with pytest.raises(fk.FrozenError, match=r"core/cmd\.h.*included by seal\.h"):
        run_rules(rm)


def test_rule1_an_angle_include_that_resolves_inside_the_tree_fails(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/cmd.h", "#define CMD 1\n")
    write(rm, "core/seal.c", FILES["core/seal.c"] + "#include <cmd.h>\n")
    with pytest.raises(fk.FrozenError, match=r"core/cmd\.h"):
        run_rules(rm)


def test_rule1_a_quoted_include_nobody_can_find_fails(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/seal.c", FILES["core/seal.c"] + '#include "nowhere.h"\n')
    with pytest.raises(fk.FrozenError, match="nowhere.h"):
        run_rules(rm)


def test_rule1_no_dedicated_header_in_the_list_fails(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "frozen.list").write_text(LIST.replace("header glue/frozen.h\n", ""))
    with pytest.raises(fk.FrozenError, match="no dedicated frozen header"):
        run_rules(rm)


# rule 2: nothing that varies per build or per checkout
@pytest.mark.parametrize("bad", ["__FILE__", "__DATE__", "__TIME__", "__TIMESTAMP__", "assert(1)", "MCP_BUILD_NUMBER",
                                 "MCP_SIZE_CAP"])
def test_rule2_a_banned_token_in_a_frozen_file_fails(tmp_path, bad):
    rm = make_tree(tmp_path)
    write(rm, "core/seal.c", FILES["core/seal.c"] + f"static const char *x = {bad};\n")
    with pytest.raises(fk.FrozenError, match="uses"):
        run_rules(rm)


def test_rule2_a_banned_token_in_the_frozen_header_fails(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "glue/frozen.h", FILES["glue/frozen.h"] + "#define W __DATE__\n")
    with pytest.raises(fk.FrozenError, match=r"frozen\.h: uses __DATE__"):
        run_rules(rm)


def test_rule2_a_banned_token_in_a_comment_or_a_string_is_fine(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/seal.c", FILES["core/seal.c"] + '/* no __FILE__ here */\nconst char *s = "__DATE__ assert";\n')
    assert run_rules(rm) == []


def test_rule2_a_source_path_in_the_E_output_fails_the_key(tmp_path):
    rm = make_tree(tmp_path)
    flags = fk.normalize_flags(vars_for(rm))
    src = rm / "src/core/path.c"
    src.write_text("const char *where = __FILE__;\n")
    with pytest.raises(fk.FrozenError, match="holds the path"):
        fk.preprocess(CC or "cc", flags, src, [str(src)])
    # and a file with no path in its output passes the same call
    assert b"seal" in fk.preprocess(CC or "cc", flags, rm / "src/core/seal.c", [str(src)])


def test_rule2_a_path_written_into_cflags_is_refused(tmp_path):
    rm = make_tree(tmp_path)
    mv = vars_for(rm)
    with pytest.raises(fk.FrozenError, match="would depend on the machine"):
        fk.normalize_flags({**mv, "CFLAGS": f"-Os -specs={rm}/x.specs"})


# rule 4: the early file's calls
def test_rule4_a_call_to_an_unfrozen_function_fails_and_lists_the_call(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "glue/early.c", FILES["glue/early.c"] + "int more(void){ return unfrozen_helper(2); }\n")
    with pytest.raises(fk.FrozenError, match=r"early: glue/early\.c: calls unfrozen_helper"):
        run_rules(rm)


def test_rule4_frozen_allowed_and_handoff_calls_pass_and_the_list_is_printed(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "glue/early.c", FILES["glue/early.c"] + "int tail(void){ handoff_call(); return 0; }\n")
    fl = fk.parse_list((rm / "frozen.list").read_text())
    bad, calls = fk.check_early_calls(fl, rm / "src")
    assert bad == []
    assert {"seal", "LightLock_Init", "handoff_call"} <= set(calls)  # the grep the plan wants listed


def test_rule4_calls_in_comments_and_strings_do_not_count(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "glue/early.c", FILES["glue/early.c"] + '/* sneaky(1) */ const char *s = "also_sneaky(2)";\n')
    assert run_rules(rm) == []


def test_rule4_the_early_file_still_pending_is_not_checked_yet(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "src/glue/early.c").unlink()
    fl = fk.parse_list((rm / "frozen.list").read_text())
    assert fk.check_early_calls(fl, rm / "src") == ([], [])


# F1: not -flto
def test_f1_a_frozen_file_in_cold_objs_fails(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "patches/P1-makefile-mcp-sources.patch").write_text(
        "+COLD_OBJS :=\tini.o seal.o \\\n+\t\tpage.o\n+$(COLD_OBJS): CFLAGS += -flto\n")
    with pytest.raises(fk.FrozenError, match=r"cold: core/seal\.c"):
        run_rules(rm)


def test_f1_a_p1_without_the_cold_list_is_an_error_so_the_assumption_cannot_rot(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "patches/P1-makefile-mcp-sources.patch").write_text("+nothing\n")
    with pytest.raises(fk.FrozenError, match="COLD_OBJS"):
        run_rules(rm)


# waivers
def test_a_waiver_turns_the_violation_into_a_warning_and_a_stale_waiver_fails(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/cmd.h", "#define CMD 1\n")
    write(rm, "core/seal.c", FILES["core/seal.c"] + '#include "cmd.h"\n')
    (rm / "frozen.list").write_text(LIST + "waive include core/cmd.h\n")
    assert run_rules(rm) == ["waived include: core/cmd.h: a project header other than the frozen header, included by seal.c"]
    (rm / "src/core/seal.c").write_text(FILES["core/seal.c"])  # the fix lands; the waiver is now stale
    with pytest.raises(fk.FrozenError, match="stale: 'waive include core/cmd.h'"):
        run_rules(rm)


# the real tree
def test_the_real_tree_passes_with_exactly_the_two_documented_waivers():
    rm = REPO / "rosalina-mcp"
    fl = fk.parse_list((rm / "frozen.list").read_text())
    waived = fk.check_all(fl, rm / "src", rm, include_dirs=[rm / "src" / "core", rm / "src" / "glue"])
    assert [w.split(":")[0] + ":" + w.split(":")[1] for w in waived] == ["waived include: core/ini.h", "waived cold: core/autostart.c"]


def test_the_real_p1_still_has_the_makefile_shape_the_plan_assumes():
    p1 = (REPO / "rosalina-mcp/patches/P1-makefile-mcp-sources.patch").read_text()
    for needle in ("$(MCP_DEFINES)", "COLD_OBJS", "-flto"):
        assert needle in p1
    assert {"autostart.c", "cmd_title.c", "page.c"} <= fk.cold_objs(p1)
