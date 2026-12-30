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


# C3: comments and strings are stripped in one pass; an #include must be followed by < or "
def test_c3_a_comment_start_inside_a_string_hides_nothing():
    code = fk.strip_code('const char *s = "/*"; int call_me(void){ return other(1); } /* real */ // x\n')
    assert "other" in code and "real" not in code and "/*" not in code
    assert fk.list_calls('const char *s = "/*"; int f(void){ return hidden(1); }\n/* a */') == ["f", "hidden"]
    assert fk.list_calls('int f(void){ return a(1); } // "\nint g(void){ return b(2); }\n') == ["a", "b", "f", "g"]  # a quote in a comment starts no string


def test_c3_a_string_start_inside_a_comment_hides_nothing():
    assert fk.list_calls('/* " */ int f(void){ return seen(1); } /* " */') == ["f", "seen"]


@pytest.mark.parametrize("line", ["#include MACRO", "#  include SOME(x)", "#include"])
def test_c3_an_include_not_followed_by_a_bracket_or_quote_fails(tmp_path, line):
    rm = make_tree(tmp_path)
    write(rm, "core/seal.c", FILES["core/seal.c"] + line + "\n")
    with pytest.raises(fk.FrozenError, match="followed by < or"):
        run_rules(rm)


def test_c3_an_include_in_a_comment_is_not_an_include(tmp_path):
    rm = make_tree(tmp_path)
    write(rm, "core/seal.c", FILES["core/seal.c"] + "/* #include MACRO */\n// #include X\n")
    assert run_rules(rm) == []


# C2: the calls of every frozen object, read with nm (a stub that prints the object's own text stands in for arm nm)
NM = "#!/bin/sh\nfor a; do f=$a; done\ncat \"$f\"\n"
OBJ_LIST = LIST.replace("source core/later.c pending\n", "source core/later.c pending\nsource core/trial.c\n")


def objects(tmp_path, files: dict[str, str], extra_list: str = "", require_all: bool = False):
    rm = make_tree(tmp_path)
    (rm / "frozen.list").write_text(OBJ_LIST + extra_list)
    nm = tmp_path / "nm-stub"
    nm.write_text(NM)
    nm.chmod(0o755)
    objs = tmp_path / "objs"
    objs.mkdir()
    for name, text in files.items():
        (objs / name).write_text(text)
    fl = fk.parse_list((rm / "frozen.list").read_text())
    return fk.check_objects(fl, objs, str(nm), require_all)


SEAL_O = "00000000 T seal\n00000010 T TrialFs_Open\n         U LightLock_Init\n         U __aeabi_uidiv\n"


def test_c2_a_trial_object_calling_an_unfrozen_function_fails(tmp_path):
    bad, notes = objects(tmp_path, {"seal.o": SEAL_O, "trial.o": "00000000 T trial\n         U fsseq_module_swap\n"})
    assert bad == ["core/trial.c: its object calls fsseq_module_swap, which is neither frozen, allowed nor a compiler helper"]
    assert notes == []


def test_c2_trial_calling_only_functions_another_frozen_object_defines_passes(tmp_path):
    bad, _ = objects(tmp_path, {"seal.o": SEAL_O, "trial.o": "00000000 T trial\n         U TrialFs_Open\n         U seal\n"})
    assert bad == []


def test_c2_allow_lines_and_compiler_helpers_pass_and_an_unlisted_libc_name_fails(tmp_path):
    ok = "00000000 T trial\n         U LightLock_Lock\n         U __aeabi_idivmod\n         U __gnu_thumb1_case_uqi\n"
    assert objects(tmp_path / "a", {"trial.o": ok})[0] == []
    bad, _ = objects(tmp_path / "b", {"trial.o": ok + "         U strcpy\n"})
    assert [b.split(" its object calls ")[1].split(",")[0] for b in bad] == ["strcpy"]


EARLY_O = "00000000 T early\n         U handoff_call\n         U LightLock_Init\n"


def test_g3_only_the_early_object_may_call_a_handoff_function(tmp_path):
    bad, _ = objects(tmp_path / "a", {"early.o": EARLY_O, "seal.o": SEAL_O})
    assert bad == []
    bad, _ = objects(tmp_path / "b", {"early.o": EARLY_O, "trial.o": "00000000 T trial\n         U handoff_call\n"})
    assert bad == ["core/trial.c: its object calls handoff_call, which is neither frozen, allowed nor a compiler helper"]


def test_c2_a_listed_file_with_no_object_is_not_an_error(tmp_path):
    assert objects(tmp_path, {}) == ([], [])  # pending, or empty in this build


def test_m8_in_an_auto_build_a_listed_file_with_no_object_is_an_error(tmp_path):
    ok = "00000000 T trial\n         U LightLock_Lock\n"
    bad, _ = objects(tmp_path / "a", {"trial.o": ok, "seal.o": SEAL_O, "early.o": EARLY_O, "later.o": "00000000 T later\n"}, require_all=True)
    assert bad == []  # every listed compiled file has its object
    bad, _ = objects(tmp_path / "b", {"seal.o": SEAL_O, "early.o": EARLY_O, "later.o": "00000000 T later\n"}, require_all=True)
    assert bad == ["core/trial.c: no object was built for this frozen file"]
    assert objects(tmp_path / "c", {"seal.o": SEAL_O, "early.o": EARLY_O})[0] == []  # without the flag nothing changes


def test_c2_an_object_with_only_lto_bytecode_is_an_error_unless_it_has_a_waive_cold_line(tmp_path):
    lto = "00000000 D __gnu_lto_v1\n"
    bad, _ = objects(tmp_path / "a", {"trial.o": lto})
    assert bad == ["core/trial.c: the object holds only LTO bytecode, so its calls cannot be read"]
    bad, notes = objects(tmp_path / "b", {"trial.o": lto}, "waive cold core/trial.c\n")
    assert bad == [] and notes == ["core/trial.c: only LTO bytecode, its calls were not read (waive cold)"]


def test_c2_an_nm_that_fails_stops_the_check(tmp_path):
    rm = make_tree(tmp_path)
    fl = fk.parse_list((rm / "frozen.list").read_text())
    (tmp_path / "seal.o").write_text("x")
    with pytest.raises(fk.FrozenError, match="could not read"):
        fk.check_objects(fl, tmp_path, "false")


def test_m8_a_project_object_outside_the_frozen_list_defining_an_allowed_name_fails(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "frozen.list").write_text(OBJ_LIST)
    nm = tmp_path / "nm-stub"
    nm.write_text(NM)
    nm.chmod(0o755)
    objs = tmp_path / "objs"
    objs.mkdir()
    (objs / "seal.o").write_text(SEAL_O)  # frozen: defines TrialFs_Open, not looked at
    (objs / "other.o").write_text("00000000 T LightLock_Lock\n00000004 T fine\n")
    (objs / "luma.o").write_text("00000000 T LightLock_Init\n")  # not a project source: not judged
    fl = fk.parse_list((rm / "frozen.list").read_text())
    bad = fk.check_allowed_defs(fl, objs, str(nm), {"seal", "other"}, str(nm))
    assert bad == ["other.o: a project object outside the frozen list defines LightLock_Lock, which an allow line trusts"]
    (objs / "other.o").write_text("00000004 T fine\n")
    assert fk.check_allowed_defs(fl, objs, str(nm), {"seal", "other"}, str(nm)) == []


def test_f4_an_lto_object_is_read_with_the_lto_nm_and_one_it_cannot_read_fails(tmp_path):
    rm = make_tree(tmp_path)
    (rm / "frozen.list").write_text(OBJ_LIST)
    fl = fk.parse_list((rm / "frozen.list").read_text())
    objs = tmp_path / "objs"
    objs.mkdir()
    (objs / "other.o").write_text("00000000 D __gnu_lto_v1\n")
    nm, lto_nm = tmp_path / "nm-stub", tmp_path / "lto-nm-stub"
    nm.write_text(NM)
    lto_nm.write_text("#!/bin/sh\necho '00000000 T LightLock_Lock'\n")
    nm.chmod(0o755)
    lto_nm.chmod(0o755)
    bad = fk.check_allowed_defs(fl, objs, str(nm), {"other"}, str(lto_nm))
    assert bad == ["other.o: a project object outside the frozen list defines LightLock_Lock, which an allow line trusts"]
    bad = fk.check_allowed_defs(fl, objs, str(nm), {"other"}, str(nm))
    assert len(bad) == 1 and "cannot be checked" in bad[0]


# AU3FIT: the sources built with small.h's flags. Not here on purpose: every frozen file, and the paths where time counts
# (the stream encoder, the network loop, the session and frame code).
SMALL = {
    *("cmd_title cia cmd_link page cmd_fs fsseq journal ini lists policy autostart b32 rngfb cmd_sys numtext".split()),
    *("mcp_am mcp_page mcp_main mcp_work mcp_mem mcp_boot".split()),
    *("cmd cmd_app netctl touchnav cmd_shot mcp_app mcp_plat".split()),
}


def test_small_h_is_the_first_include_of_exactly_the_listed_sources():
    found = set()
    for path in sorted((REPO / "rosalina-mcp" / "src").rglob("*.[ch]")):
        includes = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("#include")]
        if '#include "small.h"' in includes:
            assert includes[0] == '#include "small.h"', f"{path.name}: small.h must come before every other include"
            found.add(path.stem)
    assert found == SMALL


def test_m8_the_allow_lines_enter_the_key(tmp_path):
    rm = make_tree(tmp_path)
    fl = fk.parse_list((rm / "frozen.list").read_text())
    a = fk.allow_part(fl)
    fl.allow.append("memmove")
    assert fk.allow_part(fl) != a
    fl.allow.reverse()
    assert fk.allow_part(fl) == fk.allow_part(fl) and b"memmove" in fk.allow_part(fl)
    first = key(rm)
    (rm / "frozen.list").write_text((rm / "frozen.list").read_text() + "allow extra_name\n")
    assert key(rm).components["allow"] != first.components["allow"] and key(rm).key != first.key


def test_c2_the_real_list_does_not_allow_the_trial_functions_by_name():
    fl = fk.parse_list((REPO / "rosalina-mcp/frozen.list").read_text())
    assert not any(a.startswith("TrialFs") for a in fl.allow)  # AU3's frozen file defines them


# the real tree
def test_the_real_tree_passes_with_no_waiver():
    rm = REPO / "rosalina-mcp"
    fl = fk.parse_list((rm / "frozen.list").read_text())
    waived = fk.check_all(fl, rm / "src", rm, include_dirs=[rm / "src" / "core", rm / "src" / "glue"])
    assert waived == []  # AU3a: the start gate moved into bootgate.c, so both old waivers are gone


def test_the_real_p1_still_has_the_makefile_shape_the_plan_assumes():
    p1 = (REPO / "rosalina-mcp/patches/P1-makefile-mcp-sources.patch").read_text()
    for needle in ("$(MCP_DEFINES)", "COLD_OBJS", "-flto"):
        assert needle in p1
    assert {"autostart.c", "cmd_title.c", "page.c"} <= fk.cold_objs(p1)


# AU3b2 (G33, G35 support): the guard lines that run before the trial check, and the cold list
def _hook_test_lines(src, name):
    """The first `if (` line of each branch of the function `name`: (auto-update branch, other branch)."""
    body = src[src.index(f"void {name}(void)"):]
    body = body[:body.index("\n}\n")]
    lines = body.splitlines()
    i = lines.index("#ifdef MCP_AUTO_UPDATE") if "#ifdef MCP_AUTO_UPDATE" in lines else None
    assert i is not None, f"{name} has no guard under the switch"
    ifs = [ln for ln in lines[i:] if ln.lstrip().startswith("if (")]
    return ifs[0], ifs[1]


@pytest.mark.parametrize("name", ["Mcp_OnSleepQuery", "Mcp_OnSleepDenied", "Mcp_OnWake"])
def test_g33_the_sleep_hooks_test_the_check_done_word_first(name):
    src = (REPO / "rosalina-mcp/src/glue/mcp_main.c").read_text()
    with_switch, without = _hook_test_lines(src, name)
    assert "g_mcp_check_done" in with_switch
    assert "g_mcp_check_done" not in without  # off is off: today's test, word for word


def test_g33_pre_term_looks_at_check_done_before_it_disarms_and_waits_before_the_joins():
    src = (REPO / "rosalina-mcp/src/glue/mcp_preterm.inc").read_text()
    body = src[src.index("void Mcp_OnPreTerm(void)"):]
    assert body.index("g_mcp_check_done") < body.index("McpArm_DisarmAll")
    assert body.index("g_mcp_stop") < body.index("McpArm_DisarmAll")
    auto = body[body.index("McpArm_DisarmAll"):body.index("#else")]
    order = [auto.index(x) for x in ("__atomic_store_n(&g_mcp_stop", "McpNet_Wake()", "gap_wait(McpSwap_WaitOut())", "McpNet_Join", "McpStream_Join")]
    assert order == sorted(order)  # disarm, stop, wake, both file waits, then the joins (review m1)


def test_f1_no_frozen_object_is_in_the_cold_list_of_the_real_p1():
    p1 = (REPO / "rosalina-mcp/patches/P1-makefile-mcp-sources.patch").read_text()
    assert not {"trial.c", "sha256.c", "bootgate.c", "mcp_trial.c", "mcp_early.c"} & fk.cold_objs(p1)


# AU3b2, review m3 and item 4: the stop word is only stored sequentially consistent; no main-thread hook calls a trial function
def test_m3_no_plain_store_to_the_stop_word_in_the_auto_branch():
    src = (REPO / "rosalina-mcp/src/glue/mcp_preterm.inc").read_text()
    auto = src[src.index("void Mcp_OnPreTerm(void)"):]
    auto = auto[:auto.index("#else")]
    assert "g_stop = 1u" not in auto and "g_mcp_stop = 1u" not in auto
    assert auto.count("__atomic_store_n(&g_mcp_stop, 1u, __ATOMIC_SEQ_CST)") == 2


@pytest.mark.parametrize("name", ["mcp_main.c", "mcp_preterm.inc", "mcp_page.c", "mcp_arm.c"])
def test_no_hook_that_runs_on_a_main_thread_calls_a_trial_function(name):
    import re
    src = (REPO / "rosalina-mcp/src/glue" / name).read_text()
    src = re.sub(r"/\*.*?\*/|//[^\n]*", "", src, flags=re.S)
    assert not re.search(r"\b(?:trial_[a-z_]+|TrialFs_[A-Za-z]+|McpTrial_[A-Za-z]+)\s*\(", src)


# MODULE-NEXT C3 (T5): the hooks of the dark screens. The patch is frozen-key material, the bodies are empty.
def _added_and_context(patch, path):
    """The patched side (context and added lines, stripped of the marker) of the file `path` in a unified diff."""
    part = patch[patch.index(f"+++ b/{path}"):]
    part = part.split("diff --git ")[0]
    return "\n".join(ln[1:] for ln in part.splitlines()[1:] if ln.startswith((" ", "+")))


def test_t5_the_hooks_stand_first_and_last_in_menu_enter_and_in_the_three_notifications():
    import re
    rm = REPO / "rosalina-mcp"
    assert "P16-lights-hooks.patch" in (rm / "patches/series").read_text().split()
    patch = (rm / "patches/P16-lights-hooks.patch").read_text()
    menu = _added_and_context(patch, "sysmodules/rosalina/source/menu.c")
    body = menu[menu.index("void menuEnter(void)\n{"):]
    lines = [ln.split("//")[0].strip() for ln in body[:body.index("\n}\n")].splitlines()[2:]]
    lines = [ln for ln in lines if ln]
    assert lines[0] == "McpLights_MenuFirst();" and lines[-1] == "McpLights_MenuLast();"
    assert lines[-2] == "Draw_Unlock();"  # so the release is after svcKernelSetState, which stands inside the lock
    main = _added_and_context(patch, "sysmodules/rosalina/source/main.c")
    opened = r"handleShellOpened\(\);\n\s*McpLights_ShellOpen\(\);[^\n]*\n\s*menuShouldExit = false;\n\s*\} else \{\n\s*// Shell closed"
    assert re.search(opened, main)  # the lid-open branch (0x213), not the closed one
    assert sorted(re.findall(r"\{ (0x[0-9A-F]+),\s+McpLights_Button\s+\}", main)) == ["0x202", "0x204"]
    added = [ln for ln in patch.splitlines() if ln.startswith("+") and "McpLights_" in ln and not ln.startswith("+void ")]
    assert len(added) == 5  # menuEnter twice, lid open once, two table rows: no sixth place


def test_t5_the_hook_bodies_are_empty():
    import re
    src = (REPO / "rosalina-mcp/src/glue/mcp_lights.c").read_text()
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", src, flags=re.S)
    bodies = re.findall(r"^void (McpLights_\w+)\([^)]*\)\n\{(.*?)^\}", code, flags=re.M | re.S)
    assert [name for name, _ in bodies] == ["McpLights_MenuFirst", "McpLights_MenuLast", "McpLights_Button", "McpLights_ShellOpen"]
    assert all(body.strip() in ("", "(void)notificationId;") for _, body in bodies), bodies
