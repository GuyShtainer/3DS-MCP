"""F: ``ProfileStub`` (tests/fakes/profile_stub.py) behaves as the profiler's tests will rely on (B3 plan section 8, lane F).

Delays are real ``anyio`` sleeps of a tenth of a second or less, read on ``anyio.current_time``: the stub's own waits are
not on the client's injected clock.
"""

from __future__ import annotations

import anyio
import pytest

from tests.fakes.profile_stub import ProfileStub, ScriptedStop
from threeds_mcp.gdb.rsp import RspStream, parse_stop

pytestmark = pytest.mark.anyio

STOPS = (
    ScriptedStop("p2a.2a", pc=0x100100, sp=0x300000, lr=0x100200, fp=0x2FFFF0),
    ScriptedStop("p2a.2b", pc=0x100300, sp=0x310000),
    ScriptedStop("p2a.2c", pc=0x100500, sp=0x320000),
)


async def _connect(stub: ProfileStub) -> RspStream:
    stream = RspStream(await anyio.connect_tcp("127.0.0.1", stub.port))
    await stream.transact("qSupported:multiprocess+;swbreak+", 2.0)
    await stream.transact("vAttach;2a", 2.0)
    return stream


async def _halt(stream: RspStream) -> bytes:
    await stream.send_interrupt()
    reply = await stream.poll_packet(2.0)
    assert reply is not None
    return reply


async def test_replies_cycle_in_order() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    async with stub.serving():
        stream = await _connect(stub)
        stops = [parse_stop(await _halt(stream)) for _ in range(5)]
        await stream.aclose()
    assert [stop.thread for stop in stops] == ["p2a.2a", "p2a.2b", "p2a.2c", "p2a.2a", "p2a.2b"]
    assert [stop.signal for stop in stops] == [2] * 5


async def test_a_reply_with_registers_parses_with_parse_stop() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    async with stub.serving():
        stream = await _connect(stub)
        stop = parse_stop(await _halt(stream))
        await stream.aclose()
    assert stop.registers["pc"] == 0x100100 and stop.registers["sp"] == 0x300000
    assert stop.registers["lr"] == 0x100200 and stop.registers["r11"] == 0x2FFFF0 and stop.pid == 0x2A


async def test_the_fault_comes_at_sample_k() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    stub.fault_at = 2
    async with stub.serving():
        stream = await _connect(stub)
        stops = [parse_stop(await _halt(stream)) for _ in range(4)]
        await stream.aclose()
    assert [stop.signal for stop in stops] == [2, 2, 0x0B, 2]
    assert stops[2].thread == "p2a.2c" and stops[2].registers["pc"] == 0x100010  # the stop thread of sample 2, at the fault pc
    assert stub.count("fault") == 1


async def test_the_exit_comes_at_sample_k() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    stub.exit_at = 1
    async with stub.serving():
        stream = await _connect(stub)
        first = await _halt(stream)
        second = await _halt(stream)
        await stream.aclose()
    assert first.startswith(b"T02") and second == b"W00"
    assert parse_stop(second).signal == 0 and stub.count("exit") == 1


async def test_the_c_hold_holds_only_the_named_sample() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    stub.hold_c_at = 1
    async with stub.serving():
        stream = await _connect(stub)
        await _halt(stream)
        await stream.send_only("c", 2.0)
        await anyio.sleep(0.05)
        assert stub.count("continue") == 1 and stub.hold_c is None  # sample 0's c is not held
        await _halt(stream)
        await stream.send_only("c", 2.0)  # the ack is out, the run is not
        await anyio.sleep(0.1)
        assert stub.count("c_held") == 1 and stub.count("continue") == 1 and stub.hold_c is not None
        stub.hold_c.set()
        with anyio.fail_after(2):
            while stub.count("continue") < 2:
                await anyio.sleep(0.01)
        await stream.aclose()


async def test_slow_replies_take_their_time() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    stub.reply_delays = [0.2, 0.0]
    stub.read_delay_s = 0.15
    stub.set_stack(0x300000, bytes(range(16)))
    async with stub.serving():
        stream = await _connect(stub)
        started = anyio.current_time()
        await _halt(stream)
        slow_halt = anyio.current_time() - started
        started = anyio.current_time()
        await _halt(stream)
        fast_halt = anyio.current_time() - started
        started = anyio.current_time()
        data = await stream.transact("m300000,10", 2.0)
        slow_read = anyio.current_time() - started
        await stream.aclose()
    assert slow_halt >= 0.19 and fast_halt < 0.15 and slow_read >= 0.14
    assert data == bytes(range(16)).hex().encode() and stub.slept == [0.15]


async def test_the_trace_orders_sends_and_replies() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    stub.set_stack(0x300000, bytes(16))
    async with stub.serving():
        stream = await _connect(stub)
        mark = len(stub.trace)
        await _halt(stream)
        await stream.transact("m300000,10", 2.0)
        await stream.send_only("c", 2.0)
        await anyio.sleep(0.05)
        await stream.aclose()
    sent_after = [(way, head[:1] if way == "recv" else head[:3]) for way, head in stub.trace[mark:]]
    assert sent_after == [("recv", "\x03"), ("send", "T02"), ("recv", "m"), ("send", "000"), ("recv", "c")]


async def test_each_stop_thread_answers_g_with_its_own_registers() -> None:
    stub = ProfileStub()
    stub.set_script(*STOPS)
    async with stub.serving():
        stream = await _connect(stub)
        await stream.transact("Hgp2a.2b", 2.0)
        regs = await stream.transact("g", 2.0)
        await stream.aclose()
    assert regs == STOPS[1].g_reply() and int.from_bytes(bytes.fromhex(regs[120:128].decode()), "little") == 0x100300


async def test_without_a_script_the_base_answer_stands() -> None:
    stub = ProfileStub()
    async with stub.serving():
        stream = await _connect(stub)
        reply = await _halt(stream)
        await stream.aclose()
    assert reply.startswith(b"T02thread:p")
