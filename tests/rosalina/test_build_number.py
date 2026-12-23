"""PLAN 3.5 / M1c-1: `build.sh number` (the per-user counter and its lock) and the stamp's STAMP_BUILD rule.

Every run is `sh <tree>/rosalina-mcp/build.sh ...` from a cwd outside every repo, with a scratch THREEDS_MCP_STATE_DIR and a
scratch HOME: the real state folder and the real rosalina-mcp/out/ are never touched."""

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

RM = Path(__file__).resolve().parents[2] / "rosalina-mcp"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def make_tree(root: Path) -> Path:
    (root / "rosalina-mcp").mkdir(parents=True)
    for name in ("build.sh", "pins.env"):
        shutil.copy(RM / name, root / "rosalina-mcp" / name)
    return root


def run_git(*args, cwd):
    subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def env(tmp_path):
    state = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "cwd"  # the third folder, outside every repo
    work.mkdir()
    return {"state": state, "work": work, "env": {**os.environ, "THREEDS_MCP_STATE_DIR": str(state), "HOME": str(home)}}


def sh(env, tree, *args, wait=None, timeout=60):
    e = dict(env["env"])
    if wait is not None:
        e["BUILD_NUMBER_LOCK_WAIT"] = str(wait)
    return subprocess.run(["sh", str(tree / "rosalina-mcp" / "build.sh"), *args], cwd=env["work"], env=e, capture_output=True,
                          text=True, timeout=timeout)


def test_six_runs_from_two_clones_and_a_worktree_give_six_different_numbers(env, tmp_path):
    origin = make_tree(tmp_path / "origin")
    run_git("init", "-q", cwd=origin)
    run_git("add", ".", cwd=origin)
    run_git("commit", "-q", "-m", "x", cwd=origin)
    clone_a, clone_b, worktree = tmp_path / "clone_a", tmp_path / "clone_b", tmp_path / "worktree"
    run_git("clone", "-q", str(origin), str(clone_a), cwd=tmp_path)
    run_git("clone", "-q", str(origin), str(clone_b), cwd=tmp_path)
    run_git("worktree", "add", "-q", "-b", "wt", str(worktree), cwd=clone_a)
    numbers = []
    for tree in (clone_a, clone_b, worktree, clone_a, clone_b, worktree):
        done = sh(env, tree, "number")
        assert done.returncode == 0, done.stderr
        numbers.append(int(done.stdout))
    assert len(set(numbers)) == 6 and numbers == [2, 3, 4, 5, 6, 7]
    assert (env["state"] / "rosalina-build-number").read_text().strip() == "7"
    assert stat.S_IMODE(env["state"].stat().st_mode) == 0o700
    assert not (env["state"] / "rosalina-build-number.lock").exists()
    assert not list(env["state"].glob("*.tmp.*"))


def test_the_default_folder_is_under_home_when_the_variable_is_empty(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    env["env"]["THREEDS_MCP_STATE_DIR"] = ""
    assert sh(env, tree, "number").stdout.strip() == "2"
    assert (Path(env["env"]["HOME"]) / ".local" / "state" / "3ds-mcp" / "rosalina-build-number").read_text().strip() == "2"


def test_fails_at_65535_and_never_wraps(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    env["state"].mkdir()
    counter = env["state"] / "rosalina-build-number"
    counter.write_text("65534\n")
    assert sh(env, tree, "number").stdout.strip() == "65535"
    done = sh(env, tree, "number")
    assert done.returncode != 0 and "65535" in done.stderr and done.stdout == ""
    assert counter.read_text().strip() == "65535"
    assert not (env["state"] / "rosalina-build-number.lock").exists()  # the failure released the lock


def test_a_damaged_counter_fails(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    env["state"].mkdir()
    (env["state"] / "rosalina-build-number").write_text("abc\n")
    done = sh(env, tree, "number")
    assert done.returncode != 0 and "does not hold a number" in done.stderr


@pytest.mark.real_time
def test_a_left_lock_fails_after_the_wait_naming_the_folder(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    lock = env["state"] / "rosalina-build-number.lock"
    lock.mkdir(parents=True)
    started = time.monotonic()
    done = sh(env, tree, "number", wait=2)
    assert 1.5 <= time.monotonic() - started < 8
    assert done.returncode != 0 and f"build counter locked: {lock}" in done.stderr
    assert lock.is_dir()  # it is not ours to remove


@pytest.mark.real_time
def test_a_left_lock_with_the_default_wait_fails_after_about_ten_seconds(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    lock = env["state"] / "rosalina-build-number.lock"
    lock.mkdir(parents=True)
    started = time.monotonic()
    done = sh(env, tree, "number")
    elapsed = time.monotonic() - started
    assert 9.5 <= elapsed < 12 and done.returncode != 0 and str(lock) in done.stderr


def stamp(tree, text):
    out = tree / "rosalina-mcp" / "out"
    out.mkdir(exist_ok=True)
    (out / "fetch-stamp.env").write_text(text)


@pytest.mark.parametrize("flags,mode,debug", [([], "patched", 0), (["--debug"], "patched", 1)])
def test_a_patched_build_without_stamp_build_fails_before_any_toolchain_check(env, tmp_path, flags, mode, debug):
    tree = make_tree(tmp_path / "t")
    stamp(tree, f"STAMP_COMMIT=abc\nSTAMP_MODE={mode}\nSTAMP_DEBUG={debug}\n" + ("STAMP_SET=full\n" if debug else ""))
    env["env"]["STAMP_BUILD"] = "9"  # a value from the environment must not stand in for the stamp's line
    done = sh(env, tree, "build", *flags)
    assert done.returncode != 0 and "fetch stamp has no STAMP_BUILD; run fetch again" in done.stderr, done.stderr
    assert "devkitARM" not in done.stderr and "arm-none-eabi" not in done.stderr


def test_a_stock_build_does_not_ask_for_stamp_build(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    stamp(tree, "STAMP_COMMIT=abc\nSTAMP_MODE=stock\nSTAMP_DEBUG=0\n")
    done = sh(env, tree, "build", "--stock")
    assert "STAMP_BUILD" not in done.stderr  # it goes on to the toolchain checks, which fail here (no PC tools)


def test_a_bad_stamp_build_value_is_refused(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    stamp(tree, "STAMP_COMMIT=abc\nSTAMP_MODE=patched\nSTAMP_DEBUG=0\nSTAMP_BUILD=1\n")
    assert "outside 2..65535" in sh(env, tree, "build").stderr


def test_a_stamp_build_that_is_not_a_number_fails_too(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    stamp(tree, "STAMP_COMMIT=abc\nSTAMP_MODE=patched\nSTAMP_DEBUG=0\nSTAMP_BUILD=abc\n")
    done = sh(env, tree, "build")
    assert done.returncode != 0 and "not a decimal number" in done.stderr and "arm-none-eabi" not in done.stderr


def test_a_missing_counter_continues_after_the_manifests_build_number(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    (tree / "rosalina-mcp" / "out").mkdir()
    (tree / "rosalina-mcp" / "out" / "MANIFEST.json").write_text('{"build_number": 41}')
    assert sh(env, tree, "number").stdout.strip() == "42"
    assert sh(env, tree, "number").stdout.strip() == "43"  # now the counter leads


@pytest.mark.parametrize("text", ['{"build_number": "x"}', "{broken", '{"build_number": 70000}', '{"build_number": 1}', "{}", '{"build_number": 010}', '{"build_number": "010"}'])
def test_a_missing_counter_ignores_an_unusable_manifest(env, tmp_path, text):
    tree = make_tree(tmp_path / "t")
    (tree / "rosalina-mcp" / "out").mkdir()
    (tree / "rosalina-mcp" / "out" / "MANIFEST.json").write_text(text)
    assert sh(env, tree, "number").stdout.strip() == "2"


def test_the_lock_is_released_at_once_and_not_again_after_the_parents_later_work(env, tmp_path):
    """`build.sh all` runs fetch then the PC build in one shell: model it by sourcing the functions (`set -- lib`) and calling
    do_number twice in this shell, not in $( ). Another process then leaves an EMPTY lock folder; a stale EXIT trap
    in the parent (a `{ }` body) would rmdir it at exit, so it must survive."""
    tree = make_tree(tmp_path / "t")
    lock = env["state"] / "rosalina-build-number.lock"
    out = tmp_path / "numbers"
    script = (
        "set -eu\nset -- lib\n. \"$0\"\n"
        f"do_number > '{out}.1'\n[ ! -d '{lock}' ] || {{ echo lock-left; exit 3; }}\n"
        f"do_number > '{out}.2'\n[ ! -d '{lock}' ] || {{ echo lock-left; exit 3; }}\n"
        f"mkdir '{lock}'\n"  # another process takes the lock during the parent's later work
        "sleep 1\n"
    )
    done = subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [Path(f"{out}.{i}").read_text().strip() for i in (1, 2)] == ["2", "3"]
    assert lock.is_dir()  # the parent's exit fired no stale rmdir
    lock.rmdir()
    assert sh(env, tree, "number").stdout.strip() == "4"


def test_eight_parallel_runs_give_eight_different_numbers_and_leave_nothing(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    e = dict(env["env"], BUILD_NUMBER_LOCK_WAIT="30")
    procs = [subprocess.Popen(["sh", str(tree / "rosalina-mcp" / "build.sh"), "number"], cwd=env["work"], env=e,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(8)]
    results = [p.communicate(timeout=60) + (p.returncode,) for p in procs]
    assert all(rc == 0 for _, _, rc in results), results
    numbers = sorted(int(o) for o, _, _ in results)
    assert numbers == list(range(2, 10))
    assert (env["state"] / "rosalina-build-number").read_text().strip() == "9"
    assert not (env["state"] / "rosalina-build-number.lock").exists()
    assert not list(env["state"].glob("*.tmp.*"))


@pytest.mark.parametrize("value", ["010", "02", "00"])
def test_a_stamp_build_with_a_leading_zero_fails_before_any_toolchain_check(env, tmp_path, value):
    tree = make_tree(tmp_path / "t")
    stamp(tree, f"STAMP_COMMIT=abc\nSTAMP_MODE=patched\nSTAMP_DEBUG=0\nSTAMP_BUILD={value}\n")
    done = sh(env, tree, "build")
    assert done.returncode != 0 and "leading zero" in done.stderr and "run fetch again" in done.stderr and "arm-none-eabi" not in done.stderr


def test_a_counter_with_a_leading_zero_fails(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    env["state"].mkdir()
    (env["state"] / "rosalina-build-number").write_text("010\n")
    assert "does not hold a number" in sh(env, tree, "number").stderr


def test_an_exported_build_sh_lib_no_longer_turns_a_step_into_a_silent_no_op(env, tmp_path):
    """M1c-1 as-built d1: the old environment switch is gone; `number` still prints a number with it set."""
    tree = make_tree(tmp_path / "t")
    e = {**env, "env": {**env["env"], "BUILD_SH_LIB": "1"}}
    done = sh(e, tree, "number")
    assert done.returncode == 0 and done.stdout.strip() == "2", done.stdout + done.stderr


def test_a_missing_counter_continues_after_the_highest_of_the_three_manifests(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    out = tree / "rosalina-mcp" / "out"
    out.mkdir()
    (out / "MANIFEST.json").write_text('{"build_number": 5}')
    (out / "MANIFEST-release.json").write_text('{"build_number": 21}')
    (out / "MANIFEST-debug.json").write_text('{"build_number": 9}')
    (out / "MANIFEST-drill.json").write_text('{"build_number": 500}')  # not one of the three
    assert sh(env, tree, "number").stdout.strip() == "22"


def test_a_missing_counter_uses_a_lone_release_manifest_and_skips_a_bad_one(env, tmp_path):
    tree = make_tree(tmp_path / "t")
    out = tree / "rosalina-mcp" / "out"
    out.mkdir()
    (out / "MANIFEST-release.json").write_text('{"build_number": 30}')  # a failed run left only this
    (out / "MANIFEST-debug.json").write_text("{broken")
    assert sh(env, tree, "number").stdout.strip() == "31"


def marker_check(env, tree, elf, number):
    script = f"set -eu\nset -- lib\n. \"$0\"\ncheck_build_marker '{elf}' {number}\n"
    return subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh")], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)


def test_the_elf_build_marker_check(env, tmp_path):
    """PLAN 3.5 n10: the check `do_build` runs before makerom, on fake ELF files."""
    tree = make_tree(tmp_path / "t")
    good, none, other = tmp_path / "good.elf", tmp_path / "none.elf", tmp_path / "other.elf"
    good.write_bytes(b"\x7fELF\0\0junk\0MCP-BUILD 7u\0more")
    none.write_bytes(b"\x7fELF\0\0junk\0no marker here\0")
    other.write_bytes(b"\x7fELF\0\0junk\0MCP-BUILD 17u\0MCP-BUILD 8u\0")
    assert marker_check(env, tree, good, 7).returncode == 0
    for elf in (none, other):
        done = marker_check(env, tree, elf, 7)
        assert done.returncode != 0
        assert "the module does not carry build 7: MCP_DEFINES did not reach the compile (P1)" in done.stderr
    assert marker_check(env, tree, other, 8).returncode == 0
    assert marker_check(env, tree, other, 1).returncode != 0  # "MCP-BUILD 1u" is not inside "MCP-BUILD 17u"
    missing = marker_check(env, tree, tmp_path / "absent.elf", 7)
    assert missing.returncode != 0 and "does not exist" in missing.stderr


def test_build_sh_calls_the_marker_check_for_patched_builds_before_makerom():
    text = (RM / "build.sh").read_text()
    assert '[ "$MODE" != patched ] || check_build_marker "$SM/rosalina/rosalina.elf" "$STAMP_BUILD"' in text


def test_d9b_a_wiped_counter_continues_after_a_packed_builds_manifest(env, tmp_path):
    """AU4d: MANIFEST-release-pack.json counts too, else a wiped counter repeats a packed build's number."""
    tree = make_tree(tmp_path / "t")
    out = tree / "rosalina-mcp" / "out"
    out.mkdir()
    (out / "MANIFEST-release-pack.json").write_text('{"build_number": 40}')
    assert sh(env, tree, "number").stdout.strip() == "41"
