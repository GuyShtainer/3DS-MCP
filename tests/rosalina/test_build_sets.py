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


def test_sets_step_lists_the_three_default_sets(env, tmp_path):
    done = sh(env, make_tree(tmp_path / "t"), "sets")
    assert done.returncode == 0 and done.stdout.split() == ["h1c", "h1b", "full"]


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
