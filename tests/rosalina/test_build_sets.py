"""SZ-1: the set table in build.sh. Every run is `sh build.sh ...` in a scratch tree; no toolchain is needed."""

import re
import subprocess
from pathlib import Path

import pytest

from tests.rosalina.test_build_number import env, make_tree, sh  # noqa: F401  (env is a fixture)

RM = Path(__file__).resolve().parents[2] / "rosalina-mcp"


def table_value(name: str) -> str:
    """The quoted value of a `NAME="..."` line of the table in build.sh."""
    match = re.search(rf'^{name}="([^"]*)"', (RM / "build.sh").read_text(encoding="utf-8"), re.M)
    assert match, name
    return match.group(1)


def test_sets_step_lists_the_default_sets_and_the_old_set(env, tmp_path):
    done = sh(env, make_tree(tmp_path / "t"), "sets")
    assert done.returncode == 0 and done.stdout.split() == ["h1c", "h1b", "full", "old"]


def test_old_set_is_the_release_plus_the_old_switch_and_never_a_release_member(env, tmp_path):
    """MULTI-CONSOLE 5.1 items 2 and 3, through `build.sh lib` (functions only, nothing runs)."""
    tree = make_tree(tmp_path / "t")
    script = (
        'set -eu; set -- lib; . "$0"; '
        'printf "MEMBERS=%s\n" "$(set_members old)"; printf "RELEASE=%s\n" "$SET_release"; '
        'printf "TAGGED=%s\n" "$TAGGED"; printf "RELEASE_OK=%s\n" "$RELEASE_OK"; check_set old; echo CHECK_OK'
    )
    done = subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "CHECK_OK" in done.stdout, done.stderr
    got = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    assert got["MEMBERS"].split() == got["RELEASE"].split() + ["MCP_OLD3DS_OK"]
    assert "MCP_OLD3DS_OK" in got["TAGGED"].split()
    assert "MCP_OLD3DS_OK" not in got["RELEASE_OK"].split()


def test_unknown_set_and_release_as_a_debug_set_are_refused(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    for bad in ("nope", "release", "H1C"):
        done = sh(env, tree, "build", f"--debug={bad}")
        assert done.returncode != 0 and "known: h1c h1b" in done.stderr, (bad, done.stderr)


def test_a_debug_build_needs_a_stamp_with_its_set(env, tmp_path):
    from tests.rosalina.test_build_number import stamp

    tree = make_tree(tmp_path / "t")
    stamp(tree, "STAMP_COMMIT=abc\nSTAMP_MODE=patched\nSTAMP_DEBUG=1\nSTAMP_BUILD=1\n")
    done = sh(env, tree, "build", "--debug=h1c")
    assert done.returncode != 0 and "STAMP_SET" in done.stderr
    stamp(tree, "STAMP_COMMIT=abc\nSTAMP_MODE=patched\nSTAMP_DEBUG=1\nSTAMP_BUILD=1\nSTAMP_SET=h1b\n")
    done = sh(env, tree, "build", "--debug=h1c")
    assert done.returncode != 0 and "h1b" in done.stderr and "h1c" in done.stderr


@pytest.mark.parametrize("name", ["h1c", "h1b", "h1b_sense", "h1c_nonet", "h1c_net", "full"])
def test_every_set_member_is_known_and_its_needs_hold(name):
    members = table_value(f"SET_{name}").split()
    needs = dict(pair.split(":") for pair in table_value("NEEDS").split())
    assert members and len(set(members)) == len(members)
    for member in members:
        assert re.fullmatch(r"MCP_[A-Z0-9_]+", member)
        assert member not in needs or needs[member] in members, (name, member)


def test_release_holds_only_the_allowed_switches():
    allowed = set(table_value("RELEASE_OK").split())
    assert set(table_value("SET_release").split()) <= allowed


def test_no_set_defines_a_switch_with_a_value():
    text = (RM / "build.sh").read_text(encoding="utf-8")
    assert not re.search(r"-D\$?\{?[A-Za-z_]*\}?=1", text)
    assert subprocess.run(["grep", "-q", "MCP_DEBUG", str(RM / "build.sh")]).returncode == 0


# CHEAT-OUT C1-C4: a release holds MCP_NO_CHEATS exactly when it holds MCP_AUTO_UPDATE (one rule, four outcomes).
def tree_with_release(tmp_path, extra: str):
    """A scratch build.sh whose SET_release and RELEASE_OK also hold `extra` (RELEASE_OK must not be what refuses it)."""
    from tests.rosalina.test_build_number import make_tree

    tree = make_tree(tmp_path / "t")
    path = tree / "rosalina-mcp" / "build.sh"
    text = path.read_text(encoding="utf-8")
    for name in ("SET_release", "RELEASE_OK"):
        text, count = re.subn(rf'^({name}=")([^"]*)"', rf'\g<1>\g<2> {extra}"', text, count=1, flags=re.M)
        assert count == 1, name
    path.write_text(text, encoding="utf-8")
    return tree


def check_members(env, tree):
    script = 'set -eu; set -- lib; . "$0"; check_release_members; echo MEMBERS_OK'
    return subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)


def test_c1_a_release_with_auto_update_but_the_cheat_menu_in_is_refused(env, tmp_path):
    tree = tree_with_release(tmp_path, "MCP_AUTO_UPDATE")
    done = sh(env, tree, "build")
    assert done.returncode != 0 and "MCP_AUTO_UPDATE" in done.stderr and "MCP_NO_CHEATS" in done.stderr, done.stderr
    assert check_members(env, tree).returncode != 0


def test_c2_a_release_cannot_lose_the_cheat_menu_without_auto_update(env, tmp_path):
    tree = tree_with_release(tmp_path, "MCP_NO_CHEATS")
    done = sh(env, tree, "build")
    assert done.returncode != 0 and "MCP_AUTO_UPDATE" in done.stderr and "MCP_NO_CHEATS" in done.stderr, done.stderr
    assert check_members(env, tree).returncode != 0


def test_c3_both_switches_together_pass_the_release_rule(env, tmp_path):
    tree = tree_with_release(tmp_path, "MCP_AUTO_UPDATE MCP_NO_CHEATS")
    done = check_members(env, tree)
    assert done.returncode == 0 and "MEMBERS_OK" in done.stdout, done.stderr


def test_c4_todays_release_holds_neither_switch():
    release = table_value("SET_release").split()
    assert "MCP_AUTO_UPDATE" not in release and "MCP_NO_CHEATS" not in release
    assert set(release) <= set(table_value("RELEASE_OK").split())
    assert not {"MCP_AUTO_UPDATE", "MCP_NO_CHEATS"} & set(table_value("RELEASE_OK").split())


def test_launch_close_is_the_launch_set_plus_the_close_switch_and_never_a_release_member(env, tmp_path):
    """CLOSE-SWITCH: `launch-close` = `launch` + MCP_APP_CLOSE; the switch needs MCP_LAUNCH; a release that holds it is refused."""
    tree = make_tree(tmp_path / "t")
    script = (
        'set -eu; set -- lib; . "$0"; '
        'printf "LAUNCH=%s\n" "$(set_members launch)"; printf "CLOSE=%s\n" "$(set_members launch-close)"; '
        'printf "RELEASE_OK=%s\n" "$RELEASE_OK"; check_set launch-close; echo CHECK_OK; '
        'for s in $KNOWN_SETS; do printf "SET %s=%s\n" "$s" "$(set_members "$s")"; done; printf "SETS=%s\n" "$SETS"; '
        'SET_release="$SET_release MCP_APP_CLOSE"; check_release_members; echo RELEASE_ACCEPTED'
    )
    done = subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)
    got = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    assert "CHECK_OK" in done.stdout, done.stderr
    assert got["CLOSE"].split() == got["LAUNCH"].split() + ["MCP_APP_CLOSE"]
    assert "MCP_APP_CLOSE" not in got["RELEASE_OK"].split()
    members_of = {key[4:]: value.split() for key, value in got.items() if key.startswith("SET ")}
    assert "launch-close" in members_of and len(members_of) >= 8, members_of.keys()  # the loop printed every known set
    holders = [name for name, members in members_of.items() if "MCP_APP_CLOSE" in members]
    assert holders == ["launch-close"], holders  # no other set can hold the switch (CLOSE-SWITCH-REVIEW 4a)
    assert "launch-close" not in got["SETS"].split()  # the merged gate's build list does not name it
    assert done.returncode != 0 and "RELEASE_ACCEPTED" not in done.stdout and "MCP_APP_CLOSE" in done.stderr  # the release check died


def test_the_close_switch_without_the_launch_switch_is_refused(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    script = (
        'set -eu; set -- lib; . "$0"; '
        'SET_launch_close="MCP_LOSSLESS MCP_TITLES MCP_ARM MCP_APP_CLOSE"; check_set launch-close; echo CHECK_ACCEPTED'
    )
    done = subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "CHECK_ACCEPTED" not in done.stdout and "MCP_LAUNCH" in done.stderr


# AU3a G1: the debug set "auto" is the release plus both switches; it is a debug set only (never a release member)
def test_g1_the_auto_set_holds_the_release_and_both_switches_and_is_no_release_member():
    release = table_value("SET_release").split()
    members = [m for tok in table_value("SET_auto").split() for m in (release if tok == "$SET_release" else [tok])]
    needs = dict(pair.split(":") for pair in table_value("NEEDS").split())
    assert all(re.fullmatch(r"MCP_[A-Z0-9_]+", m) for m in members) and len(set(members)) == len(members)
    assert all(m not in needs or needs[m] in members for m in members)
    assert set(release) <= set(members) and {"MCP_AUTO_UPDATE", "MCP_NO_CHEATS"} <= set(members)
    assert "MCP_AUTO_UPDATE" not in table_value("SET_release").split()
    assert "auto" in table_value("KNOWN_SETS").split() and "auto" not in table_value("SETS").split()


def test_g1_an_auto_set_without_the_cheat_cut_is_refused_naming_both_switches(env, tmp_path):
    from tests.rosalina.test_build_number import make_tree

    tree = make_tree(tmp_path / "t")
    path = tree / "rosalina-mcp" / "build.sh"
    text = path.read_text(encoding="utf-8")
    text, count = re.subn(r'^(SET_auto="[^"]*?) MCP_NO_CHEATS"', r'\g<1>"', text, count=1, flags=re.M)
    assert count == 1
    path.write_text(text, encoding="utf-8")
    script = 'set -eu; set -- lib; . "$0"; check_set auto; echo NEEDS_OK'
    done = subprocess.run(["sh", "-c", script, str(path)], cwd=env["work"], env=env["env"], capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "MCP_AUTO_UPDATE" in done.stderr and "MCP_NO_CHEATS" in done.stderr, done.stderr


# MODULE-NEXT C1 (T6): the set the New consoles get
def test_t6_launch_auto_holds_its_six_switches_and_is_no_release_member(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    script = 'set -eu; set -- lib; . "$0"; check_set launch-auto; printf "%s" "$(set_members launch-auto)"'
    done = subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["MCP_LOSSLESS", "MCP_TITLES", "MCP_ARM", "MCP_LAUNCH", "MCP_AUTO_UPDATE", "MCP_NO_CHEATS"]
    assert "launch-auto" in table_value("KNOWN_SETS").split() and "launch-auto" not in table_value("SETS").split()
    assert not {"MCP_LAUNCH", "MCP_AUTO_UPDATE", "MCP_NO_CHEATS"} & set(table_value("RELEASE_OK").split())


# AU3b G32: an auto set refuses to build while the early file stands and its frozen.list line says pending (half built, AU3b2 opens it)
def early_lock(env, tmp_path, *, file_there: bool, pending: bool, members: str = "MCP_AUTO_UPDATE MCP_NO_CHEATS"):
    from tests.rosalina.test_build_number import make_tree

    tree = make_tree(tmp_path / "t")
    rm = tree / "rosalina-mcp"
    (rm / "src" / "glue").mkdir(parents=True)
    if file_there:
        (rm / "src" / "glue" / "mcp_early.c").write_text("/* x */\n", encoding="utf-8")
    (rm / "frozen.list").write_text("early  glue/mcp_early.c" + ("   pending" if pending else "") + "\nsource core/trial.c\n", encoding="utf-8")
    script = f'set -eu; set -- lib; . "$0"; MEMBERS="{members}"; check_early_lock; echo LOCK_PASSED'
    return subprocess.run(["sh", "-c", script, str(rm / "build.sh")], cwd=env["work"], env=env["env"], capture_output=True, text=True, timeout=60)


def test_g32_a_half_built_early_file_stops_an_auto_set_with_its_message(env, tmp_path):
    done = early_lock(env, tmp_path, file_there=True, pending=True)
    assert done.returncode != 0 and "the early file is half built; AU3b2 opens it" in done.stderr and "LOCK_PASSED" not in done.stdout, done.stderr


def test_g32_the_lock_passes_without_the_file_without_pending_and_for_a_set_without_the_switch(env, tmp_path):
    assert "LOCK_PASSED" in early_lock(env, tmp_path / "a", file_there=False, pending=True).stdout
    assert "LOCK_PASSED" in early_lock(env, tmp_path / "b", file_there=True, pending=False).stdout
    assert "LOCK_PASSED" in early_lock(env, tmp_path / "c", file_there=True, pending=True, members="MCP_DEBUG_X").stdout


def test_g32_the_lock_is_called_right_before_the_frozen_key_is_computed():
    lines = [ln.strip() for ln in (RM / "build.sh").read_text(encoding="utf-8").splitlines()]
    at = lines.index("compute_frozen_key")
    assert lines[at - 1] == "check_early_lock"
