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
