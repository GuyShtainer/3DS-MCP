"""tools/public_check.sh: odd file names and odd tree states (GATE-SPEED, item mcp-351).

The script reads every tracked file name through batch calls; a name with a space, a tab, a newline, a leading dash,
quotes, a backslash or non-ASCII letters must still get exactly the answer the one-process-per-file version gave.
Each test builds a throwaway git repo in tmp_path and runs the script with bash and a made-up denylist file.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "public_check.sh"
GOOD = "Guy Shtainer"
GOOD_MAIL = "293649481+GuyShtainer@users.noreply.github.com"
MODES = ("--staged", "--tree", "--history")
BASE = {"README.md": "ok\n", "STATUS.md": "ok\n", "LICENSE": "ok\n"}


def git(repo, *args):
    env = {"GIT_AUTHOR_NAME": GOOD, "GIT_AUTHOR_EMAIL": GOOD_MAIL, "GIT_COMMITTER_NAME": GOOD,
           "GIT_COMMITTER_EMAIL": GOOD_MAIL, "HOME": str(repo), "PATH": os.environ["PATH"]}
    return subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=off", *args], check=True,
                          capture_output=True, text=True, env=env).stdout


def make(tmp_path, files, deny="literal:zz-no-such-private-value-zz\n"):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.name", GOOD)
    git(r, "config", "user.email", GOOD_MAIL)
    for rel, data in {**BASE, **files}.items():
        p = r / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
    if deny is not None:
        (tmp_path / "deny.txt").write_text(deny)
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


def run(repo, mode, deny="deny.txt", ci=False):
    env = {"PATH": os.environ["PATH"], "HOME": str(repo),
           "THREEDS_MCP_DENYLIST": str(repo.parent / deny)}
    if ci:
        env["CI"] = "true"
    p = subprocess.run(["bash", str(SCRIPT), mode], cwd=repo, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["my file.png", "-dash.png", "back\\slash.png", 'quo"te.png', "caf\u00e9.png", "a b/c d.zip"])
def test_a_banned_type_is_named_whatever_the_file_name_holds(tmp_path, mode, name):
    r = make(tmp_path, {name: "x\n"})
    rc, out = run(r, mode)
    assert rc == 1, out
    assert f"public_check: file of a banned type (original art only, via tools/public_allow.txt '<path> <git hash-object sha>'): {name}" in out


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["my file.txt", "-dash.txt", "back\\slash.txt", 'quo"te.txt', "caf\u00e9.txt", "empty"])
def test_an_odd_but_clean_name_passes(tmp_path, mode, name):
    r = make(tmp_path, {name: "" if name == "empty" else "x\n"})
    rc, out = run(r, mode)
    assert rc == 0, out


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["a\tb.txt", "a\x01b.txt"])
def test_a_control_character_in_a_name_is_withheld(tmp_path, mode, name):
    r = make(tmp_path, {name: "x\n"})
    rc, out = run(r, mode)
    assert rc == 1, out
    assert out.count("file name with control characters (withheld)") == 1, out


@pytest.mark.parametrize("mode", ("--staged", "--tree"))
def test_a_newline_in_a_name_is_withheld(tmp_path, mode):
    r = make(tmp_path, {"a\nb.txt": "x\n", "c\nd.txt": "y\n"})
    rc, out = run(r, mode)
    assert rc == 1, out
    assert out.count("file name with control characters (withheld)") == 2, out


def test_a_newline_in_a_name_in_history_keeps_its_old_answer(tmp_path):
    # pinned, not praised: the history reader writes one name per line, so a newline name arrives as two clean names
    # and is not withheld there (the answer before GATE-SPEED, kept as it was)
    r = make(tmp_path, {"a\nb.txt": "x\n"})
    rc, out = run(r, "--history")
    assert rc == 0, out


@pytest.mark.parametrize("mode", MODES)
def test_a_screenshot_style_name_with_a_space_fails(tmp_path, mode):
    # built at run time: the gate refuses this text in a tracked file
    name = "my shot " + "-".join(["2024", "01", "02_03", "04", "05.678_top"]) + ".txt"
    r = make(tmp_path, {name: "x\n"})
    rc, out = run(r, mode)
    assert rc == 1, out
    assert f"screenshot-style file name (carries the console's local time): {name}" in out


@pytest.mark.parametrize("mode", MODES)
def test_an_empty_big_and_exact_limit_file(tmp_path, mode):
    r = make(tmp_path, {"limit.txt": "x" * 524288, "over.txt": "x" * 524289, "empty.png": ""})
    rc, out = run(r, mode)
    assert rc == 1, out
    assert "file over 512 KB (524289 bytes; needs a tools/public_allow.txt entry): over.txt" in out
    assert "limit.txt" not in out
    assert "banned type" in out and "empty.png" in out


@pytest.mark.parametrize("mode", ("--staged", "--tree"))
def test_a_tracked_symlink_is_refused(tmp_path, mode):
    r = make(tmp_path, {})
    os.symlink("README.md", r / "link")
    git(r, "add", "link")
    git(r, "commit", "-q", "-m", "link")
    rc, out = run(r, mode)
    assert rc == 1, out
    assert "tracked symlink (refused): link" in out


def test_an_untracked_symlink_counts_in_the_tree_only(tmp_path):
    r = make(tmp_path, {})
    os.symlink("README.md", r / "linku")
    assert run(r, "--tree")[0] == 1
    assert run(r, "--staged")[0] == 0
    assert run(r, "--history")[0] == 0


@pytest.mark.parametrize("mode", ("--staged", "--tree"))
def test_a_file_deleted_but_still_tracked(tmp_path, mode):
    r = make(tmp_path, {"gone.png": "x\n", "gone.txt": "x\n"})
    (r / "gone.png").unlink()
    (r / "gone.txt").unlink()
    rc, out = run(r, mode)
    # the index still lists both (staged: banned type named); the tree lists only what is on disk
    assert (rc == 1 and "gone.png" in out) if mode == "--staged" else (rc == 0), out


@pytest.mark.parametrize("mode", MODES)
def test_an_allow_line_for_a_name_with_a_space_excuses_only_that_blob(tmp_path, mode):
    r = make(tmp_path, {"sp ace.png": "x\n"})
    sha = git(r, "hash-object", "sp ace.png").strip()
    (r / "tools").mkdir()
    (r / "tools" / "public_allow.txt").write_text(f"sp ace.png {sha}\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "allow")
    assert run(r, mode)[0] == 0
    (r / "sp ace.png").write_text("changed\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "changed")
    rc, out = run(r, mode)
    assert rc == 1, out
    assert "banned type" in out and "sp ace.png" in out


@pytest.mark.parametrize("mode", MODES)
def test_a_missing_denylist_fails_locally_and_warns_in_ci(tmp_path, mode):
    r = make(tmp_path, {}, deny=None)
    rc, out = run(r, mode, deny="no-such-file.txt")
    assert rc == 1 and "denylist not found at the default or THREEDS_MCP_DENYLIST path" in out, out
    rc, out = run(r, mode, deny="no-such-file.txt", ci=True)
    assert rc == 0 and "warning: denylist not found (CI: private values cannot be checked here)" in out, out


@pytest.mark.parametrize("mode", MODES)
def test_a_denylist_value_in_odd_file_names_is_reported_once_per_file(tmp_path, mode):
    r = make(tmp_path, {"a SECRETVAL b.txt": "x\n", "d e/SECRETVAL": "x\n", "tests/q SECRETVAL.txt": "x\n", "other.txt": "x\n"},
             deny="literal:SECRETVAL\napp:other\n")
    rc, out = run(r, mode)
    assert rc == 1, out
    assert out.count("a file name matches private value (denylist line 1)") == 3, out
    assert "denylist line 2" not in out, out
    assert "SECRETVAL" not in out, out   # the value itself is never printed


@pytest.mark.parametrize("mode", MODES)
def test_an_app_value_counts_in_a_file_name_only_under_the_code_folders(tmp_path, mode):
    r = make(tmp_path, {"tests/SECRETVAL.txt": "x\n", "docs/SECRETVAL.txt": "x\n", "probe/x y/SECRETVAL": "x\n"},
             deny="app:SECRETVAL\n")
    rc, out = run(r, mode)
    assert rc == 1, out
    assert out.count("a file name matches private value (denylist line 1)") == 2, out


@pytest.mark.parametrize("mode", MODES)
def test_names_of_code_list_and_patch_files_with_spaces(tmp_path, mode):
    r = make(tmp_path, {"a b/cheats.txt": "x\n", "my patch.IPS": "x\n", "cheats.txt.bak": "x\n"})
    rc, out = run(r, mode)
    assert rc == 1, out
    assert "a code list or patch file by name (keep it local): a b/cheats.txt" in out
    assert "a code list or patch file by name (keep it local): my patch.IPS" in out
    assert "cheats.txt.bak" not in out


@pytest.mark.parametrize("mode", ("--staged", "--tree"))
def test_an_unreadable_file_is_skipped_by_the_name_checks(tmp_path, mode):
    r = make(tmp_path, {"locked.png": "x\n"})
    if mode == "--tree":
        (r / "locked.png").chmod(0)
        try:
            if os.access(r / "locked.png", os.R_OK):
                pytest.skip("running as a user that can read it anyway")
            rc, out = run(r, mode)
        finally:
            (r / "locked.png").chmod(0o644)
        # the same answer the per-file version gave: the row is dropped, the name checks never see it
        assert rc == 0, out
    else:
        rc, out = run(r, mode)
        assert rc == 1 and "locked.png" in out, out
