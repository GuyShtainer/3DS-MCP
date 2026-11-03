"""Lane G's tools through the real gate: flags, registration, result classes, the latch on a crash, the clock sample."""

import pytest

from tests.fakes.gdb import GdbRig, gdb_calibration, gdb_rig
from tests.server_helpers import Harness
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.tools import NTP_TO_UNIX_S, clock_offset_ms
from threeds_mcp.server.app import assemble
from threeds_mcp.server.facade import RunInfo
from threeds_mcp.server.gate import ServerIdentity

pytestmark = pytest.mark.anyio

ALL = ("gdb_attach", "gdb_kill", "gdb_launch_vrun")


def harness(g: GdbRig) -> Harness:
    registry, gate = assemble(
        g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
        extra_specs=build_gdb_tools(g.rig.console, g.client), directory=state_dir(),
    )  # fmt: skip
    return Harness(g.rig, registry, gate, registry.build_mcp())


async def test_tools_appear_only_with_their_flags(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=())) as g:
        names = harness(g).registry.names()
        assert "n3ds_processes" in names
        assert not {"n3ds_read", "n3ds_clock_refresh", "n3ds_kill", "n3ds_launch"} & set(names)
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=("gdb_attach",))) as g:
        names = harness(g).registry.names()
        assert {"n3ds_read", "n3ds_clock_refresh"} <= set(names) and not {"n3ds_kill", "n3ds_launch"} & set(names)
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=("gdb_kill",))) as g:
        assert "n3ds_kill" not in harness(g).registry.names()  # kill needs gdb_attach too (wiring)
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=ALL)) as g:
        assert {"n3ds_kill", "n3ds_launch"} <= set(harness(g).registry.names())


async def test_n3ds_processes_and_read_ok(isolated_env):
    async with gdb_rig(state_dir()) as g:
        h = harness(g)
        text = await h.text("n3ds_processes")
        assert text.startswith("OK") and "0MCPTEST" in text and "menu" in text
        read = await h.text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert read.startswith("OK") and "07000000d2040000" in read
        assert g.rig.guard.latch_calls == []


async def test_read_argument_rules_and_refusals_are_classed(isolated_env):
    async with gdb_rig(state_dir()) as g:
        h = harness(g)
        assert (await h.text("n3ds_read", target="0MCPTEST", length=4)).startswith("REFUSED bad_argument")  # neither
        assert (await h.text("n3ds_read", target="0MCPTEST", symbol="g_frame", addr=1, length=4)).startswith("REFUSED bad_argument")
        assert (await h.text("n3ds_read", target="menu", addr=0x100000, length=4)).startswith("REFUSED bad_argument")
        assert g.stub.sent("vAttach") == []


async def test_debugger_off_is_refused_by_the_gate_before_the_tool(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.rig.console.gdb._port = 1  # nothing listens there (and a connect to loopback:1 is refused)
        h = harness(g)
        text = await h.text("n3ds_processes")
        assert text.startswith("REFUSED debugger_off")


async def test_stalled_read_is_failed_with_the_halt_time_when_g_frame_then_advances(isolated_env):
    """Wiring rule: a halt-budget expiry is FAILED only when g_frame advances after the reconnect."""
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.3)) as g:
        g.stub.frame_ticks = True
        g.stub.stall_m_times = 1
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert text.startswith("FAILED deadline") and '"halt_s"' in text and "g_frame advancing" in text, text
        assert g.rig.guard.latch_calls == []


async def test_stalled_read_is_unknown_and_latches_when_g_frame_cannot_prove_the_resume(isolated_env):
    """Listed in osdata after the reconnect is not proof: a frame counter that cannot be read (every m stalls) latches."""
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.3)) as g:
        g.stub.stall_m = True
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert "UNKNOWN deadline" in text and "not proven running again" in text, text
        assert g.rig.guard.latch_calls


async def test_stalled_read_is_unknown_when_g_frame_is_frozen(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.3)) as g:
        g.stub.stall_m_times = 1  # frame_ticks off: the counter reads the same twice
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert "UNKNOWN deadline" in text and "did not advance" in text, text
        assert g.rig.guard.latch_calls


async def test_crash_while_attached_latches_the_gate(isolated_env, tmp_path):
    async with gdb_rig(state_dir()) as g:
        g.rig.run._current = RunInfo(str(tmp_path), "t", "2027-01-15T08:00:00Z")
        g.stub.crash_reply = b"S0b"
        h = harness(g)
        text = await h.text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert "UNKNOWN" in text and "stop reply" in text
        assert g.rig.guard.latch_calls, "the gate latched"
        assert list(tmp_path.glob("gdb-stop-reply-*.txt"))
        again = await h.text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert "LATCH SET" in again  # later calls are refused behind the latch
        assert g.stub.sent("vKill") == []


async def test_kill_and_launch_through_the_gate(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=ALL)) as g:
        h = harness(g)
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        assert (await h.text("n3ds_launch")).startswith("OK")
        assert (await h.text("n3ds_kill", target="0MCPTEST")).startswith("OK")
        assert len(g.stub.sent("vKill;")) == 1 and g.stub.sent("k") == []
        assert (await h.text("n3ds_kill", target="0MCPTEST")).startswith("REFUSED bad_argument")


def test_clock_offset_math_handles_32_bit_wrap():
    host = 1_800_000_000.0
    host_ms = (host + NTP_TO_UNIX_S) * 1000
    for offset in (0, 5000, -3000, 1_000_000):
        g_ms = int(host_ms + offset) & 0xFFFFFFFF
        assert clock_offset_ms(g_ms, host) == pytest.approx(offset, abs=1.0)


async def test_clock_refresh_feeds_the_clock_store(isolated_env):
    async with gdb_rig(state_dir()) as g:
        wall = g.rig.clock.wall()
        console_ms = int((wall + NTP_TO_UNIX_S) * 1000 + 5000) & 0xFFFFFFFF
        g.stub.memory[0x100000] = (9).to_bytes(4, "little") + console_ms.to_bytes(4, "little")
        text = await harness(g).text("n3ds_clock_refresh")
        assert text.startswith("OK")
        assert len(g.rig.clock.samples) == 1
        sample = g.rig.clock.samples[0]
        assert sample.source == "gdb" and sample.offset_ms == pytest.approx(5000, abs=1.0)
        assert sample.at_mono == g.rig.clock.mono()
        assert g.stub.sent("m100000,8") and g.stub.count("detach") == 1  # one 8-byte read, g_frame and g_ms together
