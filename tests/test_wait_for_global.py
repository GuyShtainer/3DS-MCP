"""K22, ``n3ds_wait_for_global`` (port amendment A5): a poll of K6's global read on the fake gdb stub, with a fake clock."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.catch_support import catch_client
from tests.kit6_support import G_BIG, G_COUNTER, MAIN, caught, kit_tools, make_source
from threeds_mcp.gdb.inspect import build_inspect_tools
from threeds_mcp.server.results import Reason, ResultClass, Refused, Unknown

pytestmark = pytest.mark.anyio

RUN_FLAGS = ("gdb_attach", "gdb_kill", "link_launch_app", "gdb_read_running")


class FakeTime:
    """A clock that moves only when the tool sleeps (or a read costs a halt); ``on_sleep`` runs at each sleep."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[int], Awaitable[None]] | None = None

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        if self.on_sleep is not None:
            await self.on_sleep(len(self.sleeps))


async def wait_tool(rig: Any, tmp_path: Any, fake: FakeTime) -> tuple[Any, dict[str, Any]]:
    """The kit tools with the wait tool rebuilt on the fake time; the app is caught and running."""
    source = make_source(tmp_path)
    specs = kit_tools(rig, source)
    for spec in build_inspect_tools(rig.g.client, source, rig.g.rig.console.calibration, clock=fake.now, sleep=fake.sleep):
        if spec.name == "n3ds_wait_for_global":
            specs[spec.name] = spec.fn
            wait_spec = spec
    await caught(rig, specs)
    return wait_spec, specs


def put(rig: Any, value: int) -> None:
    rig.g.stub.memory[G_COUNTER] = value.to_bytes(4, "little")


async def test_met_at_the_third_poll(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        spec, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 0)

        async def step(n: int) -> None:
            put(rig, n)  # reads 0, then 1, then 2

        fake.on_sleep = step
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 2)
        assert result.cls is ResultClass.OK
        assert result.data["value"] == 2 and result.data["polls"] == 3 and result.data["read_mode"] == "interrupt"
        assert "frame time disturbed" in result.text


async def test_never_reached_is_wait_timeout_with_last_value(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 5)
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 9, 2)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.WAIT_TIMEOUT
        assert result.data["last_value"] == 5 and result.data["polls"] >= 2
        assert "last read 5" in result.text and "raise timeout_s" in result.text
        assert sum(fake.sleeps) == pytest.approx(2.0)  # the last sleep is cut at the deadline


async def test_ops_ne_ge_le_changed(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=RUN_FLAGS) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 3)
        for op, value, ok_now in (("ne", 4, True), ("ge", 3, True), ("le", 2, False), ("changed", 0, False), ("eq", 3, True)):
            fake.sleeps.clear()
            fake.t = 0.0
            result = await specs["n3ds_wait_for_global"](None, "g_counter", value, 1, op)
            assert (result.cls is ResultClass.OK) is ok_now, op
        fake.on_sleep = lambda n: _bump(rig, 99)
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 0, 5, "changed")
        assert result.cls is ResultClass.OK and result.data["value"] == 99 and result.data["polls"] == 2


async def _bump(rig: Any, value: int) -> None:
    put(rig, value)


async def test_running_mode_polls_at_poll_ms_without_interrupts(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=RUN_FLAGS) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        before = rig.g.stub.count("interrupt")
        put(rig, 1)
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 2, 1, "eq", 100)
        assert result.reason is Reason.WAIT_TIMEOUT and result.data["read_mode"] == "running"
        assert rig.g.stub.count("interrupt") == before
        assert fake.sleeps[:3] == [0.1, 0.1, 0.1] and "halted_ms_max" not in result.data


async def test_interrupt_gaps_follow_the_measured_halt(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        live = rig.g.client.catch_session
        real = live.read

        async def slow_read(address: int, length: int) -> bytes:
            data = await real(address, length)
            fake.t += 0.04  # the halt costs 40 ms
            return data

        live.read = slow_read  # type: ignore[method-assign]
        put(rig, 1)
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 2, 3, "eq", 250)
        assert result.reason is Reason.WAIT_TIMEOUT
        assert fake.sleeps[0] == pytest.approx(0.6)  # poll 1 ran at once; the gap before poll 2 is never under 600 ms
        assert all(s == pytest.approx(0.4) for s in fake.sleeps[1:-1])  # then 10 x 40 ms
        assert result.data["halted_ms_max"] == pytest.approx(40.0)
        assert result.data["halted_ms_total"] == pytest.approx(40.0 * result.data["polls"])
        assert 0 < result.data["halted_share"] < 0.2


@pytest.mark.parametrize(("halt", "first", "later"), [(0.08, 0.8, 0.8), (0.1, 1.0, 1.0)])
async def test_the_gap_is_ten_times_the_longest_halt(isolated_env, tmp_path, halt, first, later) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        live = rig.g.client.catch_session
        real = live.read

        async def slow_read(address: int, length: int) -> bytes:
            data = await real(address, length)
            fake.t += halt
            return data

        live.read = slow_read  # type: ignore[method-assign]
        put(rig, 1)
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 2, 6, "eq", 250)
        assert result.reason is Reason.WAIT_TIMEOUT
        assert fake.sleeps[0] == pytest.approx(first)  # above the 600 ms floor: 10 x the halt
        assert all(sl == pytest.approx(later) for sl in fake.sleeps[1:-1])
        assert result.data["halted_ms_max"] == pytest.approx(halt * 1000)


async def test_a_negative_value_is_its_twos_complement(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=RUN_FLAGS) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 0xFFFFFFFF)
        result = await specs["n3ds_wait_for_global"](None, "g_counter", -1, 1, "eq")
        assert result.cls is ResultClass.OK and result.data["value"] == 4294967295


async def test_a_dropped_socket_latches_unknown_through_the_catch(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 0)

        async def drop(n: int) -> None:
            await rig.g.stub.drop_socket()
            await anyio.sleep(0.2)

        fake.on_sleep = drop
        with pytest.raises(Unknown) as caught_exc:
            await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)
        assert caught_exc.value.reason in (Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED)
        with anyio.fail_after(4):
            while not rig.latches:
                await anyio.sleep(0.02)
        assert len(rig.latches) == 1  # the catch's own loss latch, never a second one from the wait
        with pytest.raises(Refused) as again:
            await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)
        assert again.value.reason is Reason.NOT_CAUGHT


async def test_a_stopped_catch_is_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        await rig.g.stub.push_break(MAIN + 4)
        with anyio.fail_after(3):
            while rig.g.client.catch_session.state != "stopped":
                await anyio.sleep(0.02)
        with pytest.raises(Refused) as caught_exc:
            await specs["n3ds_wait_for_global"](None, "g_counter", 1)
        assert caught_exc.value.reason is Reason.CATCH_STOPPED


async def test_a_stop_during_the_wait_is_catch_stopped(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 0)

        async def fault(n: int) -> None:
            await rig.g.stub.push_break(MAIN + 4)
            with anyio.fail_after(3):
                while rig.g.client.catch_session.state != "stopped":
                    await anyio.sleep(0.02)

        fake.on_sleep = fault
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_STOPPED  # S4: bytes went out, so not REFUSED
        assert result.data["last_value"] == 0 and result.data["polls"] == 1
        assert "stop" in result.text.lower() and "n3ds_catch_end" in result.text  # the fix line now covers FAILED


async def test_a_stop_on_the_first_poll_is_failed_not_refused(isolated_env, tmp_path) -> None:
    """H2-1: the first poll's bytes went out (polls is still 0 when the stop answers): FAILED, never REFUSED."""
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        live = rig.g.client.catch_session

        async def stops_on_first(*_args: Any, **_kw: Any) -> bytes:
            live.state, live.kind = "stopped", "fault"
            raise Refused(Reason.CATCH_STOPPED, "stopped")

        live.read = stops_on_first  # type: ignore[method-assign]
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_STOPPED
        assert result.data["polls"] == 0


async def test_a_clean_exit_during_the_wait_is_failed_not_refused(isolated_env, tmp_path) -> None:
    """H2-2: the catch ended (not lost) after polls were sent: FAILED not_caught, never REFUSED."""
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 0)

        async def exits(n: int) -> None:
            rig.g.client.catch_session.ended = SimpleNamespace(why="exited", result="ok", latched=False)

        fake.on_sleep = exits
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.NOT_CAUGHT
        assert result.data["polls"] == 1 and "exited" in result.text


async def test_an_e_reply_is_gdb_unavailable_and_keeps_the_catch(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        _, specs = await wait_tool(rig, tmp_path, fake)
        put(rig, 0)

        async def gone(n: int) -> None:
            del rig.g.stub.memory[G_COUNTER]  # the next m answers E..

        fake.on_sleep = gone
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)  # S1
        assert result.cls is ResultClass.FAILED and result.reason is Reason.GDB_UNAVAILABLE
        assert rig.g.client.catch_session.ended is None and rig.latches == []


async def _lose_during_sleep(rig: Any, tmp_path: Any, proof: str) -> tuple[Any, int]:
    fake = FakeTime()
    _, specs = await wait_tool(rig, tmp_path, fake)
    live = rig.g.client.catch_session

    async def proven(*_a: Any) -> str:
        return proof

    live._proof = proven  # noqa: SLF001 - the resume proof: "" is "the app moved" (a harmless loss), text is "not proven"
    put(rig, 0)
    before = 0

    async def lose(n: int) -> None:
        nonlocal before
        await live.lost("test loss")
        before = rig.g.stub.count("interrupt")

    fake.on_sleep = lose
    try:
        result = await specs["n3ds_wait_for_global"](None, "g_counter", 7, 30)
    except Unknown as exc:
        result = exc
    return result, rig.g.stub.count("interrupt") - before


async def test_a_harmless_loss_is_failed_catch_lost_without_a_latch(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        result, extra = await _lose_during_sleep(rig, tmp_path, "")  # S2
        assert not isinstance(result, Unknown), result
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_LOST and result.data["polls"] == 1
        assert rig.latches == [] and extra == 0  # no fresh latch and no \x03 after the loss


async def test_a_latched_loss_is_unknown_through_the_catchs_own_latch(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        result, extra = await _lose_during_sleep(rig, tmp_path, "g_frame did not advance")  # S2
        assert isinstance(result, Unknown) and result.reason is Reason.CATCH_LOST
        assert len(rig.latches) == 1 and extra == 0


async def test_refusals_not_caught_struct_and_arguments(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        source = make_source(tmp_path)
        specs = kit_tools(rig, source)
        with pytest.raises(Refused) as first:
            await specs["n3ds_wait_for_global"](None, "g_counter", 1)
        assert first.value.reason is Reason.NOT_CAUGHT
        _, specs = await wait_tool(rig, tmp_path, fake)
        call = specs["n3ds_wait_for_global"]
        for args, reason in (
            (("g_big", 1), Reason.BAD_ARGUMENT),  # a 16-byte object: use n3ds_var
            (("g_ro", 1), Reason.NOT_A_GLOBAL),
            (("nonesuch", 1), Reason.NOT_A_GLOBAL),
            (("g_counter", 1, 30, "lt"), Reason.BAD_ARGUMENT),
            (("g_counter", 1, 0), Reason.BAD_ARGUMENT),
            (("g_counter", 1, 121), Reason.BAD_ARGUMENT),
            (("g_counter", 1, 30, "eq", 5), Reason.BAD_ARGUMENT),
            (("g_counter", 1 << 32), Reason.BAD_ARGUMENT),
            (("g_counter", -1, 30, "ge"), Reason.BAD_ARGUMENT),
        ):
            with pytest.raises(Refused) as caught_exc:
                await call(None, *args)
            assert caught_exc.value.reason is reason, args
        assert rig.g.stub.count("interrupt") == 0  # every refusal came before any read
        _ = G_BIG


async def test_budget_is_above_timeout_s(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        fake = FakeTime()
        spec, _ = await wait_tool(rig, tmp_path, fake)
        for timeout in (1, 30, 120):
            assert spec.budget_for({"timeout_s": timeout}).deadline_s > timeout
        assert spec.budget_for({}).deadline_s > 30
        assert spec.budget_for({"timeout_s": 9999}).deadline_s > 120  # a bad value gets the widest budget, then is refused
        assert spec.needs_gdb and spec.requires_flag is None
