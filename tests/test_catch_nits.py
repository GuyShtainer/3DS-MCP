"""K1-A fix pass, the nits that live in ``CatchSession`` (N2 to N5, N8; mcp-301)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import anyio
import anyio.lowlevel
import pytest

from tests.catch_support import STACK_BASE, catch_rig, run_session

pytestmark = pytest.mark.anyio


async def _stopped_after_fault(rig) -> dict:
    await run_session(rig)
    await rig.stub.push_fault(0x0B, pc=0x100010, sp=STACK_BASE)
    with anyio.fail_after(3):
        while rig.session.state != "stopped" or rig.session.stops_collected == 0:
            await anyio.sleep(0.02)
    return json.loads((rig.directory / "run" / "catch" / "stop-1.json").read_text())


async def test_n3_other_stop_stays_stopped(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.stub.push_stop(b"T0athread:p1.1;core:0;")
        with anyio.fail_after(3):
            while rig.session.kind != "other":
                await anyio.sleep(0.02)
        assert rig.session.state == "stopped"


async def test_n4_other_threads_registers_reach_cpsr(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        rig.stub.thread_ids = ["p%x.%x", "p2a.7"]
        saved = await _stopped_after_fault(rig)
        other = next(t for t in saved["threads"] if t["id"] == "p2a.7")
        assert other["registers"]["cpsr"] == 0x60000010


async def test_n4_hg_goes_back_to_the_stopped_thread(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        rig.stub.thread_ids = ["p%x.%x", "p2a.7"]
        await _stopped_after_fault(rig)
        heads = rig.stub.sent("Hg")
        pid = rig.session.pid
        assert heads[-1] == f"Hgp{pid:x}.{pid:x}" and "Hgp2a.7" in heads


async def test_n4_thread_list_continues_with_qsthreadinfo(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        rig.stub.thread_pages = [b"mp2a.9,p2a.a"]
        saved = await _stopped_after_fault(rig)
        assert {t["id"] for t in saved["threads"]} >= {"p2a.9", "p2a.a"}
        assert rig.stub.sent("qsThreadInfo")


async def test_n5_lose_marks_ended_before_its_task_runs(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        later: list[object] = []
        rig.session.bind_spawn(lambda fn, *a: later.append((fn, a)))  # a spawn that never runs the task
        async with rig.session._lock:
            await rig.session.lose("test")
            assert rig.session.ended is not None and rig.session.state == "ended"
        assert len(later) == 1


async def test_n2_end_reads_the_d_reply_without_the_reader(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session._scope.cancel()  # the reader is gone, as in a shutdown after a signal
        await anyio.sleep(0.1)
        await rig.session.end(why="shutdown")
        assert rig.session.ended is not None and rig.session.ended.why == "shutdown" and not rig.latches


async def test_n8_status_observer_hops_from_a_worker_thread(tmp_path) -> None:
    async with catch_rig(tmp_path, boot_count=4) as rig:
        observe = rig.session.status_observer(anyio.lowlevel.current_token())
        await anyio.to_thread.run_sync(observe, SimpleNamespace(boot_count=5))
        with anyio.fail_after(3):
            while rig.session.ended is None:
                await anyio.sleep(0.02)
        assert "boot count" in rig.session.ended.why
