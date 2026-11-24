"""A waiter's reply kind is checked (N-K1-3); an F request is served after a read's ``finally`` (N-K1-4)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_rig, run_session
from tests.fakes.gdb import frame
from threeds_mcp.gdb.catch import reply_fits

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("expect, packet, fits", [
    ("ok", b"OK", True), ("ok", b"E01", True), ("ok", b"00ff", False), ("ok", b"T05thread:p1.1;", False),
    ("hex", b"00ff10", True), ("hex", b"", True), ("hex", b"0ff", False), ("hex", b"OK", False), ("hex", b"E01", True),
    ("xfer", b"mabc", True), ("xfer", b"l", True), ("xfer", b"OK", False), ("xfer", b"", True), ("ok", b"", True), ("any", b"zz", True), ("stop", b"T05", True),
])  # fmt: skip
def test_reply_fits(expect: str, packet: bytes, fits: bool) -> None:
    assert reply_fits(expect, packet) is fits


async def test_wrong_kind_reply_is_a_loss(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:  # stopped at entry: the read goes out as ``m`` and the stub answers an odd-length hex run
        rig.stub.inject_before["m"] = []
        original = rig.stub._answer

        async def odd(stream, payload, held):
            if payload.startswith(b"m"):
                return b"abc", held  # odd length: not hex bytes
            return await original(stream, payload, held)

        rig.stub._answer = odd  # type: ignore[method-assign]
        with pytest.raises(Exception):
            await rig.session.read(0x200000, 4)
        with anyio.fail_after(3):
            while rig.session.ended is None:
                await anyio.sleep(0.02)
        assert rig.session.ended.why.startswith("lost")


async def test_deferred_f_reply_goes_out_after_the_reads_continue(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        rig.stub.memory[0x300000] = b"hello"
        rig.stub.memory[0x200000] = bytes(8)
        await run_session(rig)
        rig.stub.inject_before["m"] = [frame(b"Fwrite,1,300000,5")]  # an HIO request arrives while the read waits for its reply
        data = await rig.session.read(0x200000, 4)
        await anyio.sleep(0.2)
        assert data == bytes(4)
        log = rig.stub.log
        mark = max(i for i, p in enumerate(log) if p.startswith("m2"))
        after = log[mark + 1 :]
        assert "c" in after and after.index("c") < after.index("F5"), after


async def test_f_request_between_a_reads_last_reply_and_its_finally_is_deferred(tmp_path) -> None:
    """N1: with the app held halted (``_hold_deferred``) and no waiter, an F request is queued, not served."""
    async with catch_rig(tmp_path) as rig:
        rig.stub.memory[0x300000] = b"hello"
        await run_session(rig)
        session = rig.session
        session._hold_deferred = True  # noqa: SLF001 - what a read sets while the app is halted
        await session._sort(b"Fwrite,1,300000,5")  # noqa: SLF001
        assert session._deferred == [b"Fwrite,1,300000,5"]  # noqa: SLF001
        assert "F5" not in rig.stub.log
