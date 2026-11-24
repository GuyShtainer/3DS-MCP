"""``GdbClient.launch(catch=...)``: the handover, its two failure sides, the refusal before the task group, a second launch
(KIT-PLAN K1 ``launch``, R1.4 (b), (d), (g), R1.13, S2)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.client import Attached
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio


async def test_catch_launch_hands_over_and_continues(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        proc = await rig.g.client.launch(catch=True)
        session = rig.g.client.catch_session
        assert session is not None and session.state == "running" and session.pid == proc.pid
        assert catchrecord.read("n1", tmp_path).state == "running"  # written before the handover, rewritten on the continue
        await anyio.sleep(0.05)
        stub = rig.g.stub
        order = [p for p in stub.log[stub.log.index(next(q for q in stub.log if q.startswith("vRun"))) :] if p.startswith(("vRun", "qXfer:osdata:read:processes", "Hg", "c"))]
        assert order[0].startswith("vRun") and order[-1] == "c" and any(p.startswith("Hg") for p in order)
        assert stub.sent("D") == [] and stub.attached is not None  # still attached
        assert rig.g.client._conn is None and "0mcptest" in rig.g.client._owned
        assert [e for e in rig.events if e == "process_changing"] == ["process_changing"]


async def test_launch_fails_before_handover_cleans_up(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        rig.g.stub.vrun_reply = b"E01"  # the last packet inside ``_halting`` fails
        with pytest.raises(Exception) as caught:
            await rig.g.client.launch(catch=True)
        assert "vRun refused" in str(caught.value)
        assert rig.g.client.catch_session is None and catchrecord.read("n1", tmp_path) is None and rig.latches == []


async def test_launch_fails_after_handover_is_session_loss(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        stub = rig.g.stub
        original = stub._answer

        async def drop_on_osdata(stream, payload, held):  # the socket goes right after vRun's entry stop
            if payload.startswith(b"qXfer:osdata:read:processes") and stub.attached is not None:
                await stub.drop_connections()
                return None, held
            return await original(stream, payload, held)

        stub._answer = drop_on_osdata  # type: ignore[method-assign]
        with pytest.raises(Unknown):
            await rig.g.client.launch(catch=True)
        session = rig.g.client.catch_session
        with anyio.fail_after(3):
            while not rig.latches:
                await anyio.sleep(0.02)
        assert session is not None and session.ended is not None and session.ended.latched
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST_STOPPED]  # lost while stopped at its entry
        assert catchrecord.read("n1", tmp_path) is None  # removed only after the latch was written


async def test_catch_before_spawn_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, spawn=False) as rig:
        with pytest.raises(Refused) as caught:
            await rig.g.client.launch(catch=True)
        assert caught.value.reason is Reason.CATCH_UNREADY
        assert rig.g.stub.connections == 0 and rig.events == []


async def test_record_write_failure_launches_uncaught(isolated_env, tmp_path, monkeypatch) -> None:
    async with catch_client(tmp_path) as rig:
        def boom(*args, **kwargs):
            raise catchrecord.CatchRecordError("no")

        monkeypatch.setattr(catchrecord, "write", boom)
        proc = await rig.g.client.launch(catch=True)
        assert proc.name == "0MCPTEST" and rig.g.client.catch_session is None
        assert rig.g.client.catch_note.startswith("catch off") and rig.g.stub.sent("D;")


async def test_uncaught_launch_is_unchanged(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        await rig.g.client.launch()
        stub = rig.g.stub
        assert stub.sent("vRun") and stub.sent("D;") and stub.attached is None and rig.g.client.catch_session is None


async def test_second_launch_ends_catch_cleanly(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub = rig.g.client, rig.g.stub
        await client.launch(catch=True)
        first = client.catch_session
        pid = first.pid
        rig.g.rig.manifests._by_name["other"] = Manifest("other", "0004000000000001", "otherapp", build_id_symbol="")
        stub.app_name = "otherapp"
        stub.log.clear()
        await client.launch("other")
        assert stub.sent(f"D;{pid:x}") and stub.log.index(f"D;{pid:x}") < min(i for i, p in enumerate(stub.log) if p.startswith("vRun"))
        assert first.ended is not None and first.ended.why == "another launch"
        assert any("catch ended: another launch" in row["text"] for row in first.log.tail)
        assert client.catch_session is first  # the last session of the run stays readable for n3ds_catch_log


async def test_launch_refused_while_stopped(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub = rig.g.client, rig.g.stub
        await client.launch(catch=True)
        await stub.push_fault()
        session = client.catch_session
        with anyio.fail_after(3):
            while session.state != "stopped" or session.stops_collected == 0:
                await anyio.sleep(0.02)
        rig.events.clear()
        stub.log.clear()
        with pytest.raises(Refused) as caught:
            await client.launch()
        assert caught.value.reason is Reason.CATCH_STOPPED and rig.events == [] and stub.log == []


async def test_session_ends_attached_first(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub = rig.g.client, rig.g.stub
        rig.g.rig.manifests._by_name["other"] = Manifest("other", "0004000000000001", "otherapp", build_id_symbol="")
        stub.app_name = "otherapp"
        await client.launch("other")  # an uncaught app is running
        pid = next(p.pid for p in stub.processes if p.name == "otherapp")
        conn = await client._ensure()
        await conn.transact(f"vAttach;{pid:x}", 2.0)  # left attached the way gdb_read_running leaves it
        conn.attached_pid = pid
        client._attached = Attached(pid, "otherapp")
        stub.app_name = "0MCPTEST"
        stub.log.clear()
        await client.launch(catch=True)
        assert stub.log.index(f"D;{pid:x}") < min(i for i, p in enumerate(stub.log) if p.startswith("vRun"))
        assert client._attached is None and client.catch_session.state == "running"


async def test_attached_refused_while_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        await rig.g.client.launch(catch=True)
        with pytest.raises(AssertionError):
            rig.g.client._set_attached(Attached(5, "x"))


async def test_refused_thread_select_ends_the_session(isolated_env, tmp_path) -> None:
    """S9: a bad ``Hg`` reply after the session exists is an exception; it goes through ``lose()`` (the app is stopped at its entry),
    not out of ``launch`` with a live reader and a stopped app nothing ends."""
    async with catch_client(tmp_path) as rig:
        rig.g.stub.hg_reply = b"E01"
        with pytest.raises(Unknown) as raised:  # N-K1-2: a lost handover is UNKNOWN catch_lost_stopped, not a plain GdbError
            await rig.g.client.launch(catch=True)
        assert raised.value.reason is Reason.CATCH_LOST_STOPPED
        session = rig.g.client.catch_session
        with anyio.fail_after(3):
            while not rig.latches:
                await anyio.sleep(0.02)
        assert session is not None and session.ended is not None and session.ended.latched
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST_STOPPED]
        assert catchrecord.read("n1", tmp_path) is None
