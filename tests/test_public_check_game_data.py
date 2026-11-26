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
    (r / "tools" / "r14_fake_ids.txt").write_text(f"# R14b (j) is its own check (tests/test_public_check_ip.py); this id is made up\nfake {FOREIGN}\n")
    (r / "tools" / "r14_kinds.txt").write_text("# throwaway kinds (S7: an empty or missing file fails closed)\nmem_write\n")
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


def manifest(repo, app, title_id):
    put(repo, f"recipes/{app}/app.toml", f'title = "X"\ntitle_id = "{title_id}"\n')


def recipe_repo(repo, owner_id, app="demo", body=None):
    """A tracked manifest plus a recipe in K7's real shape (the step key is `do`); the kinds file is a throwaway."""
    put(repo, "tools/r14_kinds.txt", "# throwaway kinds\nmem_write\n")
    manifest(repo, app, owner_id)
    put(repo, f"recipes/{app}/run.toml", body or f'app = "{app}"\ntitle_id = "{owner_id}"\n[[step]]\ndo = "mem_write"\n')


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
def test_recipe_fails_closed_while_the_kinds_file_is_empty(repo, mode):
    """S7: an empty kinds file no longer skips R14 (f); r14_recipes.py reports it ([NO_KINDS]) and the check fails."""
    recipe_repo(repo, FOREIGN)
    put(repo, "tools/r14_kinds.txt", "")
    out = expect_fail(repo, mode, "f")
    assert "no rev3 kind" in out, (mode, out)


@pytest.mark.parametrize("mode", MODES)
def test_recipe_fails_closed_while_the_kinds_file_is_missing(repo, mode):
    """S7: a missing kinds file is the same as an empty one."""
    recipe_repo(repo, FOREIGN)
    (repo / "tools" / "r14_kinds.txt").unlink()
    out = expect_fail(repo, mode, "f")
    assert "no rev3 kind" in out, (mode, out)


def _local_recipe_repo(repo):
    put(repo, ".gitignore", "recipes/local/\n")
    recipe_repo(repo, FOREIGN)  # tracked manifest of a foreign title, recipes/demo/run.toml
    (repo / "recipes" / "demo" / "run.toml").rename(repo / "recipes" / "demo" / "run.toml.moved")
    put(repo, "recipes/local/run.toml", (repo / "recipes" / "demo" / "run.toml.moved").read_text())
    (repo / "recipes" / "demo" / "run.toml.moved").unlink()


@pytest.mark.parametrize("mode", MODES)
def test_git_ignored_recipes_local_is_not_checked(repo, mode):
    _local_recipe_repo(repo)
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_force_added_recipes_local_is_still_checked(repo, mode):
    _local_recipe_repo(repo)
    git(repo, "add", "-A")
    git(repo, "add", "-f", "recipes/local")
    git(repo, "commit", "-qm", "c")
    rc, out = run(repo, mode)
    assert rc == 1 and "R14 f" in out, (mode, out)


@pytest.mark.parametrize("mode", MODES)
def test_our_own_fixture_code_list_passes(repo, mode):
    put(repo, f"tests/fixtures/codes/{OWN}.txt", CODE_LINE)
    put(repo, "tests/fixtures/codes/titled.txt", f"# title {OWN}\n" + CODE_LINE)
    put(repo, f"tests/fixtures/mods/{OWN}/code.ips", b"PATCH\x00EOF")
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_policy_vectors_as_tracked_today_pass(repo, mode):
    real = SCRIPT.parent.parent / "rosalina-mcp" / "host" / "policy_vectors.txt"
    put(repo, "rosalina-mcp/host/policy_vectors.txt", real.read_bytes())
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


# ---- the review's fixes (KIT-R14-ASBUILT): B1 shapes, S1, S2, S4, N1, N2, N3 ----

def _fail_f(repo, mode, body, owner):
    recipe_repo(repo, owner, body=body)
    expect_fail(repo, mode, "f")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name,body", [
    ("do-foreign-manifest", None),
    ("finally", f'app = "demo"\n[[step]]\ndo = "wait"\n[[finally]]\ndo = "mem_write"\n'),
    ("step-and-steps", f'app = "demo"\n[[step]]\ndo = "wait"\n[[steps]]\ndo = "mem_write"\n'),
    ("kind-and-op", f'app = "demo"\n[[step]]\nkind = "wait"\nop = "mem_write"\n'),
    ("step-table", f'app = "demo"\n[step.a]\ndo = "mem_write"\n'),
    ("nested", f'app = "demo"\n[[step]]\ndo = "wait"\n[step.sub]\n[[step.sub.more]]\ndo = "mem_write"\n'),
    ("step-level-foreign-app", f'app = "demo"\n[[step]]\ndo = "mem_write"\napp = "evil"\n'),
    ("step-level-foreign-title-id", f'app = "demo"\n[[step]]\ndo = "mem_write"\ntitle_id = "{FOREIGN}"\n'),
    ("foreign-header-title-id", f'app = "demo"\ntitle_id = "{FOREIGN}"\n[[step]]\ndo = "mem_write"\n'),
    ("unknown-shape", f'app = "demo"\n[[step]]\ndo = 5\n'),
    ("app-not-a-string", f'app = 7\n[[step]]\ndo = "mem_write"\n'),
])
def test_recipe_shapes_that_must_fail(repo, mode, name, body):
    if name == "do-foreign-manifest":
        recipe_repo(repo, FOREIGN)
        expect_fail(repo, mode, "f")
        return
    if name == "step-level-foreign-app":
        manifest(repo, "evil", FOREIGN)
    # the header's manifest is ours only where the case is about another field
    owned_header = name in ("step-level-foreign-app", "step-level-foreign-title-id", "foreign-header-title-id", "unknown-shape", "app-not-a-string")
    _fail_f(repo, mode, body, OWN if owned_header else FOREIGN)


@pytest.mark.parametrize("mode", MODES)
def test_recipe_with_only_benign_steps_passes(repo, mode):
    recipe_repo(repo, OWN, body='app = "demo"\n[[step]]\ndo = "wait"\n[[finally]]\ndo = "close"\n')
    expect_ok(repo, mode)


@pytest.mark.parametrize("mode", MODES)
def test_recipe_prefix_kind_and_owned_step_app_pass(repo, mode):
    put(repo, "tools/r14_kinds.txt", "mem_*\n")
    manifest(repo, "demo", OWN)
    manifest(repo, "other", OWN)
    put(repo, "recipes/demo/run.toml", f'app = "demo"\ntitle_id = "{OWN}"\n[[step]]\ndo = "mem_read"\napp = "other"\n')
    expect_ok(repo, mode)


def test_history_fails_for_an_added_then_deleted_foreign_recipe(repo):
    recipe_repo(repo, FOREIGN)
    commit(repo, "add")
    git(repo, "rm", "-rq", "recipes")
    commit(repo, "delete")
    rc, out = run(repo, "--history")
    assert rc == 1 and "R14 f" in out, out
    rc, out = run(repo, "--tree")
    assert rc == 0, out


def test_history_fails_for_a_foreign_recipe_on_a_merged_then_deleted_branch(repo):
    """S1: default history simplification prunes a side branch whose net change to recipes/ is nil."""
    commit(repo, "base")
    git(repo, "checkout", "-q", "-b", "side")
    recipe_repo(repo, FOREIGN)
    commit(repo, "add on side")
    git(repo, "rm", "-rq", "recipes")
    commit(repo, "delete on side")
    git(repo, "checkout", "-q", "main")
    put(repo, "data/other.md", "other\n")
    commit(repo, "main moves")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    git(repo, "branch", "-q", "-D", "side")
    rc, out = run(repo, "--history")
    assert rc == 1 and "R14 f" in out, out


@pytest.mark.parametrize("mode", MODES)
def test_a_content_line_does_not_excuse_a_long_hex_run_in_a_later_blob(repo, mode):
    """S1: the excuse is per blob; a changed file loses it."""
    put(repo, "data/own.md", "small\n")
    sha = git(repo, "hash-object", "data/own.md").strip()
    put(repo, "tools/public_allow.txt", f"data/own.md {sha} content\n")
    put(repo, "data/own.md", "small\n" + "C" * 300 + "\n")
    expect_fail(repo, mode, "e")


SYMBOL_SPELLINGS = {
    "table": '[symbol.g]\naddress = "0x1"\n',
    "dotted": 'symbol.g.address = "0x1"\n',
    "quoted": '["symbol".g]\naddress = "0x1"\n',
    "inline": 'symbol = { g = { address = "0x1" } }\n',
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("spelling", sorted(SYMBOL_SPELLINGS))
def test_symbol_spellings_for_a_foreign_title_fail(repo, mode, spelling):
    put(repo, "manifests/g.toml", f'title_id = "{FOREIGN}"\n' + SYMBOL_SPELLINGS[spelling])
    expect_fail(repo, mode, "d")


@pytest.mark.parametrize("mode", MODES)
def test_symbols_with_no_title_id_fail(repo, mode):
    put(repo, "manifests/g.toml", SYMBOL_SPELLINGS["table"])
    expect_fail(repo, mode, "d")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("magic", [b"PATCH", b"BPS1", b"UPS1"])
def test_patch_magic_under_another_name_fails(repo, mode, magic):
    put(repo, "docs/blob.dat", magic + b"\x00\x01\x02")
    expect_fail(repo, mode, "b")


def test_patch_magic_inside_the_fixture_folder_is_judged_by_its_id(repo):
    put(repo, f"tests/fixtures/mods/{OWN}/code.ips", b"PATCH\x00EOF")
    expect_ok(repo, "--tree")


@pytest.mark.parametrize("mode", ("--staged", "--tree"))
def test_a_relative_script_path_from_a_subfolder(repo, mode, tmp_path):
    """N1: a hand run as `cd docs && ../tools/public_check.sh` found no helper."""
    import shutil
    (repo / "tools").mkdir(exist_ok=True)
    shutil.copy(SCRIPT, repo / "tools" / "public_check.sh")
    shutil.copy(HELPER, repo / "tools" / "r14_recipes.py")
    shutil.copy(HELPER.with_name("r14_magics.py"), repo / "tools" / "r14_magics.py")
    put(repo, "recipes/demo/app.toml", f'title_id = "{OWN}"\n')
    commit(repo)
    env = {"PATH": os.environ["PATH"], "THREEDS_MCP_DENYLIST": str(repo / "deny.txt"), "HOME": str(repo)}
    p = subprocess.run(["bash", "../tools/public_check.sh", mode], cwd=repo / "recipes", capture_output=True,
                       text=True, env=env)
    assert p.returncode == 0, p.stdout + p.stderr


def _helper_without_tomllib(*args):
    code = ("import sys, runpy; sys.modules['tomllib'] = None; sys.argv = ['h'] + sys.argv[1:]; "
            f"runpy.run_path({str(HELPER)!r}, run_name='__main__')")
    return subprocess.run(["python3", "-I", "-c", code, *args], capture_output=True, text=True)


def test_python_before_3_11_gives_one_plain_line(tmp_path):
    kinds, own, lst, toml = (tmp_path / n for n in ("k", "o", "l", "t.toml"))
    kinds.write_text("mem_write\n")
    own.write_text(OWN + "\n")
    toml.write_text('app = "x"\n')
    lst.write_text(f"recipes/x/run.toml\t{toml}\n")
    p = _helper_without_tomllib("--recipes", str(kinds), str(own), str(lst))
    assert p.returncode == 1 and "Python 3.11" in p.stdout and "Traceback" not in p.stderr, (p.stdout, p.stderr)
    kinds.write_text("")  # an empty kinds file fails closed, before the tomllib check (Phase 4 plan v5, review 3 S8)
    p = _helper_without_tomllib("--recipes", str(kinds), str(own), str(lst))
    assert p.returncode == 1 and "fail closed" in p.stdout and "Traceback" not in p.stderr, (p.stdout, p.stderr)
    toml.write_text(f'title_id = "{FOREIGN}"\n[symbol.g]\na = 1\n')
    lst.write_text(f"m.toml\t{toml}\n")
    p = _helper_without_tomllib("--symbols", str(own), str(lst))
    assert p.returncode == 1 and "m.toml" in p.stdout, (p.stdout, p.stderr)
