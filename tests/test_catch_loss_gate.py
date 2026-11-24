"""B1: the loss of a catch session through the real gate: ``latch_set`` refusals, then OK after the clear (KIT-PLAN R1.4 (c), R1.13)."""

from __future__ import annotations

import dataclasses

import anyio
import pytest

from tests.catch_support import catch_client
from tests.fakes.gdb import GdbRig
from tests.server_helpers import Harness
from tests.test_catch_tools import Hooks
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity

pytestmark = pytest.mark.anyio


def gated(g: GdbRig, link: Hooks, state_dir) -> tuple[Harness, LaunchArming]:
    arming = LaunchArming(g.client, link.hooks())
    registry, gate = assemble(g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), directory=state_dir,
                              extra_specs=build_gdb_tools(g.rig.console, g.client, link_hooks=link.hooks(), arming=arming))  # fmt: skip
    deps = g.client._catch_deps  # noqa: SLF001 - what the wiring does: the durable latch goes through the gate
    g.client.configure_catch(dataclasses.replace(deps, latch=lambda cid, reason, text: gate.latch_from_task(cid, reason, text),
                                                 mark_owed=arming.mark_owed, armed_bits=arming.bits))  # fmt: skip
    return Harness(g.rig, registry, gate, registry.build_mcp()), arming


async def test_loss_latches_then_both_tools_answer_ok_after_the_clear(isolated_env, tmp_path) -> None:
    from threeds_mcp.config import state_dir

    async with catch_client(tmp_path) as rig:
        link = Hooks()
        h, arming = gated(rig.g, link, state_dir())
        launched = await h.text("n3ds_launch", target="0MCPTEST", catch=True)
        assert launched.startswith("OK"), launched
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        await rig.g.stub.drop_socket()
        with anyio.fail_after(4):
            while rig.g.client.catch_session.ended is None or not rig.g.client.catch_session.ended.result:
                await anyio.sleep(0.02)
        guard = rig.g.rig.guard
        assert guard.latch_reason is not None and "catch_lost" in guard.latch_reason  # the loss wrote the latch
        for tool in ("n3ds_catch_log", "n3ds_catch_end"):
            assert "REFUSED latch_set" in await h.text(tool)  # the gate holds the tools
        assert link.disarms == 0
        guard.latch_reason = None  # a human clears it
        log = await h.text("n3ds_catch_log")
        assert log.startswith("OK") and "the catch was lost" in log
        assert guard.latch_reason is None  # a read never sets the cleared latch again
        end = await h.text("n3ds_catch_end")
        assert end.startswith("OK") and "had already ended" in end
        assert guard.latch_reason is None and link.disarms == 1  # exactly one DISARM
