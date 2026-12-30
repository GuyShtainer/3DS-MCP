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
    assert set(ok().widening) == set(WIDENING_FIELDS) - {"probe", "repo", "kind", "app_folder", "max_hold_ms", "net"}  # `probe` is in the snapshot only when the manifest has one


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


@pytest.mark.notes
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


def _make(build_id: str, *extra: str, root: Path | None = None, args: tuple[str, ...] = ("-n",)):
    """`make -n` on the test app (or on `root`, a copy of it). The cloud has no devkitARM, so DEVKITARM points at a
    temp dir holding an empty `3ds_rules`: the Makefile's own `$(error)` for an unset DEVKITARM then does not fire
    first, and the checks under test (BUILD_ID, MCPPROBE) run. Nothing is compiled: -n only prints."""
    import os
    import subprocess
    import tempfile

    root = root or Path(__file__).resolve().parents[1] / "testapp"
    with tempfile.TemporaryDirectory() as fake:
        Path(fake, "3ds_rules").write_text("")
        env = dict(os.environ, DEVKITARM=fake)
        return subprocess.run(
            ["make", *args, "-C", str(root), f"BUILD_ID={build_id}", *extra],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )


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


# ---- Phase 3 lane T: MCPPROBE=1 (debug probe build) and the release flags --------------------------------------------

_NEEDS_MAKE = pytest.mark.skipif(__import__("shutil").which("make") is None, reason="needs make")
_GOOD_ID = "0123456789ab"


def _tree(tmp_path: Path, *, debugprobe: bool = True, dup: bool = False) -> Path:
    """A copy of testapp/ with a fake sibling debugprobe/ (header + one file per source dir), so the MCPPROBE=1
    branch can be exercised without lane D's real library. Returns the testapp copy."""
    import shutil

    src = Path(__file__).resolve().parents[1] / "testapp"
    root = tmp_path / "testapp"
    shutil.copytree(src, root, ignore=shutil.ignore_patterns("build", "__pycache__"))
    if debugprobe:
        probe = tmp_path / "debugprobe"
        for d in ("include", "core", "ctr"):
            (probe / d).mkdir(parents=True)
        (probe / "include" / "mcpprobe.h").write_text("")
        (probe / "core" / "mcpprobe_core.c").write_text("")
        (probe / "ctr" / "mcpprobe_ctr.c").write_text("")
        if dup:
            (probe / "core" / "edges.c").write_text("")  # same basename as testapp/core/edges.c
    return root


def _vars(root: Path, *extra: str) -> dict[str, str]:
    """Make's variable database (make -pn): the last `NAME := value` / `NAME = value` line of each name."""
    import re

    out = _make(_GOOD_ID, *extra, root=root, args=("-pn",)).stdout
    found: dict[str, str] = {}
    for match in re.finditer(r"^([A-Z_]+) :?= (.*)$", out, re.MULTILINE):
        found[match.group(1)] = match.group(2)
    return found


@_NEEDS_MAKE
@pytest.mark.parametrize("bad", ["0", "2", "yes", "true", "1 1", "-1", "10", '"; echo PWNED; "', "1;id", "$$", "`id`"])
def test_mcpprobe_must_be_unset_or_exactly_one(bad: str) -> None:
    result = _make(_GOOD_ID, f"MCPPROBE={bad}")
    assert result.returncode != 0 and "MCPPROBE must be unset or exactly 1" in result.stderr
    assert "PWNED" not in result.stdout and "PWNED" not in result.stderr  # the value is never echoed or run


@_NEEDS_MAKE
def test_an_empty_mcpprobe_is_a_release_build() -> None:
    result = _make(_GOOD_ID, "MCPPROBE=")
    assert "MCPPROBE must be" not in result.stderr and 'id="0123456789ab"' in result.stdout


@_NEEDS_MAKE
@pytest.mark.parametrize("bad", ["abc", "0123456789AB", '"; echo PWNED; "', "$(id)12345678"])
def test_a_bad_build_id_is_still_refused_under_mcpprobe(tmp_path: Path, bad: str) -> None:
    result = _make(bad, "MCPPROBE=1", root=_tree(tmp_path))
    assert result.returncode != 0 and "BUILD_ID must be exactly 12 lower-case hex digits" in result.stderr
    assert "PWNED" not in result.stdout


@_NEEDS_MAKE
def test_the_probe_build_id_is_written_with_plus_probe_for_both_symbols(tmp_path: Path) -> None:
    probe = _make(_GOOD_ID, "MCPPROBE=1", root=_tree(tmp_path)).stdout
    assert 'id="$id+probe"' in probe
    assert "const char g_build_id[64]" in probe and "const char mcpprobe_build_id[]" in probe
    assert "echo \"probe\" > build/.mode" in probe
    release = _make(_GOOD_ID).stdout
    assert "+probe" not in release and "mcpprobe_build_id" not in release  # the release recipe is the base's
    assert 'printf \'const char g_build_id[64] = "%s";\\n\' "$id" > build/build_id.c.new' in release
    assert 'id="$id"; ' in release


@_NEEDS_MAKE
def test_the_suffix_is_applied_to_every_way_of_choosing_the_id(tmp_path: Path) -> None:
    # pinned (above), git-derived, dirty and nogit all go through the one `id="$id+probe"` line after the choice
    out = _make("", "MCPPROBE=1", root=_tree(tmp_path)).stdout  # BUILD_ID= empty: the git-derived branches print
    assert "nogit-" in out and "+dirty-" in out and out.index("nogit-") < out.index('id="$id+probe"')


@_NEEDS_MAKE
def test_the_release_branch_adds_only_the_two_defines(tmp_path: Path) -> None:
    root = _tree(tmp_path, debugprobe=False)  # a release build needs no debugprobe at all
    v = _vars(root)
    assert "-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='" in v["CFLAGS"]
    assert "-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='" in v["CXXFLAGS"]  # CXXFLAGS := $(CFLAGS) copies after the -D's
    for banned in ("debugprobe", "THREEDS_MCP_PROBE", "-include", "fsmatrix", "testapp_probe"):
        assert banned not in v["CFLAGS"] and banned not in v["INCLUDES"] and banned not in v["SOURCES"], banned
    assert v["SOURCES"] == "source core" and v["INCLUDES"] == "include core"
    assert v["CFILES"] == "cards.c main.c peerctr.c edges.c peer.c build_id.c"  # the base's object list (cards.c: S1-4; peerctr.c, peer.c: MC-4)


@_NEEDS_MAKE
def test_the_probe_branch_adds_the_probe_flags_and_sources(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    v = _vars(root, "MCPPROBE=1")
    assert "-D'MCPPROBE(" not in v["CFLAGS"]  # the two branches never both define MCPPROBE
    assert "-DTHREEDS_MCP_PROBE" in v["CFLAGS"]
    assert f"-include {root}/../debugprobe/include/mcpprobe.h" in v["CFLAGS"]  # absolute $(TOPDIR) path
    assert v["SOURCES"] == "source core fsmatrix/core fsmatrix/ctr fsmatrix/probe ../debugprobe/core ../debugprobe/ctr third_party/quirc"
    assert "../debugprobe/include" in v["INCLUDES"] and "fsmatrix/core" in v["INCLUDES"] and "fsmatrix/probe" in v["INCLUDES"]
    for name in ("fsmatrix_core.c", "fsmatrix_ctr.c", "testapp_probe.c", "mcpprobe_core.c", "mcpprobe_ctr.c"):
        assert name in v["CFILES"].split()
    assert "test_fsmatrix_core.c" not in v["CFILES"].split()  # host tests are filtered like test_edges.c


@_NEEDS_MAKE
def test_mcpprobe_needs_the_debugprobe_next_to_the_app(tmp_path: Path) -> None:
    result = _make(_GOOD_ID, "MCPPROBE=1", root=_tree(tmp_path, debugprobe=False))
    assert result.returncode != 0 and "mcpprobe.h" in result.stderr


@_NEEDS_MAKE
def test_two_sources_with_one_basename_are_refused(tmp_path: Path) -> None:
    result = _make(_GOOD_ID, "MCPPROBE=1", root=_tree(tmp_path, dup=True))
    assert result.returncode != 0 and "duplicate C source basename" in result.stderr


@_NEEDS_MAKE
def test_the_real_debugprobe_builds_in_the_probe_branch_when_it_is_there() -> None:
    root = Path(__file__).resolve().parents[1] / "testapp"
    if not (root.parent / "debugprobe" / "include" / "mcpprobe.h").is_file():
        pytest.skip("lane D's debugprobe is not in this tree yet")
    result = _make(_GOOD_ID, "MCPPROBE=1", root=root)
    assert "MCPPROBE" not in result.stderr and 'id="$id+probe"' in result.stdout


@pytest.mark.skipif(
    __import__("shutil").which("make") is None or __import__("shutil").which("cc") is None, reason="needs make and cc"
)
def test_the_release_defines_survive_the_shell_and_the_compiler(tmp_path: Path) -> None:
    """The recipe runs `$(CC) ... $(CFLAGS) ...` under bash: the single quotes must vanish and `-DMCPPROBE(...)=` reach
    the compiler as one word. Hooks with commas and semicolons inside must expand to nothing."""
    import subprocess

    cflags = _vars(_tree(tmp_path, debugprobe=False))["CFLAGS"]
    defines = cflags[cflags.index("-D'MCPPROBE("):]
    words = subprocess.run(["bash", "-c", f"printf '%s\\n' {defines}"], capture_output=True, text=True, check=True)
    assert words.stdout.split("\n")[:2] == ["-DMCPPROBE(...)=", "-DMCPPROBE_DECL(...)="]
    source = (
        "int a;\nMCPPROBE_DECL(int b, c;)\n"
        "int main(void) { a = 1; MCPPROBE(a = f(1, 2); {a = 3;}) return a; }\n"
    )
    compiled = subprocess.run(
        ["bash", "-c", f"cc {defines} -std=c99 -Wall -Wextra -Werror -pedantic -fsyntax-only -x c -"],
        input=source,
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stderr


# ---- Phase 3 lane T fix round: FSMATRIX=1 (the matrix-only build, PM0 in the first Phase 0 sitting) -------------------


def _main_rule(root: Path, *extra: str) -> str:
    """The `main.o:` target-specific CFLAGS line from the inner make's database (needs a build/ dir for `-C build`)."""
    (root / "build").mkdir(exist_ok=True)
    out = _make(_GOOD_ID, *extra, root=root, args=("-pn",)).stdout
    lines = out.splitlines()
    found = next((ln for ln in lines if ln.startswith("main.o: CFLAGS +=")), "")
    if found:
        return found
    # GNU Make 3.81 (macOS /usr/bin/make) prints the target's variables as "# CFLAGS += ..." under its "main.o:" entry.
    in_main = False
    for ln in lines:
        if ln == "main.o:":
            in_main = True
        elif in_main and not ln:
            in_main = False
        elif in_main and ln.startswith("# CFLAGS +="):
            return "main.o: CFLAGS +=" + ln[len("# CFLAGS +="):]
    return ""


@_NEEDS_MAKE
@pytest.mark.parametrize("bad", ["0", "2", "yes", "true", "1 1", "-1", "10", '"; echo PWNED; "', "1;id", "$$", "`id`"])
def test_fsmatrix_must_be_unset_or_exactly_one(bad: str) -> None:
    result = _make(_GOOD_ID, f"FSMATRIX={bad}")
    assert result.returncode != 0 and "FSMATRIX must be unset or exactly 1" in result.stderr
    assert "PWNED" not in result.stdout and "PWNED" not in result.stderr  # the value is never echoed or run


@_NEEDS_MAKE
def test_fsmatrix_and_mcpprobe_exclude_each_other(tmp_path: Path) -> None:
    result = _make(_GOOD_ID, "FSMATRIX=1", "MCPPROBE=1", root=_tree(tmp_path))
    assert result.returncode != 0 and "exclude each other" in result.stderr


@_NEEDS_MAKE
def test_an_empty_fsmatrix_is_a_release_build_byte_for_byte() -> None:
    """The control for 'release stays identical': an unset switch, an empty one and both empty print the same commands."""
    plain = _make(_GOOD_ID)
    assert "FSMATRIX" not in plain.stderr
    for extra in (("FSMATRIX=",), ("MCPPROBE=", "FSMATRIX=")):
        other = _make(_GOOD_ID, *extra)
        assert other.stdout == plain.stdout and other.stderr == plain.stderr, extra
    assert 'echo "release" > build/.mode' in plain.stdout and "+fsmatrix" not in plain.stdout


@_NEEDS_MAKE
@pytest.mark.parametrize("bad", ["abc", "0123456789AB", '"; echo PWNED; "', "$(id)12345678"])
def test_a_bad_build_id_is_still_refused_under_fsmatrix(bad: str) -> None:
    result = _make(bad, "FSMATRIX=1")
    assert result.returncode != 0 and "BUILD_ID must be exactly 12 lower-case hex digits" in result.stderr
    assert "PWNED" not in result.stdout


@_NEEDS_MAKE
def test_the_fsmatrix_id_is_written_with_plus_fsmatrix_like_plus_probe() -> None:
    out = _make(_GOOD_ID, "FSMATRIX=1").stdout
    assert 'id="$id+fsmatrix"' in out and "+probe" not in out
    assert "const char g_build_id[64]" in out and "mcpprobe_build_id" not in out  # one symbol: no probe in this build
    assert 'echo "fsmatrix" > build/.mode' in out
    git = _make("", "FSMATRIX=1").stdout  # BUILD_ID empty: the git-derived branches print; the suffix follows all of them
    assert "nogit-" in git and "+dirty-" in git and git.index("nogit-") < git.index('id="$id+fsmatrix"')


@_NEEDS_MAKE
def test_the_fsmatrix_branch_is_the_release_flags_plus_the_matrix_and_no_probe(tmp_path: Path) -> None:
    root = _tree(tmp_path, debugprobe=False)  # no debugprobe next to the app: this build must not need one
    v = _vars(root, "FSMATRIX=1")
    assert "-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='" in v["CFLAGS"]  # the release -D's, unchanged
    assert "-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='" in v["CXXFLAGS"]
    for banned in ("debugprobe", "THREEDS_MCP_PROBE", "-include", "mcpprobe"):
        assert banned not in v["CFLAGS"] and banned not in v["INCLUDES"] and banned not in v["SOURCES"], banned
    assert v["SOURCES"] == "source core fsmatrix/core fsmatrix/ctr" and v["INCLUDES"] == "include core fsmatrix/core fsmatrix/ctr"
    files = v["CFILES"].split()
    assert files == ["cards.c", "main.c", "peerctr.c", "edges.c", "peer.c", "fsmatrix_core.c", "fsmatrix_ctr.c", "build_id.c"]
    assert not any(f.startswith("mcpprobe") or f == "testapp_probe.c" or f.startswith("test_") for f in files)
    rule = _main_rule(root, "FSMATRIX=1")
    assert rule.endswith("-include $(TOPDIR)/fsmatrix/ctr/testapp_fsmatrix.h") and "testapp_probe" not in rule


@_NEEDS_MAKE
def test_only_the_probe_build_force_includes_the_probe_glue_and_release_includes_nothing(tmp_path: Path) -> None:
    probe_rule = _main_rule(_tree(tmp_path / "p"), "MCPPROBE=1")
    assert probe_rule.endswith("-include $(TOPDIR)/fsmatrix/probe/testapp_probe.h") and "testapp_fsmatrix" not in probe_rule
    release_rule = _main_rule(_tree(tmp_path / "r", debugprobe=False))
    assert release_rule == "main.o: CFLAGS += -fno-toplevel-reorder"  # exactly the base's rule


# ---- KIT-PLAN section 2.0 (lane kit-s0, review B1): KITCMDS=1, the kit's test commands -------------------------------


@_NEEDS_MAKE
@pytest.mark.parametrize("bad", ["0", "2", "yes", "true", "1 1", "-1", "10", '"; echo PWNED; "', "1;id", "$$", "`id`"])
def test_kitcmds_must_be_unset_or_exactly_one(bad: str) -> None:
    result = _make(_GOOD_ID, f"KITCMDS={bad}")
    assert result.returncode != 0 and "KITCMDS must be unset or exactly 1" in result.stderr
    assert "PWNED" not in result.stdout and "PWNED" not in result.stderr  # the value is never echoed or run


@_NEEDS_MAKE
def test_kitcmds_and_fsmatrix_exclude_each_other() -> None:
    result = _make(_GOOD_ID, "KITCMDS=1", "FSMATRIX=1")
    assert result.returncode != 0 and "exclude each other" in result.stderr


@_NEEDS_MAKE
def test_mcpprobe_implies_kitcmds(tmp_path: Path) -> None:
    v = _vars(_tree(tmp_path), "MCPPROBE=1")
    assert "-DTHREEDS_KITCMDS" in v["CFLAGS"] and "source/kitrun.h" in v["CFLAGS"]
    assert "kitrun.c" in v["CFILES"].split() and "kitcmd.c" in v["CFILES"].split()
    assert "-DTHREEDS_MCP_PROBE" in v["CFLAGS"]  # the probe flags stay


@_NEEDS_MAKE
def test_kitcmds_alone_is_the_kit_build_with_its_own_id_and_mode_stamp() -> None:
    out = _make(_GOOD_ID, "KITCMDS=1").stdout
    assert 'id="$id+kit"' in out and "+probe" not in out and "+fsmatrix" not in out
    assert 'echo "kit" > build/.mode' in out
    v = _vars(Path(__file__).resolve().parents[1] / "testapp", "KITCMDS=1")
    assert "-DTHREEDS_KITCMDS" in v["CFLAGS"] and "THREEDS_MCP_PROBE" not in v["CFLAGS"]
    assert "kitrun.c" in v["CFILES"].split() and "kitcmd.c" in v["CFILES"].split()


@_NEEDS_MAKE
def test_the_release_build_names_no_kit_file_and_no_kit_flag() -> None:
    assert 'echo "release" > build/.mode' in _make(_GOOD_ID).stdout
    v = _vars(Path(__file__).resolve().parents[1] / "testapp")
    assert "KITCMDS" not in v["CFLAGS"] and "kitrun" not in v["CFLAGS"]
    assert v["CFILES"] == "cards.c main.c peerctr.c edges.c peer.c build_id.c"  # the kit files stay out of the release build (peerctr.c, peer.c: MC-4)


@_NEEDS_MAKE
@pytest.mark.parametrize(
    "bad", ["a b", "a;b", 'a"b', "a'b", "a`id`b", "$(id)", "a$b", "a&b", "a|b", "a\\b", "../debug probe", "$(shell echo PWNED)"]
)
def test_debugprobe_is_checked_before_it_reaches_a_flag(tmp_path: Path, bad: str) -> None:  # review m13
    result = _make(_GOOD_ID, "MCPPROBE=1", f"DEBUGPROBE={bad}", root=_tree(tmp_path))
    assert result.returncode != 0 and "DEBUGPROBE must use only the characters" in result.stderr
    assert "PWNED" not in result.stdout.replace("echo PWNED", "") and "PWNED" not in result.stderr.replace("echo PWNED", "")


@_NEEDS_MAKE
@pytest.mark.parametrize("good", ["../debugprobe", "./../debugprobe", "../a-b_c.d/probe"])
def test_a_plain_debugprobe_path_passes_the_character_check(tmp_path: Path, good: str) -> None:
    result = _make(_GOOD_ID, "MCPPROBE=1", f"DEBUGPROBE={good}", root=_tree(tmp_path))
    assert "DEBUGPROBE must use only" not in result.stderr
    if good == "../a-b_c.d/probe":
        assert "mcpprobe.h" in result.stderr  # a path that does not exist is the next, separate error


# ---- Phase 3 lane T: recipes/testapp/app.toml (plan 9; review M7) -----------------------------------------------------


def _testapp_toml() -> str:
    return (RECIPES / "testapp" / "app.toml").read_text()


def test_the_testapp_recipe_lists_the_fsmatrix_csv_and_the_mailbox_and_no_transient() -> None:
    m = parse_manifest("testapp", _testapp_toml(), may_claim_test_app=True)
    assert "sdmc:/3ds-mcp/testapp/fsmatrix.csv" in m.logs  # the path testapp/fsmatrix/CSV.md freezes
    assert all(not p.endswith(".prev") for p in m.logs)
    assert m.transient == ()  # review 2 M4: nothing the server expects gone, nothing under the probe or fsmatrix folders
    assert not any("/probe/" in p or "/fsmatrix/" in p for p in (*m.logs, *m.writable, *m.saves, *m.transient))
    names = [s.name for s in m.symbols]
    assert "mcpprobe_mailbox" in names and names[:5] == ["g_frame", "g_ms", "g_shot", "g_loss", "g_build_id"]
    mailbox = m.symbol("mcpprobe_mailbox")
    assert mailbox is not None and mailbox.size == 309072 and mailbox.size % 8 == 0  # 0x1220 + 16 + 16384 + 32 + 288000


def test_the_testapp_recipe_csv_path_is_the_one_the_firmware_side_and_the_spec_use() -> None:
    spec = (Path(__file__).resolve().parents[1] / "testapp" / "fsmatrix" / "CSV.md").read_text()
    source = (Path(__file__).resolve().parents[1] / "testapp" / "fsmatrix" / "ctr" / "fsmatrix_ctr.c").read_text()
    path = "sdmc:/3ds-mcp/testapp/fsmatrix.csv"
    assert path in _testapp_toml() and path in spec and f'#define FSM_CSV_STD FSM_TESTAPP_STD "/fsmatrix.csv"' in source


def test_the_probe_lines_of_the_testapp_recipe_parse() -> None:
    """`probe = {}` and the five symbol `type`s are plain lines of the recipe (lane H2's schema is in the tree)."""
    text = _testapp_toml()
    assert not any(ln.startswith("# H2:") for ln in text.splitlines())
    assert "\nprobe = {}\n" in text and sum(ln.startswith("type = ") for ln in text.splitlines()) == 6
    m = parse_manifest("testapp", text, may_claim_test_app=True)
    assert m.probe is True and m.probe_boot == ""  # the boot file is the logs entry ending in /boot.txt
    kinds = {s.name: s.type for s in m.symbols}
    assert kinds["g_frame"] == "u32" and kinds["g_ms"] == "u32" and kinds["mcpprobe_mailbox"] == "bytes"
    assert kinds["g_shot"] == "bytes" and kinds["g_loss"] == "bytes" and kinds["g_build_id"] == "char[64]"


def test_the_testapp_recipe_carries_the_hold_key() -> None:
    """AT1a: n3ds_hold needs ``max_hold_ms`` in the manifest, accepted once in the guard window."""
    assert parse_manifest("testapp", _testapp_toml(), may_claim_test_app=True).max_hold_ms == 9800
