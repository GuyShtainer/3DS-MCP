"""power-off.json in force (POWER-OFF-PLAN 6, rows C3 and C4): the gate's check, a server's start and the status line."""

import os
import time
from types import SimpleNamespace

import pytest

from tests.server_helpers import build
from tests.test_tool_groups import wired
from threeds_mcp.config import state_dir
from threeds_mcp.server import app, poweroff

pytestmark = pytest.mark.anyio
NOW = 1_000_000.0


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def watch_of(boot: int | None, *, alive: bool = False) -> poweroff.PowerWatch:
    """A watch whose console gives a STATUS with ``boot``, or (None) no answer."""

    async def probe(budget_s: float):
        return None if boot is None else SimpleNamespace(boot_count=boot)

    return poweroff.PowerWatch("n1", state_dir, probe, wall=lambda: NOW, alive=lambda pid: alive)


def record(state: str = poweroff.SENT, *, age: float = 100.0, boot: int = 7, pid: int = 1) -> None:
    poweroff.write_record(state_dir(), poweroff.PowerRecord("0" * 32, boot, NOW - age, pid, state))


def left() -> str | None:
    value = poweroff.read_record(state_dir())
    return None if value is None else value.state


def harness(watch: poweroff.PowerWatch):
    h = build()
    h.gate.power = watch
    seen: list[str] = []
    real = h.rig.guard.latch

    async def latch(console_id, reason, *, cls="other"):
        seen.append(cls)
        return await real(console_id, reason, cls=cls)

    h.rig.guard.latch = latch
    return h, seen


@pytest.mark.parametrize(("state", "how"), [(poweroff.SEEN, "a person saw it off"), (poweroff.SENT, "not proven")])
async def test_c3_a_silent_console_with_a_record_is_refused(isolated_env, state, how):
    """Red when a console switched off on purpose is called into (and read as lost)."""
    record(state)
    h, latched = harness(watch_of(None))
    text = await h.text("n3ds_t_press")
    assert text.startswith("REFUSED powered_off") and how in text, text
    assert left() == state and not latched and not h.rig.guard.plays


@pytest.mark.parametrize(("boot", "age"), [(8, 5.0), (7, 61.0)], ids=["newer-boot", "same-boot-later"])
async def test_c3_a_console_that_is_back_loses_the_record_and_the_call_goes_on(isolated_env, boot, age):
    record(age=age)
    h, _ = harness(watch_of(boot))
    assert (await h.text("n3ds_t_press")).startswith("OK")
    assert left() is None


async def test_c3_the_same_boot_under_a_minute_keeps_the_record(isolated_env):
    """Red when an answer just after the send counts as "it never went off"."""
    record(age=5.0)
    h, _ = harness(watch_of(7))
    text = await h.text("n3ds_t_press")
    assert text.startswith("REFUSED powered_off") and left() == poweroff.SENT, text


async def test_c3_a_send_nobody_finished_is_latched_power_by_the_gate(isolated_env):
    """Red when a ``sending`` record with a silent console is only refused."""
    record(poweroff.SENDING, pid=os.getpid())
    h, latched = harness(watch_of(None, alive=True))
    text = await h.text("n3ds_t_press")
    assert "UNKNOWN link_unsettled" in text and "LATCH SET" in text, text
    assert latched == ["power"] and left() == poweroff.SENT


async def judge(watch: poweroff.PowerWatch):
    h, latched = harness(watch)
    slot = SimpleNamespace(wiring=SimpleNamespace(power=watch), gate=h.gate, console_id="n1")
    await app.judge_power_at_start(slot)
    return latched


async def test_c4_a_dead_servers_send_is_latched_power_at_the_start(isolated_env):
    """Red when the start does not judge it."""
    record(poweroff.SENDING)
    assert await judge(watch_of(None)) == ["power"]
    assert left() == poweroff.SENT


async def test_c4_a_living_servers_send_is_left_alone_at_the_start(isolated_env):
    """Red when a second server latches the first one's power off."""
    record(poweroff.SENDING)
    assert await judge(watch_of(None, alive=True)) == []
    assert left() == poweroff.SENDING


async def test_a_damaged_record_is_set_aside_and_latched(isolated_env):
    (state_dir() / poweroff.POWER_FILE).write_text("{")
    assert await judge(watch_of(None)) == ["power"]
    assert left() == poweroff.SENT and (state_dir() / (poweroff.POWER_FILE + ".bad")).exists()


def test_the_status_line_never_says_plain_off(isolated_env):
    watch = watch_of(None)
    assert watch.status_line() is None
    record(poweroff.SEEN)
    text = watch.status_line()
    assert text.startswith("we sent a power off at ") and "a person saw it off" in text and "last heard" in text, text


def test_the_real_wiring_hands_the_watch_to_the_gate(isolated_env, monkeypatch):
    """Red when the server is built without the record's check."""
    gates = []
    real = app.assemble_wiring

    def assembled(wiring, **kw):
        registry, gate = real(wiring, **kw)
        gates.append((wiring, gate))
        return registry, gate

    monkeypatch.setattr(app, "assemble_wiring", assembled)
    wired()
    ((wiring, gate),) = gates
    assert isinstance(gate.power, poweroff.PowerWatch) and gate.power is wiring.power
