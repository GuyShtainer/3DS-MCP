"""R2.2: what opens while stopped, and what stays closed."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import STACK_BASE, catch_rig, run_session
from threeds_mcp.server.results import Refused

pytestmark = pytest.mark.anyio


async def _stopped(rig) -> None:
    await run_session(rig)
    await rig.stub.push_fault(sp=STACK_BASE)
    with anyio.fail_after(3):
        while rig.session.stops_collected == 0:
            await anyio.sleep(0.02)


async def test_stack_read_16k_ok(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await _stopped(rig)
        assert len(await rig.session.read_stack(STACK_BASE, STACK_BASE, 0x4000)) == 0x4000


async def test_stack_read_past_16k_refused(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await _stopped(rig)
        with pytest.raises(Refused) as caught:
            await rig.session.read_stack(STACK_BASE, STACK_BASE, 0x4001)
        assert caught.value.reason.value == "catch_fence"
        with pytest.raises(Refused):
            await rig.session.read_stack(STACK_BASE, STACK_BASE - 4, 8)  # below sp


async def test_stack_read_outside_mapping_clamped(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await _stopped(rig)
        with pytest.raises(Refused):
            await rig.session.read_stack(STACK_BASE, STACK_BASE, 0x1000, mapping_end=STACK_BASE + 0x800)
        assert len(await rig.session.read_stack(STACK_BASE, STACK_BASE, 0x800, mapping_end=STACK_BASE + 0x800)) == 0x800


async def test_widened_read_while_running_refused(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        with pytest.raises(Refused) as caught:
            await rig.session.read_stack(STACK_BASE, STACK_BASE, 16)
        assert caught.value.reason.value == "catch_fence"


async def test_stack_read_without_a_memory_map_keeps_what_came(tmp_path) -> None:
    """S6: the pinned Luma has no ``qXfer:memory-map``, so the stack is read 16 KiB from sp; a read that runs past the mapping end gets
    a short reply (mem.c:166-187) and the bytes that came are kept, not lost."""
    async with catch_rig(tmp_path) as rig:
        rig.stub.short_reads = True
        rig.stub.memory[STACK_BASE] = (bytes(range(256)) * 6)[:1124]  # two full 512-byte chunks, then 100 bytes: the mapping ends there
        await _stopped(rig)
        data = await rig.session.read_stack(STACK_BASE, STACK_BASE, 0x4000)
        assert len(data) == 1124 and data[:4] == bytes([0, 1, 2, 3])


async def test_collect_keeps_the_stack_before_the_mapping_end(tmp_path) -> None:
    """S6 through ``collect``: the stack that came back is in the thread's entry, not an error."""
    import json

    async with catch_rig(tmp_path) as rig:
        rig.stub.short_reads = True
        rig.stub.memory[STACK_BASE] = bytes(range(256)) * 4 + b"\x07" * 100
        await _stopped(rig)
        saved = json.loads((tmp_path / "run" / "catch" / "stop-1.json").read_text())
        stack = saved["threads"][0]
        assert "error" not in stack and len(bytes.fromhex(stack["stack"])) == 1124
