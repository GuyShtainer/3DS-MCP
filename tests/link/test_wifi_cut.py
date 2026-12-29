"""tools/wifi_cut.sh: dry runs only, against a stub `networksetup` placed first on PATH in a scratch folder.

The real networksetup is never called: the stub records every call, and each test checks the stub was the one asked.
"""

import os
import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "tools" / "wifi_cut.sh"


@pytest.fixture
def rig(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    stub = bin_dir / "networksetup"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{calls}"\n'
        'case "$1" in\n'
        "  -listallhardwareports) printf 'Hardware Port: Wi-Fi\\nDevice: en9\\n' ;;\n"
        '  -getairportpower) [ -z "${STUB_SLEEP:-}" ] || sleep "$STUB_SLEEP"; echo "Wi-Fi Power ($2): ${STUB_WIFI:-On}" ;;\n'
        '  -setairportpower) [ -n "${STUB_SET:-}" ] || { echo "stub: refusing set" >&2; exit 9; }\n'
        '    [ "$3" = on ] || [ -z "${STUB_OFF_FAIL:-}" ] || exit 1 ;;\n'
        "  *) echo \"stub: refusing $1\" >&2; exit 9 ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()

    def run(*args, wifi="On", **extra):
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "TMPDIR": str(tmpdir), "STUB_WIFI": wifi, **extra}
        done = subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, check=False, env=env)  # noqa: S603, S607
        return done

    run.env = lambda **extra: {"PATH": f"{bin_dir}:/usr/bin:/bin", "TMPDIR": str(tmpdir), "STUB_WIFI": "On", **extra}
    run.calls = calls
    run.tmpdir = tmpdir
    return run


def test_dry_run_prints_state_and_log_path_from_the_stub(rig):
    done = rig("--dry-run", "5")
    assert done.returncode == 0, done
    assert "en9 was on" in done.stdout, done.stdout
    assert str(rig.tmpdir / "wifi_cut.log") in done.stdout, done.stdout
    calls = rig.calls.read_text()
    assert "-getairportpower en9" in calls and "-setairportpower" not in calls, calls


def test_dry_run_with_wifi_off_says_nothing_would_be_cut(rig):
    done = rig("--dry-run", "5", wifi="Off")
    assert done.returncode == 0 and "was off" in done.stdout and "would not be turned on" in done.stdout, done
    assert "-setairportpower" not in rig.calls.read_text()


def test_unreadable_state_refuses(rig):
    done = rig("--dry-run", "--device", "bogus", "5", wifi="Weird")
    assert done.returncode == 2 and "cannot read" in done.stderr, done


def test_a_held_lock_refuses_a_second_cut(rig):
    lock = rig.tmpdir / "wifi_cut.lock"
    lock.mkdir()
    (lock / "pid").write_text(str(os.getpid()))  # this test process is alive
    done = rig("--dry-run", "5")
    assert done.returncode == 2 and "another cut is running" in done.stderr, done
    (lock / "pid").write_text("999999999")  # a dead pid: stale, taken over
    assert rig("--dry-run", "5").returncode == 0


def test_child_checks_its_arguments(rig):
    for bad in (["--child"], ["--child", "en9", "5"], ["--child", "a;b", "5", "/x"], ["--child", "en9", "0", "/x"], ["--child", "en9", "5", "rel"]):
        assert rig(*bad).returncode == 2, bad
    assert "-setairportpower" not in (rig.calls.read_text() if rig.calls.exists() else "")


def test_bad_usage_still_exits_2(rig):
    for bad in (["--dry-run"], ["--dry-run", "0"], ["--dry-run", "abc"], ["--dry-run", "9999"], ["--dry-run", "--device", "a;b", "5"]):
        assert rig(*bad).returncode == 2, bad


def test_two_dry_runs_at_the_same_moment_run_exactly_one(rig):
    env = rig.env(STUB_SLEEP="2")
    procs = [subprocess.Popen(["sh", str(SCRIPT), "--dry-run", "5"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) for _ in range(2)]  # noqa: S603
    outs = [(p.communicate(timeout=30), p.returncode) for p in procs]
    codes = sorted(rc for _, rc in outs)
    assert codes == [0, 2], outs
    refused = [o for o, rc in outs if rc == 2][0]
    # the loser may look between the winner's mkdir and its pid: refused as well, in other words
    assert "another cut is running" in refused[1] or "a lock without a pid exists" in refused[1], refused
    assert not (rig.tmpdir / "wifi_cut.lock").exists()  # the dry run let go of its lock
    assert rig.calls.read_text().count("-getairportpower") == 1  # only the winner asked the stub


def test_a_failed_off_is_logged_before_the_restore(rig):
    log = rig.tmpdir / "wifi_cut.log"
    done = rig("--child", "en9", "1", str(log), STUB_SET="1", STUB_OFF_FAIL="1")
    assert done.returncode == 1, done
    text = log.read_text()
    assert "turning Wi-Fi en9 OFF failed" in text, text
    calls = rig.calls.read_text()
    assert calls.splitlines()[0] == "-setairportpower en9 off" and "-setairportpower en9 on" in calls, calls


def test_two_starts_on_the_same_dead_pid_lock_run_exactly_one(rig):
    lock = rig.tmpdir / "wifi_cut.lock"
    lock.mkdir()
    (lock / "pid").write_text("999999999")  # dead
    env = rig.env(STUB_SLEEP="2")
    procs = [subprocess.Popen(["sh", str(SCRIPT), "--dry-run", "5"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) for _ in range(2)]  # noqa: S603
    outs = [(p.communicate(timeout=30), p.returncode) for p in procs]
    assert sorted(rc for _, rc in outs) == [0, 2], outs
    assert not lock.exists() and not (rig.tmpdir / "wifi_cut.lock.reap").exists()
    assert rig.calls.read_text().count("-getairportpower") == 1


def test_a_lock_without_a_pid_is_refused_and_named(rig):
    lock = rig.tmpdir / "wifi_cut.lock"
    lock.mkdir()
    done = rig("--dry-run", "5")
    assert done.returncode == 2, done
    assert f"rm -rf {lock}" in done.stderr, done.stderr
    assert lock.exists()  # left alone for the human
