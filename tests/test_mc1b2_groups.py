"""MC-1b2 (MULTI-CONSOLE 2.4, 2.5 L2, 3.1; R2-S7, R2-N8, R2-N11, S2, S4): group files, the group form of run_start and run_end, the
derived group latch, the restart lifecycle and the pinned locks. Real gates over fake consoles; ids are made up."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.guard import FakeGuard
from tests.fakes.run import FakeRun
from threeds_mcp import config
from threeds_mcp.server import groupfiles
from threeds_mcp.server.app import assemble, rebuild_groups
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.releaserecord import ReleaseWatch, make_record, read_record, write_record
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, ok
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.latchfiles import read_entries

pytestmark = pytest.mark.anyio
T0 = time.time()


class OrderedRun(FakeRun):
    """A fake run store that notes whether the group file stood when each member's run opened, and the gid it was given."""

    def __init__(self, log: list, cid: str) -> None:
        super().__init__()
        self.log, self.cid = log, cid

    def start(self, label, *, owner="", gid=None):
        self.log.append(("start", self.cid, gid, groupfiles.get_group(gid) is not None if gid else None))
        return super().start(label)


class FileGuard(FakeGuard):
    """A guard that never takes the latch itself, so every latch lands in the console's pending record (what a down guard does)."""

    async def latch(self, console_id, reason, *, cls="other"):
        return False

    def latch_pending(self, console_id, reason, *, cls="other"):
        AsyncGuard().latch_pending(console_id, reason, cls=cls)


class Rig:
    def __init__(self, tmp_path: Path, ids=("n1", "n2", "n3")) -> None:
        self.log: list = []
        self.walls = {cid: [T0] for cid in ids}
        self.gates, self.rigs, self.watches = {}, {}, {}
        slots = []
        for cid in ids:
            rig = make_rig(loaded(tmp_path / cid, ""))
            rig.console.run = OrderedRun(self.log, cid)
            rig.console.guard = FileGuard()
            folder = None if cid == "n1" else config.console_state_dir(cid)
            registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), directory=folder, console_id=cid)
            watch = ReleaseWatch(cid, lambda gate=gate: gate.directory, None, wall=lambda cid=cid: self.walls[cid][0])
            wiring = SimpleNamespace(console=rig.console, release=watch)
            slots.append(ConsoleSlot(cid, wiring, registry, gate))
            self.gates[cid], self.rigs[cid], self.watches[cid] = gate, rig, watch
        self.d = Dispatcher(slots, configured=list(ids))
        self.start_spec = slots[0].registry.spec("n3ds_run_start")
        self.end_spec = slots[0].registry.spec("n3ds_run_end")

    async def start(self, consoles, label="g"):
        return await self.d.call(self.start_spec, {"label": label, "consoles": consoles}, None, "u1")

    async def end(self, verdict="FAIL", gid=None, console=None):
        kwargs = {"verdict": verdict, "note": ""}
        if gid:
            kwargs["gid"] = gid
        return await self.d.call(self.end_spec, kwargs, console, "u2")

    def files(self) -> list[str]:
        return [g.gid for g in groupfiles.list_groups()[0]]


@pytest.fixture
def rig(isolated_env, tmp_path):
    return Rig(tmp_path)


# ------------------------------------------------------------------------------------------------ the group form of run_start
async def test_a_group_start_writes_the_file_before_any_run_opens_and_pins_the_locks(rig):
    got = await rig.start(["n2", "n1"])
    assert got.cls is ResultClass.OK, got.text
    gid = got.data["gid"]
    assert [e[1] for e in rig.log] == ["n1", "n2"] and all(e[2] == gid and e[3] is True for e in rig.log)  # file first, id order
    group = groupfiles.get_group(gid)
    assert group.members == ("n1", "n2") and group.state == groupfiles.OPEN
    assert rig.gates["n1"].lock.held and rig.gates["n2"].lock.held and not rig.gates["n3"].lock.held
    released = rig.gates["n1"].release_lock()
    assert released.reason is Reason.GROUP_OPEN  # pinned: n3ds_release is refused while the group is open


async def test_a_latched_away_or_unknown_member_refuses_before_anything_is_written(rig):
    await rig.gates["n2"].latch_from_task("n2", Reason.INTERNAL, "boom")
    got = await rig.start(["n1", "n2"])
    assert got.reason is Reason.LATCH_SET and rig.files() == [] and rig.log == []
    write_record(rig.gates["n3"].directory, make_record(5, T0))
    got = await rig.start(["n1", "n3"])
    assert got.reason is Reason.RELEASED and rig.files() == [] and rig.log == []
    got = await rig.start(["n1", "n9"])
    assert got.reason is Reason.CONSOLE_UNKNOWN and rig.files() == []
    got = await rig.start(["n1"])
    assert got.reason is Reason.BAD_ARGUMENT


async def test_a_past_due_member_at_group_start_is_unknown_and_latched_at_once(rig):
    """S1: the member check's UNKNOWN latches that id now (not at its next call), and its release record is gone."""
    write_record(rig.gates["n3"].directory, make_record(5, T0))
    rig.walls["n3"][0] = T0 + 5 * 60 + 61
    got = await rig.start(["n1", "n3"])
    assert got.cls is ResultClass.UNKNOWN and rig.files() == [] and rig.log == []
    assert rig.gates["n3"].latch_reason() and "did not return" in rig.gates["n3"].latch_reason()
    assert rig.gates["n1"].latch_reason() is None
    assert read_record(rig.gates["n3"].directory) is None  # settled by the latch, so the record is deleted


async def test_the_locks_are_all_or_nothing_in_id_order(rig):
    other = MachineLock(rig.gates["n2"].directory)  # another holder of n2's lock
    assert other.acquire() is None
    got = await rig.start(["n1", "n2", "n3"])
    assert got.reason is Reason.LOCK_HELD and "n2" in got.text
    assert not rig.gates["n1"].lock.held and rig.files() == [] and rig.log == []  # n1's lock was given back, no file, no run
    other.release()


async def test_a_member_already_in_a_group_cannot_join_another(rig):
    first = await rig.start(["n1", "n2"])
    got = await rig.start(["n2", "n3"])
    assert first.cls is ResultClass.OK and got.reason in (Reason.GROUP_OPEN, Reason.BUSY, Reason.LOCK_HELD)
    assert rig.files() == [first.data["gid"]]


# ------------------------------------------------------------------------------------------------ L2: the derived latch
async def test_an_unknown_on_n2_latches_n2_and_its_group_and_not_n3(rig):
    got = await rig.start(["n1", "n2"])
    gid = got.data["gid"]
    await rig.gates["n2"].latch_from_task("n2", Reason.INTERNAL, "boom")
    assert "internal: boom" in rig.gates["n2"].latch_reason()
    assert f"group member n2 latched in group {gid}" in rig.gates["n1"].latch_reason()  # derived, whatever n1's own files say
    assert rig.gates["n3"].latch_reason() is None
    assert rig.gates["n1"].own_latch_reason() == rig.gates["n1"].latch_reason()  # n1's pending record holds the mirror
    mirrored = read_entries(config.state_dir() / "latch-pending.json") if (config.state_dir() / "latch-pending.json").exists() else []
    assert any(f"group member n2 latched in group {gid}" in e.text for e in mirrored)  # the mirror in n1's pending record


async def test_a_member_away_past_due_latches_its_group(rig):
    got = await rig.start(["n1", "n2"])
    write_record(rig.gates["n2"].directory, make_record(5, T0))
    rig.walls["n2"][0] = T0 + 5 * 60 + 61
    assert "away past due" in (rig.gates["n1"].latch_reason() or "")
    rig.walls["n2"][0] = T0 + 10
    assert rig.gates["n1"].latch_reason() is None  # away but not late: no latch
    assert got.cls is ResultClass.OK


async def test_an_unreadable_group_file_refuses_console_calls_on_every_id_and_stop_still_runs(rig):
    """S2: fail closed. A torn group file may be the group an id is in, so no id takes a press; stop still runs."""
    folder = groupfiles.groups_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "g1.json").write_text("{torn", encoding="utf-8")
    async def poke(session) -> ToolResult:
        return ok("pressed")

    spec = ToolSpec("n3ds_poke", poke, Kind.CONSOLE, "a console call", ToolBudget.of(1.0))
    for slot in rig.d.slots.values():
        slot.registry.add(spec)
    for cid in ("n1", "n2", "n3"):
        got = await rig.d.call(spec, {}, cid, "u-" + cid)
        assert got.reason is Reason.LATCH_SET and "g1.json" in (got.latch or ""), (cid, got.text)
    stop = rig.d.slots["n1"].registry.spec("n3ds_stop")
    assert (await rig.d.call(stop, {}, None, "u-stop")).cls is ResultClass.OK
    (folder / "g1.json").unlink()
    assert rig.gates["n2"].latch_reason() is None  # repaired: the latch goes with the file


async def test_an_unlistable_groups_folder_fails_closed_like_an_unreadable_file(rig):
    """N-R1 (MC-1 re-check): a groups/ folder that cannot be listed hides every group, so it latches every id."""
    folder = groupfiles.groups_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "g1.json").write_text("{torn", encoding="utf-8")
    folder.chmod(0)
    try:
        good, bad = groupfiles.list_groups()
        assert good == [] and bad, bad
        for cid in ("n1", "n2", "n3"):
            assert rig.gates[cid].latch_reason() is not None, cid
    finally:
        folder.chmod(0o700)
    (folder / "g1.json").unlink()
    assert groupfiles.list_groups() == ([], [])


async def test_the_derived_latch_needs_no_mirror_a_crash_between_member_writes_leaves_it_whole(rig):
    """S2: the group file is the source. A server killed after the file and before any mirror write still latches the group."""
    groupfiles.write_group(groupfiles.GroupFile("g-test-0001", ("n1", "n2", "n3"), T0, "dead-session"))
    await rig.gates["n2"].latch_from_task("n2", Reason.INTERNAL, "boom")
    # the mirror reached n1 only (the crash came before n3's): n3 still reads the latch from the group file
    assert "group member n2 latched in group g-test-0001" in rig.gates["n3"].latch_reason()
    assert "group member n2 latched in group g-test-0001" in rig.gates["n1"].latch_reason()
    assert not (rig.gates["n2"].directory / "latch-pending.json").exists() or "group member" not in (rig.gates["n2"].peek_latch() or "")


# ------------------------------------------------------------------------------------------------ the restart lifecycle
async def test_restart_marks_the_group_unproven_and_run_end_waits_for_the_member_to_return(rig):
    got = await rig.start(["n1", "n2"])
    gid = got.data["gid"]
    write_record(rig.gates["n2"].directory, make_record(5, T0))  # n2 went away on a release (agreed)
    assert rebuild_groups("another-session") == [gid]  # a restart: this session is not the one that opened it
    group = groupfiles.get_group(gid)
    assert group.state == groupfiles.UNPROVEN and group.note == "server restarted"
    assert rig.gates["n1"].pin() is not None and rig.gates["n2"].pin() is not None  # the pins stand from the files
    rig.walls["n2"][0] = T0 + 60  # not yet back, not yet due
    refused_end = await rig.end("UNPROVEN", gid)
    assert refused_end.reason is Reason.MEMBER_AWAY and groupfiles.get_group(gid) is not None
    assert (await rig.end("PASS", gid)).cls is ResultClass.REFUSED  # a restarted group is never PASS
    (rig.gates["n2"].directory / "release-pending.json").unlink()  # the console returned
    done = await rig.end("UNPROVEN", gid)
    assert done.cls is ResultClass.OK and groupfiles.get_group(gid) is None
    assert rig.gates["n1"].pin() is None and rig.gates["n2"].pin() is None  # the pins went with the file


async def test_a_restart_before_any_member_run_opened_still_closes_cleanly(rig):
    """S2: the file was written and the server died before every run opened; the next start marks it and run_end frees it."""
    groupfiles.write_group(groupfiles.GroupFile("g-test-0002", ("n1", "n2"), T0, "dead-session"))
    assert rebuild_groups("new-session") == ["g-test-0002"]
    done = await rig.end("FAIL")  # no gid: the only open group
    assert done.cls is ResultClass.OK and rig.files() == []


async def test_run_end_closes_every_member_and_deletes_the_file_last(rig):
    got = await rig.start(["n1", "n2"])
    gid = got.data["gid"]
    plain = await rig.end("FAIL", console="n1")
    assert plain.reason is Reason.GROUP_OPEN  # a member's own run_end does not close one member of a group
    done = await rig.end("PASS")
    assert done.cls is ResultClass.OK and set(done.data["consoles"]) == {"n1", "n2"}
    assert groupfiles.get_group(gid) is None and rig.rigs["n1"].console.run.current() is None


async def test_pass_is_refused_while_a_member_is_latched_and_nothing_ends(rig):
    got = await rig.start(["n1", "n2"])
    await rig.gates["n2"].latch_from_task("n2", Reason.INTERNAL, "boom")
    refused_end = await rig.end("PASS", got.data["gid"])
    assert refused_end.reason is Reason.LATCH_SET and rig.rigs["n1"].console.run.current() is not None
    assert (await rig.end("FAIL", got.data["gid"])).cls is ResultClass.OK


# ------------------------------------------------------------------------------------------------ pins
async def test_a_release_record_or_a_wireless_off_pins_the_lock(rig):
    gate = rig.gates["n3"]
    assert gate.pin() is None
    write_record(gate.directory, make_record(5, T0))
    assert gate.pin()[0] == "released" and gate.release_lock().reason is Reason.RELEASED
    (gate.directory / "release-pending.json").unlink()
    (gate.directory / "radio-off.json").write_text(json.dumps({"until": time.time() + 600, "written": time.time()}), encoding="utf-8")
    assert gate.pin() is not None


async def test_the_group_file_form_rejects_a_bad_file(isolated_env):
    folder = groupfiles.groups_dir()
    folder.mkdir(parents=True)
    (folder / "g-bad-0001.json").write_text(json.dumps({"gid": "other", "members": ["n1"]}), encoding="utf-8")
    good, bad = groupfiles.list_groups()
    assert good == [] and len(bad) == 1
