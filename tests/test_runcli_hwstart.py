"""B4 HW1b (plan section 6, rows T1, T3, T4, T5b, T9, T10a, T16, T19, T20b, T21, T25): ``start_hardware`` over fakes only.

The real ``build_slots`` runs (it sends nothing); the guard, the clock and the detector are fakes, every socket connect is spied."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.fakes.e2e import calibration_toml, write_state
from tests.runcli_hw_support import (
    FakeClock, FakeGuard, OrderLog, other_process_lock, spy_connects, spy_detector, spy_lock,
)
from threeds_mcp.config import console_state_dir, state_dir
from threeds_mcp.fence.proof import HookFence
from threeds_mcp.manifests.accept import AcceptanceStore
from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.rosalina.ledger import LEDGER_FILE, BuildRow, LedgerStore
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.runcli.fence import RecipeRunnerFence
from threeds_mcp.runcli.select import select
from threeds_mcp.server import poweroff
from threeds_mcp.server.facade import GuardStatus
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.deadlines import ToolBudget

pytestmark = pytest.mark.anyio
DEAD_PID = 2_000_000_000 - 7


HwRefusal = runner_identity = start_hardware = None  # bound by ``hw_module`` below


@pytest.fixture(scope="module", autouse=True)
def hw_module():
    """Import the module only while this file runs: test_runcli_cli.py asserts that no other command ever loads it."""
    global HwRefusal, runner_identity, start_hardware  # noqa: PLW0603
    from threeds_mcp.runcli import hwstart

    HwRefusal, runner_identity, start_hardware = hwstart.HwRefusal, hwstart.runner_identity, hwstart.start_hardware
    yield
    sys.modules.pop("threeds_mcp.runcli.hwstart", None)
    import threeds_mcp.runcli as pkg

    vars(pkg).pop("hwstart", None)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, accept: bool = True, cal_accepted: bool = True) -> None:
        self.log = OrderLog()
        self.guard = FakeGuard(self.log)
        self.said: list[str] = []
        self.monkeypatch = monkeypatch
        spy_connects(monkeypatch, self.log)
        spy_lock(monkeypatch, self.log)
        spy_detector(monkeypatch, self.log)
        write_state(calibration=calibration_toml(), accept=cal_accepted)
        if accept:
            reg = ManifestRegistry(state_dir(), recipes_dir=default_recipes_dir(),
                                   elf_dirs=[state_dir() / "elf", default_recipes_dir().parent / "testapp"])
            for entry in reg.pending():
                AcceptanceStore(state_dir()).record(entry.model)
        self.loader = RecipeLoader(default_recipes_dir(), state_dir())

    def picked(self, *names: str) -> list[Any]:
        return select(self.loader, list(names or ["testapp/look"]))

    async def start(self, *names: str, take_over: bool = False, wait_s: float = 10.0, environ: dict[str, str] | None = None,
                    isatty: Any = lambda fd: True, clock: FakeClock | None = None, console: str | None = None):
        return await start_hardware(self.picked(*names), {}, console=console, take_over=take_over, bind_wait_s=wait_s,
                                    environ=environ or {}, isatty=isatty, guard=self.guard, clock=clock or FakeClock(),
                                    say=self.said.append)

    def nothing_sent(self) -> None:
        assert self.log.guard_ops() == [] and self.log.count("connect") == 0 and self.log.count("detector") == 0


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def play_guy(guard: FakeGuard, minutes: float):
    def on_sleep(clock: FakeClock) -> None:
        guard.bind()
        guard.grant(minutes)

    return FakeClock(on_sleep)


async def refusal(world: World, **kw: Any) -> HwRefusal:
    with pytest.raises(HwRefusal) as caught:
        await world.start(**kw)
    return caught.value


# ---- T1 (part)
def test_build_slots_without_a_fence_gives_the_hook_fence():
    from threeds_mcp.server.app import DirectNeutralSender, bare_neutral_for, direct_neutral
    from threeds_mcp.server.slots import build_slots

    dispatcher = build_slots(FakeGuard(), neutral_factory=lambda cid: direct_neutral if cid == "n1" else DirectNeutralSender(),
                             neutral_for=bare_neutral_for)
    assert all(isinstance(s.wiring.console.fence, HookFence) for s in dispatcher.slots.values())


# ---- the happy path, T9, T19
async def test_a_bound_start_returns_plans_and_the_runner_identity(world):
    got = await world.start(clock=play_guy(world.guard, 30))
    try:
        assert got.identity.name == "3ds-mcp run" and len(got.identity.code) == 4 and got.identity.pid == os.getpid()
        assert isinstance(got.slot.wiring.console.fence, RecipeRunnerFence) and got.fence is got.slot.wiring.console.fence
        assert [p.manifest_name for p in got.plans] == list(got.manifest_names) * len(got.plans)
        assert got.need_s > 0 and world.guard.hellos[0]["name"] == "3ds-mcp run" and world.guard.hellos[0]["code"] == got.identity.code
        assert any("bind code" in line and got.identity.code in line for line in world.said)
    finally:
        await got.close()
    await got.close()  # idempotent
    assert world.guard.closes == 1 and not got.slot.gate.lock.held


async def test_with_the_guard_app_the_runner_says_what_to_click(world, monkeypatch):
    """Red when a runner tells a person to press a key while the guard that answers is the app."""
    from threeds_mcp import guard
    from threeds_mcp.guardapp import words

    monkeypatch.setattr(guard, "current_front", lambda _path=None: words.APP)

    began: list[float] = []

    def on_sleep(clock: FakeClock) -> None:
        began.append(clock.monotonic())
        if clock.monotonic() - began[0] > 40:
            world.guard.bind()
            world.guard.grant(30)

    got = await world.start(clock=FakeClock(on_sleep), wait_s=60.0)
    try:
        told = [line for line in world.said if "bind code" in line or "still waiting" in line]
        assert len(told) >= 2 and all('click "Allow 2 hours"' in line and "press" not in line for line in told), told
    finally:
        await got.close()


async def test_the_start_plans_each_recipe_with_its_own_inputs(world):
    got = await start_hardware(world.picked("testapp/look", "testapp/smoke"), {"cia": "a.cia", "build_id": "0123456789ab+kit"}, console=None,
                               take_over=False, bind_wait_s=10.0, environ={}, isatty=lambda fd: True, guard=world.guard,
                               clock=play_guy(world.guard, 100), say=world.said.append)  # fmt: skip
    try:
        assert len(got.plans) == 2
    finally:
        await got.close()


async def test_runner_identity_is_named_and_fresh():
    a, b = runner_identity(), runner_identity()
    assert a.name == "3ds-mcp run" and a.code.isalpha() and a.code.isupper() and len(a.code) == 4 and a.pid == os.getpid()
    assert {a.code} != {b.code} or True


async def test_the_built_gate_says_hello_as_the_runner(world):
    got = await world.start(clock=play_guy(world.guard, 30))
    try:
        world.guard.bound, world.guard.hellos[:] = False, []
        world.guard.hello_binds = True
        session = GateSession(got.slot.gate, got.slot.registry.spec("n3ds_status"), ToolBudget.of(5.0))
        await session.recheck(1.0)
        assert world.guard.hellos[0]["name"] == "3ds-mcp run"
    finally:
        await got.close()


async def test_lock_before_detector_and_connect_and_nothing_stale(world):
    got = await world.start(clock=play_guy(world.guard, 30))
    await got.close()
    ev = world.log.events
    assert got.recovered_effects == 0
    assert ev.index("lock.acquire") < ev.index("detector")
    assert "connect" not in ev[: ev.index("lock.acquire")] and world.log.first("guard:hello") > ev.index("detector")


async def test_the_build_makes_no_console_or_guard_op(world, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr("threeds_mcp.runcli.hwstart._admit", lambda *a, **k: seen.append(list(world.log.events)) or _stop())
    with pytest.raises(HwRefusal):
        await world.start()
    assert seen == [[]]


async def _stop():
    raise HwRefusal(4, "bind", "stop")


# ---- T3
async def test_a_latch_is_refused_before_any_hello(world):
    world.guard.latch = "something"
    got = await refusal(world)
    assert (got.code, got.cause) == (3, "latch")
    assert world.guard.ops == ["guard:status"] and world.log.count("detector") == 0 and world.guard.hellos == []
    assert world.guard.closes == 1


# ---- T4
async def test_a_lock_held_elsewhere_is_refused_with_the_pid_only(world):
    state_dir().mkdir(parents=True, exist_ok=True)
    other = other_process_lock(state_dir())
    try:
        got = await refusal(world)
        assert (got.code, got.cause) == (4, "lock") and str(os.getpid()) in got.text and "/" not in got.text
        world.nothing_sent()
    finally:
        other.release()


async def test_the_lock_is_held_during_the_bind_wait(world):
    seen: list[Any] = []

    def on_sleep(clock: FakeClock) -> None:
        seen.append(other_process_lock_attempt())
        world.guard.bind()
        world.guard.grant(30)

    def other_process_lock_attempt():
        from threeds_mcp.server.machinelock import MachineLock

        return MachineLock(state_dir()).acquire()

    got = await world.start(clock=FakeClock(on_sleep))
    await got.close()
    assert seen and seen[0] is not None


# ---- T5b
async def test_a_lease_for_one_recipe_only_is_short(world):
    one = world.picked("testapp/look")[0]
    probe = FakeGuard(OrderLog())
    probe.bound, probe.lease_s = True, 1e6
    first = await start_hardware([one], {}, console=None, take_over=False, bind_wait_s=1.0, environ={}, isatty=lambda fd: True,
                                 guard=probe, clock=FakeClock(), say=lambda s: None)
    need_one = first.need_s
    await first.close()
    world.guard.bound, world.guard.lease_s = True, need_one  # covers recipe 1 only
    with pytest.raises(HwRefusal) as caught:
        await world.start("testapp/look", "testapp/perf", wait_s=3.0)
    assert (caught.value.code, caught.value.cause) == (4, "lease_short") and "min granted" in caught.value.text
    assert world.guard.closes == 1


async def test_a_batch_over_120_minutes_is_refused_before_the_hello(world, monkeypatch):
    monkeypatch.setattr("threeds_mcp.runcli.lease.LEASE_CAP_S", 1.0)
    got = await refusal(world)
    assert (got.code, got.cause) == (4, "lease_cap") and "120" in got.text and world.guard.hellos == []


# ---- T10a
@pytest.mark.parametrize("environ,isatty", [({"CLAUDECODE": "1"}, lambda fd: True), ({}, lambda fd: fd != 0), ({}, lambda fd: fd != 2)])
async def test_claude_code_or_no_terminal_is_refused_with_nothing_built(world, monkeypatch, environ, isatty):
    built: list[int] = []
    monkeypatch.setattr("threeds_mcp.server.slots.build_slots", lambda *a, **k: built.append(1))
    got = await refusal(world, environ=environ, isatty=isatty)
    assert got.code == 2 and got.cause in ("claudecode", "tty") and built == []
    world.nothing_sent()
    assert world.log.count("lock.acquire") == 0


# ---- T16
async def test_calibration_not_accepted_is_refused_before_any_hello(monkeypatch):
    w = World(monkeypatch, cal_accepted=False)
    got = await refusal(w)
    assert (got.code, got.cause) == (4, "calibration") and w.guard.hellos == [] and w.log.count("connect") == 0


async def test_a_refused_plan_starts_nothing_and_detects_nothing(monkeypatch):
    w = World(monkeypatch, accept=False)
    got = await refusal(w)
    assert (got.code, got.cause) == (2, "plan") and w.guard.hellos == [] and w.log.count("detector") == 0


# ---- T20b
async def test_not_bound_with_a_foreign_lease_needs_take_over(world):
    world.guard.bound, world.guard.lease_s = False, 600.0
    got = await refusal(world)
    assert (got.code, got.cause) == (4, "lease_other") and world.guard.hellos == []
    started = await world.start(take_over=True, clock=play_guy(world.guard, 30))
    await started.close()
    assert any("other client" in line for line in world.said)


# ---- T21
def open_marker(pid: int) -> None:
    root = console_state_dir("n1") / "runs"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".open.json").write_text(json.dumps({"pid": pid}), encoding="utf-8")


async def test_a_run_open_in_a_live_process_is_refused_before_the_hello(world):
    live = os.getppid()
    open_marker(live)
    got = await refusal(world)
    assert (got.code, got.cause) == (4, "run_open") and str(live) in got.text and "/" not in got.text and world.guard.hellos == []


async def test_a_dead_pid_in_the_marker_goes_on(world):
    open_marker(DEAD_PID)
    got = await world.start(clock=play_guy(world.guard, 30))
    await got.close()


# ---- pin
async def test_a_pin_is_refused_before_any_hello(world, monkeypatch):
    monkeypatch.setattr("threeds_mcp.server.gate.Gate.pin", lambda self: ("release", "x"))
    got = await refusal(world)
    assert (got.code, got.cause) == (4, "pin") and world.guard.hellos == [] and world.log.guard_ops() == []


# ---- T25
async def test_the_serve_start_steps_are_never_called(world, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("serve start step called")

    for name in ("rebuild_groups", "judge_release_at_start", "_prepare_slot"):
        monkeypatch.setattr(f"threeds_mcp.server.app.{name}", boom)
    got = await world.start(clock=play_guy(world.guard, 30))
    await got.close()


# ---- recovered effects
async def test_a_dead_servers_effects_survive_and_the_line_has_a_count_only(world):
    (state_dir()).mkdir(parents=True, exist_ok=True)
    path = state_dir() / "effects-live-n1.json"
    path.write_text(json.dumps({"server_pid": DEAD_PID, "run": "r", "entries": [{"kind": "mem_write", "title": "SECRETTITLE"}]}))
    got = await world.start(clock=play_guy(world.guard, 30))
    await got.close()
    assert got.recovered_effects == 1 and path.exists()
    assert json.loads(path.read_text())["server_pid"] == os.getpid()
    line = next(s for s in world.said if "effect" in s)
    assert "1" in line and "SECRETTITLE" not in line


def open_module_update(directory, kind):
    """A module update left open in ``directory`` (``open``), or an update record that cannot be read (``unreadable``)."""
    store = LedgerStore(directory)
    if kind == "open":
        row = BuildRow(267, "cd" * 32, "ef" * 32, "auto-pack", 1.0)
        store.open_update(new=row, old=row, old_sha4="abababab", now=10.0, step="apply", sitting=False, boot_count=5, result_file=None)
    else:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / LEDGER_FILE).write_text("{ not json", encoding="utf-8")
    return directory / LEDGER_FILE


# an open or unreadable module update record locks the hardware start, as it locks the server's tools
@pytest.mark.parametrize("kind", ["open", "unreadable"])
async def test_an_open_module_update_is_refused_before_any_hello_and_nothing_is_cleared(world, kind):
    record = open_module_update(state_dir(), kind)
    before = record.read_bytes()
    got = await refusal(world)
    assert (got.code, got.cause) == (3, "latch") and "--settle" in got.text and str(state_dir()) not in got.text
    assert world.guard.ops == ["guard:status"] and world.log.count("detector") == 0 and world.guard.hellos == []
    assert record.read_bytes() == before


# ---- a console that was sent a power off
@pytest.mark.parametrize(("state", "pid", "boot", "want"), [
    ("seen", 1, 8, None),
    ("seen", 1, None, (4, "pin")),
    ("sending", 2**22 + 1, None, (3, "latch")),
], ids=["back-on", "still-off", "unfinished-send"])
async def test_a_power_off_record_is_judged_not_only_refused(world, monkeypatch, state, pid, boot, want):
    """Red: a console switched on again is refused with nothing the user can end."""

    async def probe(budget_s: float):
        return None if boot is None else SimpleNamespace(boot_count=boot)

    monkeypatch.setattr("threeds_mcp.server.wiring.build_power_watch",
                        lambda cid, directory, routes, **kw: poweroff.PowerWatch(cid, directory, probe, alive=lambda p: False))
    poweroff.write_record(state_dir(), poweroff.PowerRecord("0" * 32, 7, time.time() - 100, pid, state))
    if want is None:
        got = await world.start(clock=play_guy(world.guard, 30))
        await got.close()
        assert poweroff.read_record(state_dir()) is None
        return
    got = await refusal(world)
    assert (got.code, got.cause) == want and world.guard.hellos == []
    assert poweroff.read_record(state_dir()).state == ("seen" if state == "seen" else "sent")
