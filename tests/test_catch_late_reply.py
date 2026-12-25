"""A request that ended without its reply (a stop came first, or its caller was cancelled) still has that reply on the way.

Luma answers every request in order from its server thread and sends stops from its monitor thread, both under the context's lock
(gdb/server.c GDB_DoPacket, gdb/monitor.c GDB_RunMonitor), so "stop, then the reply" is a legal order. The late reply must never be
taken as the answer to the next question: a wrong pair of ``m`` replies would be wrong bytes with no error.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import pytest

from tests.catch_support import STACK_BASE, Rig, catch_rig, run_session
from tests.fakes.gdb import frame
from tests.h1_support import fault_reply
from threeds_mcp.server.results import Failed, Unknown

pytestmark = pytest.mark.anyio

FIRST, SECOND, HIO_TEXT = 0x100000, STACK_BASE, 0x300000
SECOND_BYTES = bytes(range(4))  # the rig's stack pattern; the first address holds 07 00 00 00


def hold_first_m(rig: Rig, stop: bytes | None = None, second_stop: bytes | None = None) -> None:
    """The stub sends ``stop`` when it takes the first ``m``, and only after the client's next packet ``second_stop`` and the reply."""
    original = rig.stub._answer  # noqa: SLF001
    waiting = [True]

    async def answer(stream: Any, payload: bytes, held: Any) -> Any:
        reply = await original(stream, payload, held)
        if waiting[0] and payload.startswith(b"m"):
            waiting[0] = False
            already_sent = len(rig.session.sent)
            if stop is not None:
                await stream.send(frame(stop))
            while len(rig.session.sent) == already_sent:
                await anyio.sleep(0.001)
            if second_stop is not None:
                await stream.send(frame(second_stop))
        return reply

    rig.stub._answer = answer  # noqa: SLF001


async def no_collect(kind: str, stop: Any, serial: int) -> None:
    """The background read of a stop, left out: the test's own request is then the next one."""


async def cancel_once_sent(rig: Rig, call: Callable[[], Awaitable[Any]]) -> None:
    """Run ``call`` and cancel it when its packet is out and its reply is not here."""
    before = len(rig.session.sent)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call)
        with anyio.fail_after(3):
            while len(rig.session.sent) == before or not rig.stub.sent("m"):
                await anyio.sleep(0.001)
        tasks.cancel_scope.cancel()


async def test_a_reply_after_the_stop_is_not_the_next_reads_data(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.collect = no_collect  # type: ignore[method-assign]
        hold_first_m(rig, fault_reply(rig.session.pid))
        with pytest.raises(Failed):
            await rig.session.read_running(FIRST, 4)
        assert await rig.session.read(SECOND, 4) == SECOND_BYTES
        assert rig.session.kind == "fault" and rig.session.ended is None


async def test_a_second_stop_ends_the_next_read_too_and_both_replies_are_dropped(tmp_path) -> None:
    """A fault that races our ``\\x03`` is followed by Luma's ``S02`` (gdb/debug.c, Break): it ends the next request the same way."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.collect = no_collect  # type: ignore[method-assign]
        hold_first_m(rig, fault_reply(rig.session.pid), b"S02")
        with pytest.raises(Failed):
            await rig.session.read_running(FIRST, 4)
        with pytest.raises(Failed):
            await rig.session.read(FIRST, 4)
        assert await rig.session.read(SECOND, 4) == SECOND_BYTES


async def test_the_reply_of_a_cancelled_read_is_not_the_next_reads_data(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:  # stopped at the entry stop: no \x03 and no c between the two reads
        hold_first_m(rig)
        await cancel_once_sent(rig, lambda: rig.session.read(FIRST, 4))
        assert await rig.session.read(SECOND, 4) == SECOND_BYTES


async def test_the_reply_of_a_cancelled_read_is_not_the_stop_our_interrupt_waits_for(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        hold_first_m(rig)
        await cancel_once_sent(rig, lambda: rig.session.read_running(FIRST, 4))
        assert await rig.session.read(SECOND, 4) == SECOND_BYTES
        assert rig.session.state == "running" and rig.session.sent[-1] == "c"


async def test_the_reply_of_a_cancelled_read_is_not_the_apps_printed_text(tmp_path) -> None:
    """The reader itself asks for the text of an F request; the late reply comes first there too."""
    async with catch_rig(tmp_path) as rig:
        rig.stub.memory[HIO_TEXT] = b"hello"
        await run_session(rig)
        hold_first_m(rig)
        await cancel_once_sent(rig, lambda: rig.session.read_running(FIRST, 5))
        await rig.stub.push_hio("write", "1", f"{HIO_TEXT:x}", "5")
        with anyio.fail_after(3):
            while not rig.stub.sent("F"):
                await anyio.sleep(0.01)
        assert [r["text"] for r in rig.session.log.tail if r["kind"] == "stdout"] == ["hello"]


async def test_a_late_reply_that_never_comes_ends_unknown_never_as_data(tmp_path) -> None:
    """A stub that sends the stop INSTEAD of the reply (Luma does not): the next reply is dropped, so its request is a loss."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.collect = no_collect  # type: ignore[method-assign]
        rig.stub.crash_reply = fault_reply(rig.session.pid)
        with pytest.raises(Failed):
            await rig.session.read_running(FIRST, 4)
        with pytest.raises(Unknown):
            await rig.session.read(SECOND, 4)
        assert rig.session.ended is not None and rig.session.ended.why.startswith("lost")
