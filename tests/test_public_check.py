"""tools/public_check.sh: the per-blob content excuse (R-S1, R-S2), in --staged, --tree and --history.

Each test builds a throwaway git repo in tmp_path and runs the script with bash. The denylist is a file the
test writes (THREEDS_MCP_DENYLIST), never the real one.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "public_check.sh"
GOOD = "Guy Shtainer"
GOOD_MAIL = "293649481+GuyShtainer@users.noreply.github.com"
# Built at run time so this file holds no home-folder path itself (the history scan reads it).
FLAGGED = ("// see /" + "Users/someone/project for the original\n").encode()
MODES = ("--staged", "--tree", "--history")


def git(repo, *args):
    env = {"GIT_AUTHOR_NAME": GOOD, "GIT_AUTHOR_EMAIL": GOOD_MAIL,
           "GIT_COMMITTER_NAME": GOOD, "GIT_COMMITTER_EMAIL": GOOD_MAIL,
           "HOME": str(repo), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


def blob(repo, rel):
    return git(repo, "hash-object", rel).strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.name", GOOD)
    git(r, "config", "user.email", GOOD_MAIL)
    for f in ("README.md", "STATUS.md", "LICENSE"):
        (r / f).write_text("ok\n")
    (r / "tools").mkdir()
    (r / "deny.txt").write_text("literal:zz-no-such-private-value-zz\n")
    (r / ".git" / "info" / "exclude").write_text("deny.txt\n")
    return r


def run(repo, mode):
    import os
    env = {"PATH": os.environ["PATH"], "THREEDS_MCP_DENYLIST": str(repo / "deny.txt"), "HOME": str(repo)}
    p = subprocess.run(["bash", str(SCRIPT), mode], cwd=repo, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def commit(repo, msg):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def setup(repo, allow_suffix):
    (repo / "vendor").mkdir()
    (repo / "vendor" / "f.inl").write_bytes(FLAGGED)
    (repo / "tools" / "public_allow.txt").write_text(f"vendor/f.inl {blob(repo, 'vendor/f.inl')}{allow_suffix}\n")
    commit(repo, "vendor")


def test_script_exists():
    assert SCRIPT.is_file() and shutil.which("bash")


@pytest.mark.parametrize("mode", MODES)
def test_content_allowed_blob_passes(repo, mode):
    setup(repo, " content")
    rc, out = run(repo, mode)
    assert rc == 0, out


@pytest.mark.parametrize("mode", MODES)
def test_plain_allow_line_still_scans_content(repo, mode):
    setup(repo, "")
    rc, out = run(repo, mode)
    assert rc == 1 and "local path" in out, out


@pytest.mark.parametrize("mode", MODES)
def test_one_byte_change_fails(repo, mode):
    setup(repo, " content")
    (repo / "vendor" / "f.inl").write_bytes(FLAGGED.replace(b"original", b"originaL"))
    if mode == "--history":
        commit(repo, "edit")
    elif mode == "--staged":
        git(repo, "add", "vendor/f.inl")
    rc, out = run(repo, mode)
    assert rc == 1 and "local path" in out, out


def test_history_excuses_every_commit_with_the_blob(repo):
    setup(repo, " content")
    (repo / "other.txt").write_text("x\n")
    commit(repo, "unrelated")
    (repo / "vendor" / "f.inl").unlink()
    commit(repo, "drop")
    (repo / "vendor" / "f.inl").write_bytes(FLAGGED)
    commit(repo, "restore")
    rc, out = run(repo, "--history")
    assert rc == 0, out


def test_header_line_format_error(repo):
    setup(repo, " contents")
    rc, out = run(repo, "--tree")
    assert rc == 1 and "public_allow.txt line 1" in out, out


def test_denylist_is_never_excused(repo):
    setup(repo, " content")
    (repo / "deny.txt").write_text("literal:someone\n")
    for mode in MODES:
        rc, out = run(repo, mode)
        assert rc == 1 and "private value" in out, (mode, out)


def test_the_local_path_patterns_do_not_match_this_files_own_text():
    """R2-B1 step 4: the checker's local-path regexes (read from the script) must not hit this fixture file's source,
    or the file would fail the gate it tests."""
    import re

    script = SCRIPT.read_text()
    patterns = re.findall(r"""check_pattern "local path" -E '([^']+)'""", script)
    assert len(patterns) >= 3, patterns
    text = Path(__file__).read_text()
    for pattern in patterns:
        assert not re.search(pattern, text), f"{pattern!r} matches tests/test_public_check.py"
