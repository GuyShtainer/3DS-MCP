"""The real server the stress runner builds in process (MULTI-CONSOLE 4.2): the same slots, registry, dispatcher and gates as ``serve``, with the
runner's fence and its own guard connection (hello), and no stdio. Not run by any test: the tests drive ``entry.run_stress`` with fakes."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from typing import Any

from threeds_mcp import consoles
from threeds_mcp.config import ONE_CONSOLE_ID, using_console
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.results import ToolResult
from threeds_mcp.stress.entry import Server, StressOptions, default_sample, forget_journal, quit_flag, run_stress
from threeds_mcp.stress.fence import RunnerFence
from threeds_mcp.stress.runner import Schedule

LOG = logging.getLogger("threeds_mcp.stress")


async def build_real_server(fence: RunnerFence) -> Server:
    """Build the slots like ``_serve_async`` (audit, calibration, route detection, the L5 and group rebuilds) with ``fence``; hello is separate."""
    from threeds_mcp.server.app import (  # noqa: PLC0415 - app pulls in the SDK
        DirectNeutralSender, _prepare_slot, bare_neutral_for, direct_neutral, judge_release_at_start, new_identity, rebuild_groups,
    )
    from threeds_mcp.server.slots import build_slots  # noqa: PLC0415

    guard = AsyncGuard()
    audit = consoles.audit()
    for problem in audit.problems:
        LOG.warning("console set: %s", problem.text)
    identity = new_identity()
    dispatcher = build_slots(guard, neutral_factory=lambda cid: direct_neutral if cid == ONE_CONSOLE_ID else DirectNeutralSender(),
                             neutral_for=bare_neutral_for, identity=identity, audit=audit, fence=fence)  # fmt: skip
    dispatcher.rebuilding = True
    for slot in dispatcher.slots.values():
        with using_console(slot.console_id):
            await _prepare_slot(slot)
    for slot in dispatcher.slots.values():
        await judge_release_at_start(slot)
    rebuild_groups(dispatcher.group_runs.session)
    dispatcher.rebuilding = False
    primary = dispatcher.primary

    async def call(console_id: str, tool: str, args: Mapping[str, Any]) -> ToolResult:
        spec = primary.registry.spec(tool)
        if spec is None:
            raise KeyError(f"{tool} is not built")
        from threeds_mcp.server.spec import Kind  # noqa: PLC0415

        if spec.kind is not Kind.LOCAL:
            fence.arm(tool, args)  # the first await inside dispatcher.call is the fence's consume: arm and consume cannot interleave with another call
        return await dispatcher.call(spec, dict(args), console_id, None)

    async def bound() -> bool:
        status = await guard.status()
        return status.reachable and status.bound and status.lease_s is not None and status.lease_s > 0  # no lease: fail closed

    async def hello() -> bool:
        return await guard.hello(pid=identity.pid, name="3ds-mcp stress", code=identity.code)

    async def close() -> None:
        await guard.aclose()
        for slot in dispatcher.slots.values():
            slot.gate.lock.release()
            closer = getattr(slot.wiring.console.files, "close", None)
            if closer is not None:
                closer()

    return Server(call=call, guard_hello=hello, guard_bound=bound, console_ids=list(dispatcher.slots), close=close)


def main_forget_journal() -> int:
    """``stress --forget-journal``: the TTY-confirmed way to empty the put journal (cli.py passes the flag here)."""
    from threeds_mcp.config import state_dir  # noqa: PLC0415
    from threeds_mcp.recipes.emu_tool import process_busy  # noqa: PLC0415

    return forget_journal(state_dir(), also_busy=process_busy)


def main_stress(folder: str, max_steps: int, step_s: float | None) -> int:
    """The CLI's body: real readers, real server, the terminal."""
    from threeds_mcp.config import state_dir  # noqa: PLC0415
    from threeds_mcp.recipes.emu_tool import process_busy  # noqa: PLC0415

    options = StressOptions(folder=folder, max_steps=max_steps, schedule=Schedule(step_s=step_s) if step_s else Schedule())
    return run_stress(state=state_dir(), options=options, build_server=build_real_server, sample=default_sample(other_heavy=process_busy),
                      also_busy=process_busy, out=sys.stdout, quit_pressed=quit_flag())
