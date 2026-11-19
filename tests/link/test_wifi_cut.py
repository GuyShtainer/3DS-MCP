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
        '  -getairportpower) echo "Wi-Fi Power ($2): ${STUB_WIFI:-On}" ;;\n'
        "  *) echo \"stub: refusing $1\" >&2; exit 9 ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()

    def run(*args, wifi="On"):
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "TMPDIR": str(tmpdir), "STUB_WIFI": wifi}
        done = subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, check=False, env=env)  # noqa: S603, S607
        return done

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
