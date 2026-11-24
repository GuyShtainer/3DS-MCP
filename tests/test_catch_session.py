"""CatchSession: reads through the session, stops, ends, idle (KIT-PLAN R1.4 (a), (b), R1.6, R2.1)."""

from __future__ import annotations

import json

import anyio
import pytest

from tests.catch_support import STACK_BASE, catch_rig, run_session
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.catch import CatchLog
from threeds_mcp.server.results import Refused, Unknown

pytestmark = pytest.mark.anyio


async def test_entry_stop_allows_c_not_reads(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        assert rig.session.kind == "entry" and rig.session.state == "stopped"
        with pytest.raises(Refused) as caught:
            await rig.session.read_stack(STACK_BASE, STACK_BASE, 16)
        assert caught.value.reason.value == "catch_fence"
        await run_session(rig)
        assert rig.session.state == "running" and rig.stub.sent("c") == ["c"]


async def test_peek_goes_through_session(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        before = len(rig.stub.log)
        data = await rig.session.read(0x100000, 8)
        assert data[:4] == (7).to_bytes(4, "little")
        await anyio.sleep(0.05)
        assert rig.stub.received_heads[-3:] == ["\x03", "m10000", "c"]  # interrupt, read, continue
        assert not any(p.startswith(("vAttach", "D")) for p in rig.stub.log[before:])
        assert rig.session.state == "running"


async def test_fault_races_interrupt(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.interrupt_reply = b"T0bthread:p1.1;core:0;d:00002000;f:10000100;"  # the fault answers the \x03
        data = await rig.session.read(0x100000, 8)
        assert len(data) == 8
        assert rig.session.state == "stopped" and rig.session.kind == "fault"
        assert rig.stub.sent("c") == ["c"]  # only the launch's c: none after the raced read


async def test_fault_collects_and_stays_stopped(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.stub.push_fault(0x0B, pc=0x100010, sp=STACK_BASE)
        with anyio.fail_after(3):
            while rig.session.state != "stopped" or rig.session.stops_collected == 0:
                await anyio.sleep(0.02)
        assert rig.session.kind == "fault"
        stop_file = json.loads((tmp_path / "run" / "catch" / "stop-1.json").read_text())
        assert stop_file["kind"] == "fault" and stop_file["registers"]["pc"] == 0x100010
        assert catchrecord.read("n1", tmp_path).state == "stopped"
        with pytest.raises(Refused) as caught:
            await rig.session.end()
        assert caught.value.reason.value == "catch_stopped"


async def test_end_running_detaches_and_removes_record(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        assert await rig.session.end() == "detached"
        assert rig.stub.sent("D;") == [f"D;{rig.session.pid:x}"]
        assert catchrecord.read("n1", tmp_path) is None and rig.session.ended.why == "asked"


async def test_kill_while_stopped_uses_vkill(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.stub.push_fault()
        with anyio.fail_after(3):
            while rig.session.stops_collected == 0:
                await anyio.sleep(0.02)
        assert await rig.session.end(kill_if_stopped=True) == "killed"
        assert rig.stub.sent("vKill;") and catchrecord.read("n1", tmp_path) is None


async def test_idle_running_ends_stopped_stays(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        assert not await rig.session.idle_check(rig.session.last_used + 10, 1800)
        assert await rig.session.idle_check(rig.session.last_used + 1801, 1800)
        assert rig.session.ended.why == "idle 30 min" and rig.stub.sent("D;")
    async with catch_rig(tmp_path) as rig:  # stopped at entry: never ends itself
        assert not await rig.session.idle_check(rig.session.last_used + 99999, 1800)
        assert rig.session.ended is None


async def test_unconfirmed_d_latches(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.processes[-1].pid += 0  # the held pid stays; make `D;pid` mismatch by bending the session's pid
        rig.session.pid += 1
        with pytest.raises(Unknown):
            await rig.session.end()
        assert rig.latches and rig.latches[0][0].value == "catch_lost"


def test_log_caps(tmp_path) -> None:
    log = CatchLog(tmp_path / "log.jsonl")
    log.add("stdout", "x" * 2000)
    assert len(log.tail[-1]["text"]) == 512
    for i in range(2100):
        log.add("debug", str(i))
    assert len(log.tail) == 2000 and log.number == 2101
    assert [r["text"] for r in log.lines("debug", 3)] == ["2097", "2098", "2099"]
