"""The session owns the GDB connection (KIT-PLAN R1.4 (e), B1): one test per row of the table (13 rows, 15 sites). Each runs with
a live catch session, asserts the call refuses or routes as the row says, and that the session's socket is still open; the
``kill`` and ``launch`` rows also assert that no ``process_changing`` event fired (N3)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client
from threeds_mcp.gdb.client import _Crash, _Expired, _Halt
from threeds_mcp.gdb.rsp import RspError
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


async def caught_rig(rig, *, stopped: bool = False):
    """A launched, caught app: running, or stopped by a fault."""
    client, stub = rig.g.client, rig.g.stub
    stub.memory[0x100000] = bytes(range(64))
    await client.launch(catch=True)
    session = client.catch_session
    if stopped:
        await stub.push_fault()
        with anyio.fail_after(3):
            while session.state != "stopped" or session.stops_collected == 0:
                await anyio.sleep(0.02)
    rig.events.clear()
    rig.connections = client.connections
    return client, stub, session


def socket_open(rig, session) -> bool:
    sock = session.stream.raw_socket()
    return session.ended is None and sock is not None and sock.fileno() >= 0 and rig.g.client.connections == rig.connections


def other_manifest(rig) -> Manifest:
    manifest = Manifest("other", "0004000000000001", "otherapp", build_id_symbol="")
    rig.g.rig.manifests._by_name["other"] = manifest
    return manifest


@pytest.mark.parametrize(("stopped", "reason"), [(False, Reason.CATCH_LIVE), (True, Reason.CATCH_STOPPED)])
async def test_row_open_refused(isolated_env, tmp_path, stopped, reason) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig, stopped=stopped)
        with pytest.raises(Refused) as caught:
            await client._open()
        assert caught.value.reason is reason and socket_open(rig, session)
        with pytest.raises(Refused):
            await client._ensure()  # the third place: handing the socket out
        assert socket_open(rig, session)


async def test_row_list_routes_through_the_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        stub.log.clear()
        conn, found = await client._list()
        assert conn is session.stream and any(p.name == "0MCPTEST" for p in found)
        assert any(p.startswith("qXfer:osdata:read:processes") for p in stub.log) and socket_open(rig, session)


async def test_row_check_returns_the_cached_check(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        stub.log.clear()
        result = await client.check()
        assert result is client._check and result.ok and stub.log == [] and socket_open(rig, session)


async def test_row_processes_routes_through_the_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        found = await client.processes()
        assert any(p.name == "0MCPTEST" for p in found) and socket_open(rig, session)


async def test_row_read_checked_other_refused_itself_routed(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        other = other_manifest(rig)
        with pytest.raises(Refused) as caught:
            await client._read_checked(other, 0x100000, 4, None, 1.0)
        assert caught.value.reason is Reason.CATCH_LIVE and socket_open(rig, session)
        own = client.resolve_target("0MCPTEST")
        assert await client._read_checked(own, 0x100000, 4, None, 1.0) == bytes(range(4))
        assert session.ended is None and session.state == "running" and socket_open(rig, session)


async def test_row_detach_unconfirmed_refused(isolated_env, tmp_path) -> None:
    class Bad:
        pending = False
        attached_pid = None
        no_ack = False

        async def transact(self, payload, timeout):
            return b"E01"

    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        halt = _Halt(anyio.current_time(), possibly=True)
        with pytest.raises(Refused):
            await client._detach(Bad(), halt, 1.0)  # `D` not OK would drop the socket
        assert socket_open(rig, session)


async def test_row_release_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        with pytest.raises(Refused):
            await client._release(_Halt(anyio.current_time(), possibly=True))
        assert socket_open(rig, session)


async def test_row_fail_halted_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        with pytest.raises(Refused):
            await client._fail_halted(RspError("broken"), "0MCPTEST", _Halt(anyio.current_time(), possibly=True))
        assert socket_open(rig, session)


async def test_row_read_running_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        with pytest.raises(Refused):
            await client._read_running("0MCPTEST", 0x100000, 4, None)
        assert socket_open(rig, session)


async def test_row_after_expiry_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        with pytest.raises(Refused):
            await client._after_expiry("0MCPTEST", 1.0)
        with pytest.raises(Refused):
            await client._fail_halted(_Expired(), "0MCPTEST", _Halt(anyio.current_time()))
        assert socket_open(rig, session)


async def test_row_crashed_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        with pytest.raises(Refused):
            await client._crashed("0MCPTEST", b"T0b")
        with pytest.raises(Refused):
            await client._fail_halted(_Crash(b"T0b"), "0MCPTEST", _Halt(anyio.current_time()))
        assert socket_open(rig, session)


async def test_row_kill_other_refused_no_event_and_itself_ends_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)
        other_manifest(rig)
        client._owned.add("otherapp")
        with pytest.raises(Refused) as caught:
            await client.kill("other")
        assert caught.value.reason is Reason.CATCH_LIVE and rig.events == [] and socket_open(rig, session)
        assert stub.sent("vKill") == [] and stub.sent("D;") == []
        assert await client.kill("0MCPTEST") is True  # P itself: the session's own end
        assert session.ended is not None and rig.events == ["process_changing"]


async def test_row_launch_stopped_refused_no_event_running_ends_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig, stopped=True)
        stub.log.clear()
        with pytest.raises(Refused) as caught:
            await client.launch()
        assert caught.value.reason is Reason.CATCH_STOPPED and rig.events == [] and stub.log == [] and socket_open(rig, session)
    async with catch_client(tmp_path) as rig:
        client, stub, session = await caught_rig(rig)  # running: the launch ends it first, cleanly
        other_manifest(rig)
        stub.app_name = "otherapp"
        await client.launch("other")
        assert session.ended is not None and session.ended.why == "another launch" and rig.events == ["process_changing"]
