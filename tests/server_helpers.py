"""Shared harness for the server tests: a rig of fakes, the real gate and registry, test tools."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.types import CallToolResult

from tests.fakes.calibration import loaded
from tests.fakes.console import Rig, make_rig
from threeds_mcp.config import state_dir
from threeds_mcp.script import Step
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import ToolBudget, input_budget
from threeds_mcp.server.gate import Gate, GateSession, ServerIdentity
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.results import Reason, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

CALIBRATED = ""  # an empty-but-present calibration file: accepted, every default, every flag off
PRESS = [Step(("A",), 100)]


@dataclass
class Harness:
    rig: Rig
    registry: Registry
    gate: Gate
    mcp: MCPServer

    async def call(self, tool: str, **arguments: Any) -> CallToolResult:
        result = await self.mcp.call_tool(tool, arguments)
        assert isinstance(result, CallToolResult)
        return result

    async def text(self, tool: str, **arguments: Any) -> str:
        result = await self.call(tool, **arguments)
        return result.content[0].text  # type: ignore[union-attr]


async def n3ds_t_press(session: GateSession) -> ToolResult:
    """A press-like console tool: one play."""
    outcome = await session.play(PRESS)
    return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)


async def n3ds_t_rawpress(session: GateSession) -> ToolResult:
    """Sends straight through the guard, relying on the gate alone (no re-check of its own)."""
    outcome = await session.console.guard.play(PRESS)
    return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)


async def n3ds_t_macro(session: GateSession) -> ToolResult:
    """A macro-like console tool: two plays with a re-check between them."""
    first = await session.play(PRESS)
    if not first.ok:
        return failed(Reason.PLAY_FAILED, first.error)
    second = await session.play(PRESS)
    return ok("macro done") if second.ok else failed(Reason.PLAY_FAILED, second.error)


async def n3ds_t_read(session: GateSession) -> ToolResult:
    """A GDB-using console tool (gate step 7)."""
    return ok("read")


def console_specs(tight: ToolBudget | None = None) -> list[ToolSpec]:
    press_budget = tight or input_budget(100)
    return [
        ToolSpec("n3ds_t_press", n3ds_t_press, Kind.CONSOLE, "test press", press_budget, inert_ok=True),
        ToolSpec("n3ds_t_rawpress", n3ds_t_rawpress, Kind.CONSOLE, "test raw press", press_budget, inert_ok=True),
        ToolSpec("n3ds_t_macro", n3ds_t_macro, Kind.CONSOLE, "test macro", input_budget(200), inert_ok=True),
        ToolSpec("n3ds_t_read", n3ds_t_read, Kind.CONSOLE, "test read", ToolBudget.of(4.0), needs_gdb=True, inert_ok=True),
    ]


def build(*, calibration_body: str | None = CALIBRATED, specs: list[ToolSpec] | None = None,
          fence_allow_all: bool = True, directory: Path | None = None) -> Harness:  # fmt: skip
    """A harness in the test's isolated state dir. ``calibration_body=None`` = no file = inert."""
    where = directory or state_dir()
    calibration = loaded(where, calibration_body)
    rig = make_rig(calibration, fence_allow_all=fence_allow_all)
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                              extra_specs=specs if specs is not None else console_specs(), directory=where)  # fmt: skip
    return Harness(rig, registry, gate, registry.build_mcp())
