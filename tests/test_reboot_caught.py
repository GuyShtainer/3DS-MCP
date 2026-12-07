"""C1-D (mcp-339 bug 5): ``n3ds_reboot`` and ``n3ds_reset_to`` while a catch run is open, and the kill predicate.

A stopped catch always refuses (the exits named, never Rosalina's Reboot or HOME close). A running catch with force=true is ended by a
checked ``D`` and the DISARM first; the reboot goes out only when that is proved, and an unconfirmed ``D`` is UNKNOWN with no reboot."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.catch_support import catch_client
from tests.fakes.errflink import FakeClock, FakeLink, World
from tests.link.test_routing import det
from tests.test_catch_tools import Hooks, _caught, tools
from tests.test_reset_to import Rig as ResetRig
from threeds_mcp.gdb.tools import APP_CLOSE_STEP_S, build_gdb_tools, HOME_STEP_S, LINK_STEP_S, catch_end_budget_s, end_catch_forced, kill_allowed
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import CAP_GRANTS, CAP_REBOOT
from threeds_mcp.server.linktools import REBOOT_BUDGET, build_link_tools, caught_refusal
from threeds_mcp.server.results import Reason, Refused, ResultClass, Unknown, ok, refused
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio


class Order:
    """One shared list: what the stub saw of the detach, the DISARM and the reboot, in the order they came."""

    def __init__(self, rig: Any) -> None:
        self.events: list[str] = []
        self.rig = rig


class OrderedHooks(Hooks):
    def __init__(self, order: Order) -> None:
        super().__init__()
        self.order = order

    async def disarm(self, session: Any) -> str:
        self.order.events.append("disarm after D" if self.order.rig.g.stub.sent("D;") else "disarm BEFORE D")
        return await super().disarm(session)


class OrderedLink(FakeLink):
    def __init__(self, world: World, clock: FakeClock, order: Order) -> None:
        super().__init__(world, clock)
        self.order = order

    def reboot(self, force: bool = False, budget_s: float | None = None) -> link.Settled:
        self.order.events.append("reboot")
        return super().reboot(force, budget_s)


class Session:
    def time_left_s(self) -> float:
        return 190.0


def reboot_tool(rig: Any, order: Order, world: World, *, with_end: bool = True, arming: Any = None):
    table = RouteTable(lambda: det(caps=0x1FFF & ~(1 << CAP_GRANTS)), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", b"k" * 32, 1)
    end = (lambda session: end_catch_forced(rig.g.client, arming, session)) if with_end else None
    specs = {s.name: s for s in build_link_tools(table, link_target=lambda: target, catch_client=lambda: rig.g.client,
                                                 link_factory=lambda t: OrderedLink(world, FakeClock(), order),
                                                 end_catch=end, end_catch_budget_s=lambda: 77.0)}
    return specs["n3ds_reboot"]


# ---- the kill predicate: today's behaviour, passes at main and after ---------------------------------------------------------------
async def test_kill_of_a_stopped_fault_needs_the_flag_and_works_with_it(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "link_launch_app")) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        with pytest.raises(Refused) as caught:
            await specs["n3ds_catch_end"](None, True)
        assert caught.value.reason is Reason.FLAG_OFF and "power button" in caught.value.text
        assert rig.g.stub.sent("vKill") == []
    async with catch_client(tmp_path) as rig:  # gdb_kill on
        specs, _ = tools(rig, Hooks())
        await _caught(rig, specs)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        result = await specs["n3ds_catch_end"](None, True)
        assert not result.is_error and "killed" in result.text


def test_kill_allowed_is_the_flag() -> None:
    flags = {"gdb_kill": False}
    calibration = SimpleNamespace(flag=lambda name: flags[name])
    live = SimpleNamespace(name="0MCPTEST")
    assert kill_allowed(live, calibration) is False
    flags["gdb_kill"] = True
    assert kill_allowed(live, calibration) is True


# ---- n3ds_reboot ------------------------------------------------------------------------------------------------------------------
async def test_stopped_catch_with_force_is_refused_with_the_exits_and_no_reboot(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        await _caught(rig, specs)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        world, order = World(), Order(rig)
        result = await reboot_tool(rig, order, world, arming=arming).fn(Session(), True)
        assert result.cls is ResultClass.REFUSED and result.reason is Reason.CATCH_STOPPED, result.text
        assert "kill_if_stopped" in result.text and "n3ds_continue" in result.text  # the per-kind exits
        assert "never use rosalina's reboot or home close" in result.text.lower() and "hold the power button" in result.text
        assert world.reboots == [] and order.events == [] and rig.g.stub.sent("D;") == []


async def test_running_catch_without_force_is_refused_naming_force(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        await _caught(rig, specs)
        world, order = World(), Order(rig)
        result = await reboot_tool(rig, order, world, arming=arming).fn(Session(), False)
        assert result.reason is Reason.CATCH_LIVE and "force=true" in result.text
        assert world.reboots == [] and rig.g.stub.sent("D;") == []


async def test_running_catch_with_force_ends_it_checked_then_disarms_then_reboots(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        order = Order(rig)
        hooks = OrderedHooks(order)
        specs, arming = tools(rig, hooks)
        await _caught(rig, specs)
        world = World()
        result = await reboot_tool(rig, order, world, arming=arming).fn(Session(), True)
        assert result.cls is ResultClass.OK, result.text
        assert order.events == ["disarm after D", "reboot"] and world.reboots == [True]
        assert rig.g.client.catch_session.ended is not None and hooks.disarms == 1  # the end state is the proof
        assert result.text.startswith("catch ended")


async def test_unconfirmed_detach_is_unknown_and_no_reboot_goes_out(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        order = Order(rig)
        hooks = OrderedHooks(order)
        specs, arming = tools(rig, hooks)
        await _caught(rig, specs)
        rig.g.client.catch_session.pid += 1  # the stub answers the D for another pid with E01
        world = World()
        with pytest.raises(Unknown) as caught:  # the gate turns this into UNKNOWN and the latch
            await reboot_tool(rig, order, world, arming=arming).fn(Session(), True)
        assert world.reboots == [] and "reboot" not in order.events and hooks.disarms == 0
        assert caught.value.reason is Reason.CATCH_LOST


async def test_a_refused_route_with_a_running_catch_sends_no_detach(isolated_env, tmp_path) -> None:
    """C1-E 2: the route check sends nothing, so it runs before the catch end; a refusal never follows a D that went out."""
    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        await _caught(rig, specs)
        world, order = World(), Order(rig)
        table = RouteTable(lambda: det(caps=0x1FFF & ~(1 << CAP_REBOOT)), lambda: 0.0)
        table.refresh()
        target = link.LinkTarget("127.0.0.1", b"k" * 32, 1)
        end = lambda session: end_catch_forced(rig.g.client, arming, session)  # noqa: E731
        tool = {s.name: s for s in build_link_tools(table, link_target=lambda: target, catch_client=lambda: rig.g.client,
                                                    link_factory=lambda t: OrderedLink(world, FakeClock(), order),
                                                    end_catch=end, end_catch_budget_s=lambda: 77.0)}["n3ds_reboot"]
        result = await tool.fn(Session(), True)
        assert result.cls is ResultClass.REFUSED, result.text
        assert rig.g.stub.sent("D;") == [] and world.reboots == [] and rig.g.client.catch_session.ended is None


async def test_no_link_target_with_a_running_catch_sends_no_detach(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        await _caught(rig, specs)
        table = RouteTable(lambda: det(caps=0x1FFF & ~(1 << CAP_GRANTS)), lambda: 0.0)
        table.refresh()
        end = lambda session: end_catch_forced(rig.g.client, arming, session)  # noqa: E731
        tool = {s.name: s for s in build_link_tools(table, link_target=lambda: None, catch_client=lambda: rig.g.client,
                                                    end_catch=end, end_catch_budget_s=lambda: 77.0)}["n3ds_reboot"]
        result = await tool.fn(Session(), True)
        assert result.reason is Reason.LINK_NOT_PAIRED and rig.g.stub.sent("D;") == []


async def test_without_an_end_helper_force_never_reboots_a_live_catch(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        await _caught(rig, specs)
        world, order = World(), Order(rig)
        result = await reboot_tool(rig, order, world, with_end=False, arming=arming).fn(Session(), True)
        assert result.reason is Reason.CATCH_LIVE and world.reboots == []


async def test_the_reboot_budget_covers_the_catch_end(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        await _caught(rig, specs)
        spec = reboot_tool(rig, Order(rig), World(), arming=arming)
        forced = spec.budget_for({"force": True})
        assert forced.deadline_s == REBOOT_BUDGET.deadline_s + 77.0 and forced.lease_required_s > forced.deadline_s
        assert spec.budget_for({"force": False}).deadline_s == REBOOT_BUDGET.deadline_s  # nothing to end without force


def test_the_catch_end_budget_counts_its_real_exchanges() -> None:
    """LF-9 step 1 (C1 row 6): an svcBreak end sends m, Hg, Pf, Hg, g, c, a 0.3 s watch, a z clear and D (8 exchanges plus 1 s); the link
    route's close of a stopped app (D and clear, two APP_CLOSE, one HOME, the list proof) and the DISARM step come on top."""
    calibration = SimpleNamespace(param=lambda name: 3.0)
    assert catch_end_budget_s(calibration, None) == 8 * 3.0 + 1.0
    assert catch_end_budget_s(calibration, object()) == max(8 * 3.0 + 1.0, 3 * 3.0 + 2 * APP_CLOSE_STEP_S + HOME_STEP_S) + LINK_STEP_S
    default = SimpleNamespace(param=lambda name: 5.0)
    assert catch_end_budget_s(default, None) == 41.0 and catch_end_budget_s(default, object()) == 102.0  # the stock 5 s timeout


async def test_the_catch_end_tool_budget_is_that_budget(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        console = rig.g.rig.console
        for hooks in (None, Hooks().hooks()):
            built = {s.name: s for s in build_gdb_tools(console, rig.g.client, link_hooks=hooks)}
            assert built["n3ds_catch_end"].budget_for({}).deadline_s == catch_end_budget_s(console.calibration, hooks)


# ---- n3ds_reset_to ---------------------------------------------------------------------------------------------------------------
LIVE = refused(Reason.CATCH_LIVE, "a catch run holds the app")
STOPPED = refused(Reason.CATCH_STOPPED, "the app is stopped")
PROFILE = 'app = "demo"\nreboot_first = true\n'


def reset_rig(tmp_path: Path, profile: str, held: Any, *, ends: str = "ok") -> ResetRig:
    rig = ResetRig(tmp_path, profile, running=True, held=held)

    async def end_catch(session: Any) -> Any:
        rig.calls.append(("end_catch",))
        if ends == "unknown":
            raise Unknown(Reason.CATCH_LOST, "the detach was not confirmed")
        if ends == "ok":
            rig.held = None
        return ok("catch ended")

    rig.deps.end_catch = end_catch
    rig.deps.catch_end_budget_s = lambda: 55.0
    return rig


async def test_reset_to_force_ends_a_running_catch_before_any_part(tmp_path: Path) -> None:
    rig = reset_rig(tmp_path, PROFILE, LIVE)
    result = await rig.run()
    assert result.cls is ResultClass.OK, result.text
    assert rig.names()[:3] == ["end_catch", "is_running", "reboot"] and ("reboot", True) in rig.calls


async def test_reset_to_without_reboot_first_still_refuses_a_running_catch(tmp_path: Path) -> None:
    rig = reset_rig(tmp_path, 'app = "demo"\n', LIVE)
    result = await rig.run()
    assert result.reason is Reason.CATCH_LIVE and rig.calls == []


async def test_reset_to_never_ends_a_stopped_catch(tmp_path: Path) -> None:
    rig = reset_rig(tmp_path, PROFILE, STOPPED)
    result = await rig.run()
    assert result.reason is Reason.CATCH_STOPPED and rig.calls == []


async def test_reset_to_unconfirmed_catch_end_sends_no_reboot(tmp_path: Path) -> None:
    rig = reset_rig(tmp_path, PROFILE, LIVE, ends="unknown")
    with pytest.raises(Unknown):
        await rig.run()
    assert rig.names() == ["end_catch"]


async def test_reset_to_refuses_when_the_catch_is_still_there_after_the_end(tmp_path: Path) -> None:
    rig = reset_rig(tmp_path, PROFILE, LIVE, ends="claims-ok")  # the helper says OK but the guard still holds
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and rig.names() == ["end_catch"]


async def test_reset_to_running_check_refused_after_the_catch_end_is_failed_not_refused(tmp_path: Path) -> None:
    """C1-E 2: the catch was ended (a D went out), so a REFUSED would claim nothing ran."""
    rig = reset_rig(tmp_path, PROFILE, LIVE)

    async def refuses(app: str) -> bool:
        rig.calls.append(("is_running", app))
        raise Refused(Reason.BUSY, "the process list is busy")

    rig.deps.is_running = refuses
    result = await rig.run()
    assert result.cls is ResultClass.FAILED and result.reason is Reason.RESET_PART_FAILED and "catch ended" in result.text
    assert rig.names() == ["end_catch", "is_running"]


async def test_reset_to_running_check_refused_without_a_catch_stays_refused(tmp_path: Path) -> None:
    rig = reset_rig(tmp_path, PROFILE, None)

    async def refuses(app: str) -> bool:
        raise Refused(Reason.BUSY, "the process list is busy")

    rig.deps.is_running = refuses
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and rig.calls == []


async def test_reset_to_budget_adds_the_catch_end_only_when_it_will_run(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    forced = reset_rig(tmp_path / "a", PROFILE, LIVE)
    plain = reset_rig(tmp_path / "b", PROFILE, None)
    assert forced.spec.budget_for({"profile": "p"}).deadline_s == plain.spec.budget_for({"profile": "p"}).deadline_s + 55.0


def test_caught_refusal_texts() -> None:
    running = caught_refusal(LIVE, "pass force=true")
    assert running.reason is Reason.CATCH_LIVE and ", or pass force=true" in running.text
    stopped = caught_refusal(STOPPED, "pass force=true")
    assert stopped.reason is Reason.CATCH_STOPPED and "force" not in stopped.text and "power button" in stopped.text
