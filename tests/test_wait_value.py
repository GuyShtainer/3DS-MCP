"""AT3 (mcp-353), test T11: ``n3ds_wait_value`` waits for a declared variable of a manifest app without a crash catch.
Real client and socket-level fake stub; a fake clock and sleep give the poll gaps."""

from __future__ import annotations

import pytest

from tests.fakes.gdb import gdb_rig
from tests.server_helpers import Harness
from tests.test_appprobe_memory import HELLO, setup
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.client import ReadStamp
from threeds_mcp.gdb.waitvalue import build_wait_value_tool
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


class Time:
    """A fake clock whose ``sleep`` advances it and records each gap."""

    def __init__(self) -> None:
        self.now, self.sleeps = 0.0, []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.now += seconds


def wait_harness(g, time: Time, hush_check=lambda manifest: None) -> Harness:
    spec = build_wait_value_tool(g.client, g.rig.console.calibration, hush_check=hush_check, clock=time.clock, sleep=time.sleep)
    registry, gate = assemble(g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=spec, directory=state_dir())
    return Harness(g.rig, registry, gate, registry.build_mcp())


def script(g, symbol: str, values: list[int], *, halt_s: float = 0.0, size: int = 4, signed: bool = False):
    """Make read ``n`` of ``symbol`` see ``values[n]`` (the last one repeats); stamp each read with ``halt_s``."""
    real, reads = g.client.read_symbol_span, {"n": 0}

    async def read(target, name, offset, length, *, boot=None):  # noqa: ANN001
        value = values[min(reads["n"], len(values) - 1)]
        reads["n"] += 1
        word = value.to_bytes(size, "little", signed=signed)
        g.stub.memory[0x100000] = word + g.stub.memory[0x100000][4:] if symbol == "g_frame" else g.stub.memory[0x100000][:4] + word
        raw = await real(target, name, offset, length, boot=boot)
        g.client.last_read = ReadStamp(0.0, 0.0, True, halt_s)
        return raw

    g.client.read_symbol_span = read
    return reads


async def test_a_value_that_changes_at_the_third_read_is_met_after_three_polls(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_frame", [1, 2, 99])
        text = await wait_harness(g, Time()).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", op="eq", value=99)
        assert text.startswith("OK") and '"value": 99' in text and '"polls": 3' in text and '"first": 1' in text, text
        assert '"waited_ms"' in text and '"halt_s"' in text


async def test_a_value_that_never_changes_fails_with_the_last_value_named(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_frame", [5])
        text = await wait_harness(g, Time()).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", op="eq", value=99, timeout_s=3)
        assert text.startswith("FAILED wait_timeout") and '"last_value": 5' in text and '"polls"' in text, text
        assert g.rig.guard.latch_calls == []


async def test_a_signed_value_is_decoded_by_its_type_so_minus_one_is_at_most_zero(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_ms", [-1], signed=True)
        text = await wait_harness(g, Time()).text("n3ds_wait_value", app="0MCPTEST", name="g_ms", op="le", value=0)
        assert text.startswith("OK") and '"value": -1' in text and '"polls": 1' in text, text


async def test_changed_is_met_at_the_first_read_that_differs(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_frame", [4, 4, 9])
        text = await wait_harness(g, Time()).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", op="changed")
        assert text.startswith("OK") and '"value": 9' in text and '"first": 4' in text and '"polls": 3' in text, text


async def test_the_gap_is_ten_times_the_halt_not_the_poll_interval(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_frame", [1, 1, 7], halt_s=0.08)
        time = Time()
        text = await wait_harness(g, time).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", op="ge", value=7, poll_ms=400)
        assert text.startswith("OK") and time.sleeps == [0.8, 0.8], (time.sleeps, text)


async def test_the_first_gap_is_never_under_the_first_floor(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_frame", [1, 1, 7], halt_s=0.0)
        time = Time()
        await wait_harness(g, time).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", op="ge", value=7, poll_ms=400)
        assert time.sleeps == [0.6, 0.4]


async def test_refusals_send_no_halt(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        h = wait_harness(g, Time())
        base = {"app": "0MCPTEST", "name": "g_frame"}
        bad = [
            {**base, "op": "lt"}, {**base, "timeout_s": 0}, {**base, "timeout_s": 121}, {**base, "poll_ms": 399},
            {**base, "poll_ms": 5001}, {**base, "value": 2**32}, {**base, "value": -1},
            {**base, "name": "g_name"},  # char[16]: "use n3ds_peek"
            {**base, "name": "g_big"}, {**base, "name": "nope"}, {"app": "menu", "name": "g_frame"},
        ]
        for args in bad:
            assert (await h.text("n3ds_wait_value", **args)).startswith("REFUSED"), args
        assert "n3ds_peek" in (await h.text("n3ds_wait_value", app="0MCPTEST", name="g_name"))
        assert g.stub.sent("vAttach") == []


async def test_changed_ignores_the_value_and_a_hush_window_refuses_before_any_halt(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)

        def hushed(manifest) -> None:  # noqa: ANN001
            raise Refused(Reason.PROBE_HUSHED, "a hush window is open")

        text = await wait_harness(g, Time(), hushed).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", op="changed", value=2**40)
        assert text.startswith("REFUSED probe_hushed"), text
        assert g.stub.sent("vAttach") == []


async def test_the_quiet_window_is_checked_again_before_every_poll(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        script(g, "g_frame", [1])
        calls = {"n": 0}

        def hush(manifest) -> None:  # noqa: ANN001
            calls["n"] += 1
            if calls["n"] > 3:
                raise Refused(Reason.PROBE_HUSHED, "a hush window opened")

        text = await wait_harness(g, Time(), hush).text("n3ds_wait_value", app="0MCPTEST", name="g_frame", value=9, timeout_s=60)
        assert text.startswith("REFUSED probe_hushed"), text


async def test_the_budget_is_the_timeout_plus_one_peek_read(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        spec = build_wait_value_tool(g.client, g.rig.console.calibration, hush_check=None)[0]
        cal = g.rig.console.calibration
        per_read = cal.param("halt_budget_s") + cal.param("rsp_timeout_s")
        assert spec.name == "n3ds_wait_value" and spec.requires_flag == "gdb_attach" and spec.needs_gdb
        assert Reason.WAIT_TIMEOUT in spec.reasons
        assert spec.budget_for({"timeout_s": 20}).deadline_s == pytest.approx(20 + 10.0 + 30.0 + per_read + cal.param("rsp_timeout_s"))
