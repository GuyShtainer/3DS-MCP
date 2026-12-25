"""The keeper's commands (brief UN-U1c-2a; UNATTENDED-PLAN 6.1 row P10).

No keeper starts here against a real folder: the autouse fixture makes every way out raise. Ids are made up.
"""

import os
import subprocess
import sys
from datetime import date

import pytest

from tests.test_unattended_keeper import harness  # noqa: F401 - the fixture
from threeds_mcp import cli
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.unattended import controlcmd, keeper, windowlock
from threeds_mcp.unattended.policy import PolicyError
from threeds_mcp.unattended.refused import note_refusal, read_refusal

REAL_RUN_KEEPER = keeper.run_keeper


@pytest.fixture(autouse=True)
def no_way_out(monkeypatch):
    """A test that forgets a fake fails; it does not reach the Mac."""

    def forbidden(*args, **kwargs):
        raise AssertionError("a test reached the Mac")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (os, "kill"), (keeper, "run_keeper")):
        monkeypatch.setattr(owner, name, forbidden)


@pytest.fixture
def keeper_calls(monkeypatch):
    calls, guards = [], []
    monkeypatch.setattr(keeper, "run_keeper", lambda *args, **kwargs: calls.append((args, kwargs)) or 0)
    monkeypatch.setattr(cli, "run_guard", lambda *args, **kwargs: guards.append(args) or 0)
    yield calls
    assert guards == []


# ---- guard --unattended ----------------------------------------------------------


def test_start_the_flag_reaches_the_keeper(keeper_calls):
    """Red when the branch comes after resolve_host (no console.toml here), or parts are passed."""
    assert cli.main(["guard", "--unattended"]) == 0
    assert keeper_calls == [((guard_socket_path(),), {})]


@pytest.mark.parametrize("argv", [["guard", "--unattended", "--phase0"], ["--host", "127.0.0.1", "guard", "--unattended"]])
def test_usage_the_flags_do_not_go_together(keeper_calls, argv):
    """Red when one of the two is dropped silently."""
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == 2
    assert keeper_calls == []


def test_life_lock_one_keeper_at_a_time(keeper_calls):
    """Red when the lock is not taken."""
    fd = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))
    try:
        assert cli.main(["guard", "--unattended"]) == 3
    finally:
        windowlock.release(fd)
    assert keeper_calls == []
    assert read_refusal() == "already_running"


# ---- the refusal file ------------------------------------------------------------


def test_refused_one_line_per_code(capsys, monkeypatch):
    """Red when the code is kept in memory or not at all."""
    codes = ["absent", "absent", "absent", "expired"]

    def load():
        code = codes.pop(0)
        raise PolicyError(code, "made up")

    for _ in range(4):
        assert REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load)) == 2
    lines = capsys.readouterr().err.splitlines()
    assert [line.split("keeper: ")[1] for line in lines] == ["not started: absent: made up", "not started: expired: made up"]
    path = state_dir() / "keeper-refused"
    assert path.read_text() == "expired" and path.stat().st_mode & 0o777 == 0o600
    path.write_text("disabled")  # as an earlier process left it: this one has never said it
    codes.append("disabled")
    REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load))
    assert capsys.readouterr().err == ""
    codes.append("expired")
    REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load))
    assert "not started: expired" in capsys.readouterr().err
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    codes.append("expired")
    REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load))
    assert "not started: expired" in capsys.readouterr().err


def test_refused_a_start_that_serves_forgets_it(harness):  # noqa: F811
    """Red when clear_refusal is missing."""
    note_refusal("no_console", "made up", log=lambda line: None)
    assert read_refusal() == "no_console"
    harness.start()
    assert harness.end() == 0
    assert read_refusal() is None and not (state_dir() / "keeper-refused").exists()
