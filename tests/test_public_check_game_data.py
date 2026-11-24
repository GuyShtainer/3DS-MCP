"""tools/public_check.sh section 8 (R14): no game data in the repo.

Each test builds a throwaway git repo in tmp_path and runs the script with bash, in every mode. All ids and
bytes here are made up; (f)'s fixture uses its own throwaway kinds file, never tools/r14_kinds.txt.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "public_check.sh"
HELPER = SCRIPT.with_name("r14_recipes.py")
GOOD = "Guy Shtainer"
GOOD_MAIL = "293649481+GuyShtainer@users.noreply.github.com"
OWN = "000400000F3DE700"
FOREIGN = "0004000000ABCDEF"
# Built at run time: this file never holds a code-line-shaped line or a long hex run itself.
CODE_LINE = "0" + "1234567" + " " + "89ABCDEF" + "\n"
MODES = ("--staged", "--tree", "--history")


def git(repo, *args):
    env = {"GIT_AUTHOR_NAME": GOOD, "GIT_AUTHOR_EMAIL": GOOD_MAIL, "GIT_COMMITTER_NAME": GOOD,
           "GIT_COMMITTER_EMAIL": GOOD_MAIL, "HOME": str(repo), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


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
    (r / "tools" / "own_title_ids.txt").write_text(f"# ours\n{OWN}  # the test app\n")
    (r / "deny.txt").write_text("literal:zz-no-such-private-value-zz\n")
    (r / ".git" / "info" / "exclude").write_text("deny.txt\n")
    return r


def put(repo, rel, data):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())


def commit(repo, msg="c"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def run(repo, mode):
    env = {"PATH": os.environ["PATH"], "THREEDS_MCP_DENYLIST": str(repo / "deny.txt"), "HOME": str(repo)}
    p = subprocess.run(["bash", str(SCRIPT), mode], cwd=repo, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def expect_fail(repo, mode, tag):
    commit(repo)
    rc, out = run(repo, mode)
    assert rc == 1 and f"R14 {tag}" in out, (mode, out)
    return out


def expect_ok(repo, mode):
    commit(repo)
    rc, out = run(repo, mode)
    assert rc == 0, (mode, out)


def recipe_repo(repo, owner_id, app="demo"):
    put(repo, "tools/r14_kinds.txt", "# throwaway kinds\nmem_write\n")
    put(repo, f"recipes/{app}/app.toml", f'title = "X"\ntitle_id = "{owner_id}"\n')
    put(repo, f"recipes/{app}/run.toml", f'app = "{app}"\n[[step]]\nkind = "mem_write"\n')


def test_helper_exists():
    assert HELPER.is_file()


@pytest.mark.parametrize("mode", MODES)
def test_code_line_in_markdown_fails(repo, mode):
    put(repo, "docs/notes.md", "intro\n" + CODE_LINE + "outro\n")
    out = expect_fail(repo, mode, "a")
    assert "docs/notes.md" in out and "0123" not in out


@pytest.mark.parametrize("mode", MODES)
def test_cheats_txt_by_name_fails(repo, mode):
    put(repo, f"luma/titles/{FOREIGN}/cheats.txt", "[x]\n")
    expect_fail(repo, mode, "b")


@pytest.mark.parametrize("mode", MODES)
def test_ips_under_docs_fails(repo, mode):
    put(repo, "docs/patch.ips", b"PATCH\x00\x01EOF")
    expect_fail(repo, mode, "b")


@pytest.mark.parametrize("mode", MODES)
def test_sixteen_hex_txt_by_name_fails(repo, mode):
    put(repo, f"somewhere/{FOREIGN}.txt", "x\n")
    expect_fail(repo, mode, "b")


@pytest.mark.parametrize("mode", MODES)
def test_fixture_code_list_for_a_foreign_id_fails(repo, mode):
    put(repo, f"tests/fixtures/codes/{FOREIGN}.txt", CODE_LINE)
    expect_fail(repo, mode, "c")


@pytest.mark.parametrize("mode", MODES)
def test_fixture_code_list_with_no_id_fails(repo, mode):
    """N5: a fixture with no title id at all never passes."""
    put(repo, "tests/fixtures/codes/misc.txt", CODE_LINE)
    expect_fail(repo, mode, "c")


@pytest.mark.parametrize("mode", MODES)
def test_fixture_ips_with_foreign_parent_folder_fails(repo, mode):
    put(repo, f"tests/fixtures/mods/{FOREIGN}/code.ips", b"PATCH\x00EOF")
    expect_fail(repo, mode, "c")


@pytest.mark.parametrize("mode", MODES)
def test_manifest_with_symbols_for_a_foreign_id_fails(repo, mode):
    put(repo, "manifests/g.toml", f'title = "G"\ntitle_id = "{FOREIGN}"\n[symbol.counter]\nsize = 4\n')
    expect_fail(repo, mode, "d")


@pytest.mark.parametrize("mode", MODES)
def test_manifest_with_symbols_for_our_id_passes(repo, mode):
    put(repo, "manifests/t.toml", f'title = "T"\ntitle_id = "{OWN}"\n[symbol.counter]\nsize = 4\n')
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_long_hex_line_fails_on_the_local_grep(repo, mode):
    put(repo, "docs/dump.md", "A" * 300 + "\n")
    expect_fail(repo, mode, "e")


@pytest.mark.parametrize("mode", MODES)
def test_255_hex_digits_pass(repo, mode):
    put(repo, "docs/short.md", "a" * 255 + "\n")
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_recipe_with_a_rev3_step_for_a_foreign_title_fails(repo, mode):
    recipe_repo(repo, FOREIGN)
    expect_fail(repo, mode, "f")


@pytest.mark.parametrize("mode", MODES)
def test_recipe_with_a_rev3_step_for_our_title_passes(repo, mode):
    recipe_repo(repo, OWN)
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_recipe_with_no_manifest_fails(repo, mode):
    recipe_repo(repo, OWN)
    (repo / "recipes" / "demo" / "app.toml").unlink()
    expect_fail(repo, mode, "f")


@pytest.mark.parametrize("mode", MODES)
def test_recipe_passes_while_the_kinds_file_is_empty(repo, mode):
    recipe_repo(repo, FOREIGN)
    put(repo, "tools/r14_kinds.txt", "")
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_recipe_under_recipes_local_is_not_checked(repo, mode):
    recipe_repo(repo, FOREIGN, app="demo")
    (repo / "recipes" / "local").mkdir()
    (repo / "recipes" / "demo").rename(repo / "recipes" / "local" / "demo")
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_our_own_fixture_code_list_passes(repo, mode):
    put(repo, f"tests/fixtures/codes/{OWN}.txt", CODE_LINE)
    put(repo, "tests/fixtures/codes/titled.txt", f"# title {OWN}\n" + CODE_LINE)
    put(repo, f"tests/fixtures/mods/{OWN}/code.ips", b"PATCH\x00EOF")
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_policy_vectors_as_tracked_today_pass(repo, mode):
    put(repo, "rosalina-mcp/host/policy_vectors.txt", "vector " + "ab" * 150 + "\n")
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_content_line_excuses_a_blob_of_ours(repo, mode):
    put(repo, "data/own.txt", "B" * 300 + "\n")
    sha = git(repo, "hash-object", "data/own.txt").strip()
    put(repo, "tools/public_allow.txt", f"data/own.txt {sha} content\n")
    expect_ok(repo, mode)


def test_history_fails_when_the_bad_file_was_added_and_deleted(repo):
    put(repo, f"luma/titles/{FOREIGN}/cheats.txt", CODE_LINE)
    commit(repo, "add")
    (repo / "luma" / "titles" / FOREIGN / "cheats.txt").unlink()
    commit(repo, "delete")
    rc, out = run(repo, "--history")
    assert rc == 1 and "R14" in out, out
    # the tree is clean now, so only history sees it
    rc, out = run(repo, "--tree")
    assert rc == 0, out
