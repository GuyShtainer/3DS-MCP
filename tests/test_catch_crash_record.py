"""The catch record survives a killed server (KIT-PLAN R1.13, review B1)."""

import os
import subprocess
import sys

import pytest

from tests.server_helpers import build
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import catchrecord

pytestmark = pytest.mark.anyio


def dead_pid() -> int:
    """A pid that existed and is gone."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_write_update_remove_round_trip(isolated_env):
    record = catchrecord.write("n1", 7, "running", armed_bits=2)
    assert record.server_pid == os.getpid() and record.caught_pid == 7
    path = catchrecord.record_path("n1")
    assert path.name == "catch-live-n1.json" and path.parent == state_dir()
    updated = catchrecord.update("n1", state="stopped", any_z=True)
    assert (updated.state, updated.any_z, updated.armed_bits, updated.caught_pid) == ("stopped", True, 2, 7)
    assert catchrecord.read("n1") == updated
    assert not list(state_dir().glob("*.tmp"))
    catchrecord.remove("n1")
    catchrecord.remove("n1")  # a missing file is fine
    assert catchrecord.read("n1") is None


def test_record_write_fails_is_a_record_error(isolated_env, monkeypatch):
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "no space")))
    with pytest.raises(catchrecord.CatchRecordError):
        catchrecord.write("n1", 7, "running")
    assert catchrecord.read("n1") is None


def test_record_holds_no_name_address_or_bytes(isolated_env):
    catchrecord.write("n1", 7, "stopped")
    text = catchrecord.record_path("n1").read_text()
    assert set(__import__("json").loads(text)) == {"console_id", "server_pid", "caught_pid", "state", "any_z", "armed_bits", "wall"}


@pytest.mark.parametrize(
    ("state", "any_z", "reason"),
    [("stopped", False, "catch_lost_stopped"), ("running", False, "catch_lost"), ("running", True, "catch_lost_stopped")],
)
async def test_stale_record_latches_at_start(isolated_env, state, any_z, reason):
    """A record whose server is dead latches before the first tool's gate check, and is removed."""
    catchrecord.write("n1", 7, state, any_z=any_z, armed_bits=2, server_pid=dead_pid())
    h = build()  # a new server starts: the Gate reads the records in its constructor
    assert h.rig.guard.pending and h.rig.guard.pending[0].startswith(reason + ":")
    assert "ended without closing it" in h.rig.guard.pending[0] and h.rig.guard.pending_ids == ["n1"]
    assert catchrecord.read("n1") is None
    assert h.gate.recovered_catches == h.rig.guard.pending


async def test_stale_record_keeps_disarm_owed(isolated_env):
    """The armed bits are handed on as owed; the first catch end after the clear sends the DISARM (K1-B's ``LaunchArming``)."""
    catchrecord.write("n1", 7, "running", armed_bits=2, server_pid=dead_pid())
    h = build()
    assert h.gate.owed_arm_bits == {"n1": 2}


async def test_live_pid_record_left_alone(isolated_env):
    catchrecord.write("n1", 7, "stopped", server_pid=os.getppid())  # alive: another server holds the lock
    h = build()
    assert h.rig.guard.pending == [] and h.gate.owed_arm_bits == {}
    assert catchrecord.read("n1") is not None


async def test_unreadable_record_latches(isolated_env):
    catchrecord.record_path("n1").write_text("{not json")
    h = build()
    assert h.rig.guard.pending and h.rig.guard.pending[0].startswith("catch_lost_stopped:")
    assert not catchrecord.record_path("n1").exists()


def test_other_console_id_refused(isolated_env):
    with pytest.raises(ValueError):
        catchrecord.write("n2", 7, "running")
