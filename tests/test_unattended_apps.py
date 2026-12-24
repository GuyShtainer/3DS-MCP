"""Every app tool asks the policy, under a keeper (brief UN-FB2; UN-REVIEW-B B-3, B-7, B-12, B-13).

Each test names the change that must turn it red. Every id, path and address here is made up.
"""

from __future__ import annotations

import inspect

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.server_helpers import CALIBRATED, Harness
from tests.test_tool_groups import wired
from tests.test_unattended_gate import keeper_guard
from tests.test_unattended_switches import MANIFESTS, FakeArm, Loader, policy
from threeds_mcp.config import state_dir
from threeds_mcp.input.tools import play_budget
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import GateSession, ServerIdentity
from threeds_mcp.server.results import ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.toolswitch import APP_TOOLS, SwitchBoard

pytestmark = pytest.mark.anyio
PROBES_THAT_WRITE = ("n3ds_probe_record", "n3ds_probe_record_get", "n3ds_probe_ring")
# Written out, not read from ``APP_TOOLS``: a name taken out of the set must leave its row behind.
EVERY_APP_TOOL = (
    "n3ds_launch", "n3ds_restart", "n3ds_home_and_back", "n3ds_hold", "n3ds_catch_attach", "n3ds_audio_capture",
    "n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log", "n3ds_probe_frame", "n3ds_probe_mem", "n3ds_probe_hush",
    "n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", *PROBES_THAT_WRITE,
)  # fmt: skip
# Tools with an ``app`` argument that do not ask for a listed app, each with its reason.
_DEBUGGER = "behind debugger_own at gate check 7; whether it also asks for a listed app is decided later"
NOT_APP_TOOLS = {f"n3ds_{name}": _DEBUGGER for name in (
    "kill break continue step_over_break watchpoint var regs read peek threads backtrace memmap hang_check catch_end "
    "catch_log clock_refresh wait_for_global wait_value").split()}  # fmt: skip
NOT_APP_TOOLS |= {f"n3ds_{name}": "under a keeper always a person" for name in ("3dsx_run", "mod_run", "plugin_run", "reset_to")}
NOT_APP_TOOLS |= {
    "n3ds_explore": "opens its app only by launch and catch steps, and each of those asks",
    "n3ds_save_copy": "opens nothing: it reads the app's save files under files_own",
    "n3ds_title_install": "the install policy itself compares the app and the CIA's title id with the policy's",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Bench:
    """The real gate and a real ``SwitchBoard``; the one tool carries a real name and a body of our own."""

    def __init__(self, tool: str, board: SwitchBoard) -> None:
        self.tool, self.ran = tool, []

        async def body(session: GateSession, app: str = "") -> ToolResult:
            self.ran.append(app)
            return ok("ran")

        spec = ToolSpec(tool, body, Kind.CONSOLE, f"test {tool}", play_budget([100]))
        directory = state_dir() / "n1"
        directory.mkdir(parents=True, exist_ok=True)
        rig = make_rig(loaded(directory, CALIBRATED), fence_allow_all=True)
        rig.console.guard = rig.guard = keeper_guard()
        registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=[spec],
                                  directory=directory, console_id="n1")  # fmt: skip
        gate.switches, self.arm = board, FakeArm()
        gate.arm_link = self.arm
        self.harness = Harness(rig, registry, gate, registry.build_mcp())

    async def text(self, app: str) -> str:
        return await self.harness.text(self.tool, app=app)

    def untouched(self) -> bool:
        return not (self.ran or self.harness.rig.guard.plays or self.arm.arms or self.arm.setting_reads or self.arm.config_reads)


def board(value: pol.Policy | None = None) -> SwitchBoard:
    """A board over the example policy, which lists ``fake-app`` only; both manifests are accepted."""
    return SwitchBoard(Loader(value or policy()), lambda: MANIFESTS)


@pytest.mark.parametrize("tool", EVERY_APP_TOOL)
async def test_an_app_the_policy_does_not_list_is_refused(isolated_env, tool):
    """Red when that name is taken out of ``APP_TOOLS``."""
    bench = Bench(tool, board())
    reply = await bench.text("other-app")
    assert reply.startswith("REFUSED needs_human") and "not in the policy" in reply, reply
    assert bench.untouched()


def test_no_tool_that_takes_an_app_is_forgotten(isolated_env):
    """Red when a probe tool is left out of ``APP_TOOLS``, or a new tool with ``app`` is in neither list."""
    specs = wired()._specs  # noqa: SLF001
    takes_app = {name for name, spec in specs.items() if "app" in inspect.signature(spec.fn).parameters and spec.kind is Kind.CONSOLE}
    probes = {name for name in takes_app if name.startswith("n3ds_probe_")}
    assert probes and probes <= APP_TOOLS, sorted(probes - APP_TOOLS)
    assert sorted(takes_app - APP_TOOLS - set(NOT_APP_TOOLS)) == []
    assert sorted(set(EVERY_APP_TOOL) ^ APP_TOOLS) == []


@pytest.mark.parametrize("tool", PROBES_THAT_WRITE)
async def test_a_probe_tool_that_writes_to_the_card_needs_files_own(isolated_env, tool):
    """Red when the tool stays ``covered``."""
    bench = Bench(tool, board(policy(files_own=False)))
    reply = await bench.text("fake-app")
    assert reply.startswith("REFUSED switched_off") and "files_own" in reply, reply
    assert bench.untouched()
