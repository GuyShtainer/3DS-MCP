"""The catch record survives a killed server (KIT-PLAN R1.13, review B1)."""

import json
import os
import subprocess
import sys

import anyio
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


_HOLD = (
    "import fcntl, json, os, sys, time\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "os.write(fd, json.dumps({'pid': os.getpid(), 'session_dir': 'x', 'since_wall': 1.0}).encode())\n"
    "print('held', flush=True)\n"
    "time.sleep(60)\n"
)


async def test_live_pid_record_left_alone(isolated_env):
    """Another server really holds the flock (a child process) and the record names it: left alone."""
    lock_path = state_dir() / "console.lock"
    child = subprocess.Popen([sys.executable, "-c", _HOLD, str(lock_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        catchrecord.write("n1", 7, "stopped", server_pid=child.pid)
        h = build()
        assert h.rig.guard.pending == [] and h.gate.owed_arm_bits == {}
        assert catchrecord.read("n1") is not None
    finally:
        child.kill()
        child.wait()


async def test_kill9_leaves_lock_file_naming_a_reused_pid(isolated_env):
    """S-K1-1: the lock file still names a live pid (reused after a kill -9) but nobody holds the flock: the latch fires."""
    pid = os.getppid()  # alive, and not a server
    (state_dir() / "console.lock").write_text(json.dumps({"pid": pid, "session_dir": "x", "since_wall": 1.0}))
    catchrecord.write("n1", 7, "stopped", server_pid=pid)
    h = build()
    assert h.rig.guard.pending and h.rig.guard.pending[0].startswith("catch_lost_stopped:")
    assert catchrecord.read("n1") is None


async def test_record_naming_our_own_pid_is_stale_at_start(isolated_env):
    """S-K1-1: a record that names this very process was written by an earlier server with the same pid: stale."""
    catchrecord.write("n1", 7, "stopped", server_pid=os.getpid())
    h = build()
    assert h.rig.guard.pending and h.rig.guard.pending[0].startswith("catch_lost_stopped:")


async def test_reused_pid_that_holds_no_lock_is_stale(isolated_env):
    """S10: after a kill -9 or a reboot the recorded server pid is often another process; alive but not the lock holder, it latches."""
    catchrecord.write("n1", 7, "stopped", server_pid=os.getppid())  # alive (our parent), no lock file names it
    h = build()
    assert h.rig.guard.pending and h.rig.guard.pending[0].startswith("catch_lost_stopped:")
    assert catchrecord.read("n1") is None


async def test_unreadable_record_latches(isolated_env):
    catchrecord.record_path("n1").write_text("{not json")
    h = build()
    assert h.rig.guard.pending and h.rig.guard.pending[0].startswith("catch_lost_stopped:")
    assert not catchrecord.record_path("n1").exists()


@pytest.mark.parametrize("bad_id", ["N2", "2n", "n", "n2/../x", "n23456789", ""])
def test_a_malformed_console_id_refused(isolated_env, bad_id):
    """Under multi-console the id fence is the id form (config.validate_console_id); the configured set is the guard's."""
    with pytest.raises(ValueError):
        catchrecord.write(bad_id, 7, "running")
    assert not list(state_dir().glob("catch-*"))


def test_a_second_consoles_record_is_kept_apart_from_the_first(isolated_env):
    """Under multi-console ``n2`` has the id form: its record is written and read on its own and never touches ``n1``'s."""
    catchrecord.write("n2", 7, "running")
    assert catchrecord.read("n2") is not None and catchrecord.read("n2").console_id == "n2"
    assert catchrecord.read("n1") is None
    assert catchrecord.record_path("n2") != catchrecord.record_path("n1")


async def test_record_written_before_handover(isolated_env, tmp_path, monkeypatch) -> None:
    """The record is written (stopped, the held pid) before the first ``c`` goes out."""
    from tests.catch_support import catch_client

    async with catch_client(tmp_path) as rig:
        stub, seen = rig.g.stub, []
        real = catchrecord.write

        def spy(console_id, pid, state, **kwargs):
            seen.append((state, pid, len(stub.sent("c"))))
            return real(console_id, pid, state, **kwargs)

        monkeypatch.setattr(catchrecord, "write", spy)
        await rig.g.client.launch(catch=True)
        assert seen and seen[0][0] == "stopped" and seen[0][2] == 0 and seen[0][1] == rig.g.client.catch_session.pid
        await anyio.sleep(0.05)
        assert stub.sent("c")


async def test_record_removed_on_clean_end(isolated_env, tmp_path) -> None:
    from tests.catch_support import catch_client

    async with catch_client(tmp_path) as rig:
        await rig.g.client.launch(catch=True)
        assert catchrecord.read("n1", tmp_path) is not None
        await rig.g.client.catch_session.end()
        assert catchrecord.read("n1", tmp_path) is None
