"""``GdbClient.attach(name, before)``: R1.9's two starts, the second (KIT-PLAN K1 ``attach``)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.client import GdbError
from threeds_mcp.gdb.rsp import is_stop_reply
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


def _running(rig):
    """Put the app in the stub's process list as a start action of the AI's would, return the pids before it."""
    from tests.fakes.gdb import StubProcess

    before = frozenset(p.pid for p in rig.g.stub.processes)
    rig.g.stub.processes.append(StubProcess(77, rig.g.stub.app_name))
    return before


async def test_attach_new_process_ok(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        before = _running(rig)
        proc = await rig.g.client.attach("0MCPTEST", before)
        session = rig.g.client.catch_session
        assert proc.pid == 77 and session is not None and session.state == "running" and session.pid == 77
        assert session.before == before
        assert catchrecord.read("n1", tmp_path).state == "running"
        log = rig.g.stub.log
        await anyio.sleep(0.05)
        assert "vAttach;4d" in log and rig.g.stub.sent("c") == ["c"]
        assert rig.g.stub.sent("D") == [] and rig.g.stub.attached is not None
        assert "0mcptest" in rig.g.client._owned and rig.g.client._conn is None


async def test_attach_preexisting_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        before = _running(rig) | {77}  # the pid was already there before the start action
        rig.g.stub.log.clear()
        with pytest.raises(Refused) as caught:
            await rig.g.client.attach("0MCPTEST", before)
        assert caught.value.reason is Reason.CATCH_ATTACH_OLD
        assert rig.g.stub.sent("vAttach") == [] and rig.g.client.catch_session is None


async def test_attach_other_run_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        _running(rig)
        with pytest.raises(Refused) as caught:
            await rig.g.client.attach("0MCPTEST", None)  # no start action recorded in this run
        assert caught.value.reason is Reason.CATCH_ATTACH_OLD and rig.g.stub.connections == 0


async def test_attach_denylisted_and_unknown_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        before = _running(rig)
        for name in ("fs", "SOMEAPP"):
            with pytest.raises(Refused) as caught:
                await rig.g.client.attach(name, before)
            assert caught.value.reason is Reason.BAD_ARGUMENT
        assert rig.g.stub.connections == 0


async def test_attach_before_spawn_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, spawn=False) as rig:
        with pytest.raises(Refused) as caught:
            await rig.g.client.attach("0MCPTEST", frozenset())
        assert caught.value.reason is Reason.CATCH_UNREADY


async def test_attached_refused_while_session_live(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        await rig.g.client.launch(catch=True)
        rig.g.rig.manifests._by_name["other"] = Manifest("other", "0", "otherapp", build_id_symbol="")
        with pytest.raises(Refused) as caught:
            await rig.g.client.attach("other", frozenset())
        assert caught.value.reason is Reason.CATCH_LIVE and rig.g.client.catch_session.ended is None


async def test_attach_refused_vattach_leaves_no_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        before = _running(rig)
        rig.g.stub.processes[-1].pid = 78
        original = rig.g.stub._answer

        async def refuse(stream, payload, held):
            if payload.startswith(b"vAttach"):
                return b"E01", held
            return await original(stream, payload, held)

        rig.g.stub._answer = refuse  # type: ignore[method-assign]
        with pytest.raises(GdbError):
            await rig.g.client.attach("0MCPTEST", before)
        assert rig.g.client.catch_session is None and catchrecord.read("n1", tmp_path) is None and rig.latches == []
