"""Every loss latches unless proven otherwise (KIT-PLAN R1.4 (c), S3, S4, S5)."""

from __future__ import annotations

import socket

import anyio
import pytest

from tests.catch_support import catch_rig, run_session
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.catch import set_keepalive
from threeds_mcp.server.results import Reason, Unknown

pytestmark = pytest.mark.anyio


async def _until_ended(rig) -> None:
    with anyio.fail_after(4):
        while rig.session.ended is None or rig.session.state != "ended":
            await anyio.sleep(0.02)
        while rig.session.stream is not None and rig.latches == [] and rig.session.ended.result == "":
            await anyio.sleep(0.02)


async def test_lost_while_stopped_latches(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:  # stopped at entry
        await rig.stub.drop_socket()
        await _until_ended(rig)
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST_STOPPED]
        assert "crash screen" in rig.latches[0][1] and rig.proofs == 0
        assert catchrecord.read("n1", tmp_path) is None and rig.session.disarm_owed


async def test_lost_while_running_counter_moves_fails(tmp_path) -> None:
    async with catch_rig(tmp_path, proof_text="") as rig:
        await run_session(rig)
        await rig.stub.drop_socket()
        await _until_ended(rig)
        assert rig.latches == [] and rig.proofs == 1 and rig.session.ended.result == "failed"
        assert catchrecord.read("n1", tmp_path) is None


async def test_lost_while_running_counter_frozen_latches(tmp_path) -> None:
    async with catch_rig(tmp_path, proof_text="g_frame did not advance") as rig:
        await run_session(rig)
        await rig.stub.drop_socket()
        await _until_ended(rig)
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST] and rig.session.ended.latched


async def test_loss_with_break_set_latches(tmp_path) -> None:
    async with catch_rig(tmp_path, proof_text="") as rig:  # the counter moves, still UNKNOWN with a Z set
        await run_session(rig)
        rig.session.any_z = True
        await rig.stub.drop_socket()
        await _until_ended(rig)
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST_STOPPED] and "breakpoints may still be" in rig.latches[0][1]


async def test_lost_twice_latches_once(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(rig.session.lost, "one")
            tasks.start_soon(rig.session.lost, "two")
        assert len(rig.latches) == 1


async def test_loss_while_tool_waits_returns_unknown(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.stall_m = True
        async with anyio.create_task_group() as tasks:

            async def tool() -> None:
                with pytest.raises(Unknown) as caught:
                    await rig.session._m(0x100000, 8)
                assert caught.value.reason == Reason.CATCH_LOST

            tasks.start_soon(tool)
            await anyio.sleep(0.2)
            await rig.stub.drop_socket()
        assert rig.session._lock.locked() is False


async def test_reader_error_is_loss_not_crash(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)

        async def boom(packet: bytes) -> None:
            raise ValueError("parser blew up")

        rig.session._sort = boom  # type: ignore[method-assign]
        await rig.stub.push_output("x")
        await _until_ended(rig)
        assert "reader error: ValueError" in rig.session.ended.why  # and the task group above was not cancelled


async def test_link_lost_event_ends_session(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        removed: list[int] = []
        rig.session.add_unhook(lambda: removed.append(1))
        rig.session.on_link_lost("link dropped")
        await _until_ended(rig)
        assert "link dropped" in rig.latches[0][1] and "may still be fine" in rig.latches[0][1]
        assert removed == [1]  # test_observers_removed_at_end


async def test_boot_count_change_ends_session(tmp_path) -> None:
    async with catch_rig(tmp_path, boot_count=4) as rig:
        rig.session.on_status(4)
        await anyio.sleep(0.1)
        assert rig.session.ended is None
        rig.session.on_status(5)
        await _until_ended(rig)
        assert "rebooted" in rig.session.ended.why


def test_keepalive_options_set() -> None:
    sock = socket.socket()
    try:
        set_keepalive(sock)
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 5
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3
    finally:
        sock.close()


async def test_old_stream_closes_before_the_resume_proof(tmp_path) -> None:
    """S7: Luma holds one debugger socket; the proof's fresh connection must not compete with the old one."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        order: list[str] = []
        real_close = rig.session.stream.aclose

        async def close() -> None:
            order.append("close")
            await real_close()

        async def proof() -> str:
            order.append("proof")
            return ""

        rig.session.stream.aclose = close  # type: ignore[method-assign]
        rig.session._proof = proof
        await rig.stub.drop_socket()
        await _until_ended(rig)
        assert order == ["close", "proof"]


async def test_latch_and_close_failures_do_not_escape_lost(tmp_path) -> None:
    """S8: an exception from the latch write or the stream close inside lost() must not reach the server's task group; a failed
    latch write keeps the catch record (the next start latches from it)."""
    async with catch_rig(tmp_path) as rig:  # stopped at entry: the loss latches
        async def bad_latch(reason, text) -> None:
            raise RuntimeError("guard blew up")

        async def bad_close() -> None:
            raise ValueError("close blew up")

        rig.session._latch = bad_latch
        rig.session.stream.aclose = bad_close  # type: ignore[method-assign]
        await rig.session.lost("test loss")  # must return, not raise
        assert rig.session.ended is not None and rig.session.ended.latched is False and rig.session.ended.result == "unknown"
        assert catchrecord.read("n1", tmp_path) is not None
        assert any("latch write failed" in r["text"] for r in rig.session.log.tail)
