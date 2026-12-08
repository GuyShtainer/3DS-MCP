"""One reader per session (KIT-PLAN R1.4 (f)): async packets between a request and its reply are sorted, not taken as it."""

from __future__ import annotations

import pytest

from tests.catch_support import catch_rig, run_session
from threeds_mcp.server.results import Failed

pytestmark = pytest.mark.anyio


async def test_output_before_the_reply_is_logged_not_taken(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.inject_before["m"] = [__import__("threeds_mcp.gdb.rsp", fromlist=["frame"]).frame(b"O" + b"hello".hex().encode())]
        data = await rig.session.read(0x100000, 8)
        assert data[:4] == (7).to_bytes(4, "little")
        assert any(r["text"] == "hello" and r["kind"] == "debug" for r in rig.session.log.tail)


async def test_output_between_interrupt_and_stop(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.stub.push_output("between")
        kind, _ = await rig.session.interrupt_and_wait()
        assert kind == "interrupt" and any(r["text"] == "between" for r in rig.session.log.tail)


async def test_hio_between_m_and_its_reply_is_deferred(tmp_path) -> None:
    from threeds_mcp.gdb.rsp import frame

    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.inject_before["m"] = [frame(b"Fwrite,1,100000,4")]
        assert len(await rig.session.read(0x100000, 8)) == 8
        import anyio

        await anyio.sleep(0.1)
        assert rig.stub.sent("F4")  # served after the read, with the exact byte count


async def test_stop_while_waiting_for_hex_is_handled_and_raised(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.crash_reply = b"T0bthread:p1.1;core:0;d:00002000;f:10000100;"  # a fault answers the next m
        with pytest.raises(Failed) as caught:  # K6-F: bytes went out, so FAILED (was REFUSED)
            await rig.session._m(0x100000, 8)
        assert caught.value.reason.value == "catch_stopped"
        assert rig.session.kind == "fault" and rig.session.state == "stopped"


async def test_s02_answer_clears_the_interrupt_mark(tmp_path) -> None:
    """S4: a \\x03 answered S02 (Luma debug.c:206-215, not continuing) is still its answer: the next svcBreak is not ours."""
    import anyio

    from threeds_mcp.gdb.rsp import frame

    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.interrupt_reply = b"S02"
        kind, _ = await rig.session.interrupt_and_wait()
        assert kind == "other" and rig.session._interrupt_sent is False
        pid = rig.stub.attached.pid
        await rig.stub._streams[-1].send(frame(b"T02thread:p%x.%x;" % (pid, pid)))
        await anyio.sleep(0.2)
        assert rig.session.kind == "svcbreak"


async def test_fault_during_a_read_is_not_resumed(tmp_path) -> None:
    """S5: a fault that answers the read's ``m`` leaves the app stopped; the read's ``finally`` must not send ``c``."""
    import anyio

    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        pid = rig.stub.attached.pid
        word = (0).to_bytes(4, "little").hex()
        regs = "".join(f"{i:x}:{word};" for i in range(13)) + f"d:{(0x200000).to_bytes(4, 'little').hex()};f:{word};"
        rig.stub.crash_reply = f"T0bthread:p{pid:x}.{pid:x};core:0;{regs}".encode()
        before = rig.stub.log.count("c")
        with pytest.raises(Failed):  # K6-F: the fault came after the m went out
            await rig.session.read(0x100000, 8)
        await anyio.sleep(0.2)
        assert rig.session.state == "stopped" and rig.session.kind == "fault"
        assert rig.stub.log.count("c") == before


async def test_process_exit_while_a_read_waits_is_failed_catch_stopped(tmp_path) -> None:
    """K6-G: a W reply to a sent m is FAILED catch_stopped (bytes went out), the catch ended as exited, never a latch."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.stub.crash_reply = b"W00"  # the process exits where the next m was answered
        with pytest.raises(Failed) as caught:
            await rig.session._m(0x100000, 8)
        assert caught.value.reason.value == "catch_stopped" and "while the request waited" in caught.value.text
        assert rig.session.ended is not None and rig.session.ended.why == "exited" and not rig.session.ended.latched
