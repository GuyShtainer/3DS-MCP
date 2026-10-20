"""Assemble a ``Console`` out of the fakes."""

from __future__ import annotations

from dataclasses import dataclass, field

from tests.fakes.clock import FakeClock
from tests.fakes.context import FakeContext
from tests.fakes.fence import FakeFence
from tests.fakes.files import FakeFiles
from tests.fakes.gdb import FakeGdb
from tests.fakes.guard import FakeGuard
from tests.fakes.manifests import FakeManifests
from tests.fakes.run import FakeRun
from tests.fakes.screens import FakeScreens
from threeds_mcp.calibration import Calibration
from threeds_mcp.server.facade import Console


@dataclass
class Rig:
    """The console and the fakes behind it, plus the direct-neutral log."""

    console: Console
    guard: FakeGuard
    gdb: FakeGdb
    files: FakeFiles
    screens: FakeScreens
    context: FakeContext
    clock: FakeClock
    fence: FakeFence
    manifests: FakeManifests
    run: FakeRun
    neutral_calls: list[int] = field(default_factory=list)


def make_rig(calibration: Calibration, *, fence_allow_all: bool = True) -> Rig:
    """Build a rig. ``neutral`` records a call and reports 3 packets."""
    clock = FakeClock()
    guard, gdb, files = FakeGuard(), FakeGdb(clock.mono()), FakeFiles()
    screens, context = FakeScreens(), FakeContext(clock.mono)
    fence, manifests, run = FakeFence(allow_all=fence_allow_all), FakeManifests(), FakeRun()
    calls: list[int] = []

    async def neutral() -> int:
        calls.append(3)
        return 3

    console = Console(guard=guard, gdb=gdb, files=files, screens=screens, context=context, clock=clock,
                      manifests=manifests, run=run, calibration=calibration, fence=fence, neutral=neutral)  # fmt: skip
    return Rig(console, guard, gdb, files, screens, context, clock, fence, manifests, run, calls)
