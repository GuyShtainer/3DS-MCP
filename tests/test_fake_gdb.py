"""The fake stub answers like the pinned Luma where K6's step-over depends on it (KIT-PLAN 2.K6 "Fakes", B1 of the as-built review)."""

from __future__ import annotations

import pytest

from tests.fakes.gdb import FakeRspStub
from threeds_mcp.gdb.rsp import RspStream

pytestmark = pytest.mark.anyio

BREAK = 0x100004


async def _stream(stub: FakeRspStub) -> RspStream:
    import anyio

    stream = RspStream(await anyio.connect_tcp("127.0.0.1", stub.port))
    await stream.transact("?", 2.0)
    await stream.transact("qSupported:multiprocess+;swbreak+;vContSupported+", 2.0)
    await stream.transact("!", 2.0)
    await stream.transact("vRun;3030;31", 2.0)
    return stream


async def test_fake_vcont_s_is_e01() -> None:
    """debug.c:272-273: the vCont handler answers EPERM to anything but c and C."""
    stub = FakeRspStub()
    async with stub.serving():
        stream = await _stream(stub)
        assert await stream.transact("vCont;s", 2.0) == b"E01"
        assert await stream.transact("s", 2.0) == b""  # not in the command table (server.c:290-314)
        await stream.aclose()


async def test_fake_vcont_query_is_luma() -> None:
    """verbose.c:56-59: ``vCont?`` answers ``vCont;c;C``, so a client sees there is no step."""
    stub = FakeRspStub()
    async with stub.serving():
        stream = await _stream(stub)
        assert await stream.transact("vCont?", 2.0) == b"vCont;c;C"
        await stream.aclose()


async def test_fake_c_on_set_break_rehits() -> None:
    """A ``c`` from a PC that holds a set Z0 runs the trap again at once; with the point cleared the app just runs."""
    stub = FakeRspStub()
    async with stub.serving():
        stream = await _stream(stub)
        assert await stream.transact(f"Z0,{BREAK:x},4", 2.0) == b"OK"
        stub.pc = BREAK
        reply = await stream.transact("c", 2.0)
        assert reply.startswith(b"T05") and b"swbreak" in reply and f"f:{BREAK.to_bytes(4, 'little').hex()};".encode() in reply
        assert await stream.transact(f"z0,{BREAK:x},4", 2.0) == b"OK"
        assert stub._continue(None) is None  # noqa: SLF001 - cleared: nothing to hit, the app runs on
        await stream.aclose()
