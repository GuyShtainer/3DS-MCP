"""B5 N3b2: the places outside the tool that end the network fixture (plan rows T23-T26, T28's ``emu_bind`` case).

T24 runs on the real wiring (``build_wiring``, ``assemble_wiring``): the real gate, run store and fixture host on
loopback. Only the guard is the fake one, so nothing talks to a guard process.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import anyio.lowlevel
import anyio.to_thread
import pytest

from tests.fakes.guard import FakeGuard
from tests.fakes.manifests import TESTAPP, FakeManifests
from tests.fakes.run import crash
from tests.test_emu_bind_run import hw, make
from tests.test_netfix_steps import _facade
from tests.test_run_transcript import make as _store
from threeds_mcp.config import ConsoleConfig, console_state_dir, state_dir, write_console_config
from threeds_mcp.manifests import default_recipes_dir
from threeds_mcp.netfix import script as scripts
from threeds_mcp.netfix.api import StopOutcome
from threeds_mcp.netfix.host import HELPER_NAME
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.latchfiles import read_latch, write_pending
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.wiring import Wiring, build_wiring

pytestmark = pytest.mark.anyio

TOOL = "n3ds_net_fixture"
LOOPBACK = "127.0.0.1"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


class Wired:
    """The real wiring around a fake guard, with a run open."""

    def __init__(self) -> None:
        (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
        write_console_config(ConsoleConfig(LOOPBACK, "L+Y"))
        self.wiring = build_wiring(neutral=_no_neutral)
        self.guard = FakeGuard()
        self.wiring.console.guard = self.guard
        self.wiring.console.manifests = FakeManifests(TESTAPP, _facade())
        self.registry, self.gate = app.assemble_wiring(self.wiring, identity=ServerIdentity(4711, "test", "KQZT"))
        self.host = self.wiring.net_host
        self.wiring.console.run.start("net")
        self.latches: list[str] = []
        self.gate.add_latch_listener(self.latches.append)
        self.stops: list[tuple[str, str]] = []  # (reason, thread name)
        self.hold = threading.Event()  # a stop waits for it
        self.hold.set()
        real = self.host.stop

        def stop(reason: str, timeout_s: float = 3.0) -> StopOutcome:
            self.stops.append((reason, threading.current_thread().name))
            assert self.hold.wait(5), "the test never released the stop"
            return real(reason, timeout_s)

        self.real_stop, self.host.stop = real, stop

    def folder(self) -> str:
        return str(self.wiring.console.run.current().folder)

    def start_alone(self, lifetime_s: float = 60.0) -> None:
        """Start the host with no latch poll of its own, so only the gate's listener can end it on a latch."""
        plan = scripts.load(default_recipes_dir() / "netfix" / "net" / "basic.toml")
        self.host.start(self.folder(), plan, bind_host=LOOPBACK, peer=LOOPBACK, lifetime_s=lifetime_s)

    async def start_tool(self) -> None:
        spec = next(s for s in self.wiring.specs if s.name == TOOL)
        out = await spec.fn(None, action="start", app="netfix", script="basic")
        assert out.cls is ResultClass.OK, out.text

    def transcript(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (Path(self.folder()) / "transcript.jsonl").read_text().splitlines()]


@pytest.fixture
def wired():
    made: list[Wired] = []

    def _wired() -> Wired:
        made.append(Wired())
        return made[-1]

    yield _wired
    for w in made:
        w.hold.set()
        w.real_stop("test end")


async def _until(true: Callable[[], bool], within_s: float) -> None:
    end = time.monotonic() + within_s
    while not true():
        assert time.monotonic() < end, "the condition never became true"
        await anyio.sleep(0.02)


def _helpers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == HELPER_NAME]


# ---------------------------------------------------------------------------- the registration

async def test_the_wiring_builds_one_host_and_registers_the_tool(wired) -> None:
    w = wired()
    assert TOOL in w.registry.names() and w.host is not None


async def test_net_stop_is_offered_only_for_a_fixture_that_may_be_up(wired) -> None:
    w = wired()
    assert w.wiring.net_stop("run end") is None  # never started
    w.start_alone()
    stop = w.wiring.net_stop("run end")
    assert stop is not None and (await stop()).stopped
    assert w.stops[-1][0] == "run end"
    assert w.wiring.net_stop("run end") is None  # confirmed stopped
    w.host.state = "stop_unconfirmed"
    assert w.wiring.net_stop("run end") is not None
    w.host.state = "stopped"


async def test_a_fixture_that_is_still_starting_is_stopped_too(wired) -> None:
    """The state reads idle until a start is done: a run that ends meanwhile must still stop what comes up."""
    w = wired()
    entered, go, real = threading.Event(), threading.Event(), w.host._start

    def slow_start(*args, **kwargs):
        entered.set()
        assert go.wait(5.0)
        return real(*args, **kwargs)

    w.host._start = slow_start
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(anyio.to_thread.run_sync, w.start_alone)
        assert await anyio.to_thread.run_sync(entered.wait, 5.0)
        assert w.host.state == "idle"
        stop = w.wiring.net_stop("run end")
        assert stop is not None
        threading.Timer(0.2, go.set).start()
        assert (await stop()).stopped
    assert w.host.state == "stopped" and w.wiring.net_stop("run end") is None


# ---------------------------------------------------------------------------- T24: any latch

async def test_t24_a_latch_from_a_thread_stops_the_fixture_from_a_helper_thread(wired) -> None:
    w = wired()
    w.gate._token = anyio.lowlevel.current_token()  # noqa: SLF001 - so the job latch hops onto this loop, as after any call
    w.start_alone()
    w.hold.clear()  # a slow join: the latch must not wait for it
    with anyio.fail_after(1.0):
        await anyio.to_thread.run_sync(w.gate.latch_from_thread, "x")
    await _until(lambda: bool(w.stops), 1.0)
    assert w.stops == [("latch", HELPER_NAME)] and w.host.state == "up"
    w.hold.set()
    await _until(lambda: w.host.state == "stopped" and not _helpers(), 3.0)
    assert w.latches == ["x"]


async def test_t24_an_unconfirmed_stop_is_one_helper_and_one_extra_latch(wired) -> None:
    w = wired()
    w.gate._token = anyio.lowlevel.current_token()  # noqa: SLF001
    w.start_alone()
    real = w.real_stop

    def unconfirmed(reason: str, timeout_s: float = 3.0) -> StopOutcome:
        w.stops.append((reason, threading.current_thread().name))
        real(reason, timeout_s)
        w.host.state = "stop_unconfirmed"
        return StopOutcome(False, "a thread did not join")

    w.host.stop = unconfirmed
    with anyio.fail_after(3.0):
        await anyio.to_thread.run_sync(w.gate.latch_from_thread, "x")
        await _until(lambda: len(w.latches) >= 2, 2.0)
        await _until(lambda: not _helpers(), 2.0)
    await anyio.sleep(0.2)
    assert w.latches == ["x", "net_stop_unconfirmed: a thread did not join"]
    assert w.guard.latch_calls == w.latches and w.stops == [("latch", HELPER_NAME)]


async def test_t24_a_latch_set_outside_this_process_is_seen_by_the_poll(wired) -> None:
    w = wired()
    await w.start_tool()
    write_pending("set by another process", console_state_dir("n1"), console_id="n1")
    await _until(lambda: w.host.state == "stopped", 2.0)
    assert w.latches == [] and [reason for reason, _ in w.stops] == ["latch"]


async def test_t24_listeners_run_when_the_run_note_fails_and_one_listener_never_breaks_the_next(wired) -> None:
    w = wired()
    later: list[str] = []

    def broken(_reason: str) -> None:
        raise RuntimeError("a broken listener")

    def no_note(_reason: str) -> None:
        raise OSError("disk")

    w.gate.add_latch_listener(broken)
    w.gate.add_latch_listener(later.append)
    w.wiring.console.run.note_latch = no_note
    w.start_alone()
    await w.gate.latch_from_task("n1", "catch_lost", "y")
    assert later == ["catch_lost: y"]
    await _until(lambda: w.host.state == "stopped", 3.0)


async def test_the_fixtures_own_stop_latches_with_the_reason_first_and_notes_its_lifetime(wired) -> None:
    w = wired()
    w.gate._token = anyio.lowlevel.current_token()  # noqa: SLF001
    await w.start_tool()
    await anyio.to_thread.run_sync(w.host._on_unconfirmed, "a handler did not end")  # noqa: SLF001 - what the tool passed to start
    assert w.guard.latch_calls == ["net_stop_unconfirmed: a handler did not end"]
    await _until(lambda: not _helpers() and w.host.state == "stopped", 3.0)  # that latch ends the fixture
    w.host._note({"event": "netfix", "what": "lifetime"})  # noqa: SLF001
    assert [line for line in w.transcript() if line.get("what") == "lifetime"]


async def test_a_transcript_that_cannot_be_written_never_raises_out_of_the_note(wired) -> None:
    w = wired()

    def broken(_entry: Any) -> None:
        raise OSError("disk")

    w.wiring.console.run.record = broken
    w.host._note({"event": "netfix", "what": "lifetime"})  # noqa: SLF001


# ---------------------------------------------------------------------------- T28: the emulator tool's console half

async def test_t28_the_console_half_of_an_emu_vs_hw_run_stops_the_fixture(tmp_path: Path, monkeypatch) -> None:
    rig, binding = make(tmp_path, monkeypatch)
    calls: list[str] = []

    def net_stop(reason: str):
        if calls:  # as the wiring's: nothing to stop after a confirmed stop
            return None

        async def stop() -> StopOutcome:
            calls.append(reason)
            return StopOutcome(True, "stopped")

        return stop

    rig.services.net_stop = net_stop
    out = await hw(rig, binding)
    assert out.cls is ResultClass.OK, out.text
    assert calls == ["recipe end"]


async def test_a_fixture_that_came_up_during_a_recipe_end_is_stopped_after_it(tmp_path: Path, monkeypatch) -> None:
    rig, binding = make(tmp_path, monkeypatch)
    asked: list[str] = []
    calls: list[str] = []

    def net_stop(reason: str):
        asked.append(reason)
        if len(asked) == 1:  # nothing was up when the end began
            return None

        async def stop() -> StopOutcome:
            calls.append(reason)
            return StopOutcome(True, "stopped")

        return stop

    rig.services.net_stop = net_stop
    out = await hw(rig, binding)
    assert out.cls is ResultClass.OK, out.text
    assert calls == ["recipe end"]


async def test_the_recipe_services_of_the_wiring_offer_the_wirings_stop(wired) -> None:
    from threeds_mcp.recipes.session import RecipeServices  # noqa: PLC0415

    w = wired()
    services = RecipeServices.from_wiring(w.wiring, w.gate, w.registry)
    assert services.net_stop("recipe end") is None
    w.start_alone()
    assert services.net_stop("recipe end") is not None


# ---------------------------------------------------------------------------- T23: a hand run's end

def _run_end(w: Wired):
    return w.registry._specs["n3ds_run_end"].fn  # noqa: SLF001


def _watch_order(w: Wired) -> list[list[str]]:
    """What the guard had been asked when each stop began."""
    seen: list[list[str]] = []
    held = w.host.stop

    def stop(reason: str, timeout_s: float = 3.0) -> StopOutcome:
        seen.append(list(w.guard.log))
        return held(reason, timeout_s)

    w.host.stop = stop
    return seen


async def test_t23_a_hand_run_end_stops_the_fixture_before_the_latch_is_read(wired) -> None:
    w = wired()
    w.start_alone()
    seen = _watch_order(w)
    out = await _run_end(w)(None, "UNPROVEN")
    assert out.cls is ResultClass.OK, out.text
    assert [reason for reason, _ in w.stops] == ["run end"] and w.host.state == "stopped"
    assert "status" not in seen[0]


async def test_t23_a_stop_that_is_not_confirmed_latches_and_refuses_pass(wired) -> None:
    w = wired()
    w.start_alone()

    def unconfirmed(reason: str, timeout_s: float = 3.0) -> StopOutcome:
        w.real_stop(reason, timeout_s)
        w.host.state = "stop_unconfirmed"
        return StopOutcome(False, "a thread did not join")

    w.host.stop = unconfirmed
    out = await _run_end(w)(None, "PASS")
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.LATCH_SET, out.text
    assert w.guard.latch_calls == ["net_stop_unconfirmed: a thread did not join"]
    assert w.wiring.console.run.current() is not None


async def test_t23_a_recipe_owned_run_is_not_touched(wired) -> None:
    w = wired()
    w.wiring.console.run.end("UNPROVEN", "")
    w.wiring.console.run.start("recipe-x", owner="recipe")
    w.start_alone()
    out = await _run_end(w)(None, "UNPROVEN")
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.BUSY, out.text
    assert w.stops == [] and w.host.state == "up"


async def test_t23_a_run_with_no_fixture_asks_for_no_stop(wired) -> None:
    w = wired()
    out = await _run_end(w)(None, "UNPROVEN")
    assert out.cls is ResultClass.OK and w.stops == []


# ---------------------------------------------------------------------------- a start that overlaps the run's end

async def _start_call(w: Wired, out: list[Any]) -> None:
    spec = next(s for s in w.wiring.specs if s.name == TOOL)
    out.append(await spec.fn(None, action="start", app="netfix", script="basic"))


async def test_a_start_during_the_run_end_leaves_no_fixture(wired) -> None:
    w = wired()
    real = w.guard.status

    async def slow_status():
        await anyio.sleep(0.6)
        return await real()

    w.guard.status = slow_status
    started: list[Any] = []
    ended: list[Any] = []

    async def end() -> None:
        ended.append(await _run_end(w)(None, "UNPROVEN"))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(end)
        await anyio.sleep(0.1)  # the end found no fixture and waits for the guard
        tasks.start_soon(_start_call, w, started)
    assert ended[0].cls is ResultClass.OK and started, ended[0].text
    assert w.wiring.console.run.current() is None
    assert w.host.state != "up", started[0].text


async def test_a_start_that_binds_after_the_run_closed_stops_itself(wired) -> None:
    w = wired()
    real = w.host.start

    def slow_start(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.4)
        return real(*args, **kwargs)

    w.host.start = slow_start
    started: list[Any] = []
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_start_call, w, started)
        await anyio.sleep(0.1)
        out = await _run_end(w)(None, "UNPROVEN")
    assert out.cls is ResultClass.OK, out.text
    assert w.host.state != "up", started[0].text
    assert started[0].reason is Reason.NET_NO_RUN, started[0].text


# ---------------------------------------------------------------------------- T25: the server's exit

@pytest.mark.parametrize("confirmed", [True, False], ids=["stopped", "unconfirmed"])
async def test_t25_the_server_exit_stops_the_fixture_first_and_goes_on(monkeypatch, confirmed: bool) -> None:
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig(LOOPBACK, "L+Y"))
    order: list[str] = []
    seen: dict[str, Any] = {}
    real_assemble = app.assemble_wiring

    def grab(wiring: Any, **kw: Any) -> Any:
        registry, gate = real_assemble(wiring, **kw)
        seen["wiring"] = wiring
        catch, jobs = wiring.shutdown_catch, wiring.shutdown_jobs

        async def shutdown_catch() -> None:
            order.append("catch")
            await catch()

        def shutdown_jobs(wait_s: float = 3.0) -> str | None:
            order.append("jobs")
            return jobs(wait_s)

        wiring.shutdown_catch, wiring.shutdown_jobs = shutdown_catch, shutdown_jobs
        return registry, gate

    async def refuse(*_a: Any) -> bool:
        return False

    async def serve_with_a_fixture(_server: Any) -> None:
        wiring = seen["wiring"]
        wiring.console.run.start("net")
        plan = scripts.load(default_recipes_dir() / "netfix" / "net" / "basic.toml")
        wiring.net_host.start(str(wiring.console.run.current().folder), plan, bind_host=LOOPBACK, peer=LOOPBACK, lifetime_s=60)
        real = wiring.net_host.stop

        def stop(reason: str, timeout_s: float = 3.0) -> StopOutcome:
            order.append(f"stop: {reason}")
            outcome = real(reason, timeout_s)
            return outcome if confirmed else StopOutcome(False, "a thread did not join")

        wiring.net_host.stop = stop

    monkeypatch.setattr(app, "assemble_wiring", grab)
    monkeypatch.setattr(app, "accept_calibration", refuse)
    monkeypatch.setattr(Registry, "serve_stdio", staticmethod(serve_with_a_fixture))
    await app._serve_async()  # noqa: SLF001
    assert order == ["stop: server exit", "catch", "jobs"]
    latched = read_latch(state_dir())
    assert latched is None if confirmed else "net_stop_unconfirmed: a thread did not join" in latched


async def test_t25_a_stop_that_cannot_even_be_asked_for_never_stops_the_rest_of_the_exit(monkeypatch, caplog) -> None:
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig(LOOPBACK, "L+Y"))
    order: list[str] = []

    async def refuse(*_a: Any) -> bool:
        return False

    async def nothing(_server: Any) -> None:
        return None

    def broken(_self: Any, _reason: str) -> None:
        raise RuntimeError("boom")

    real_jobs = Wiring.shutdown_jobs

    def shutdown_jobs(self: Any, wait_s: float = 3.0) -> str | None:
        order.append("jobs")
        return real_jobs(self, wait_s)

    monkeypatch.setattr(app, "accept_calibration", refuse)
    monkeypatch.setattr(Registry, "serve_stdio", staticmethod(nothing))
    monkeypatch.setattr(Wiring, "net_stop", broken)
    monkeypatch.setattr(Wiring, "shutdown_jobs", shutdown_jobs)
    await app._serve_async()  # noqa: SLF001
    assert order == ["jobs"] and "network fixture stop failed" in caplog.text


# ---------------------------------------------------------------------------- T26: the next server's recovery

@pytest.mark.parametrize("marker", [True, False], ids=["marker", "no-marker"])
async def test_t26_the_stale_run_of_a_dead_server_says_the_fixture_ended_with_it(tmp_path: Path, marker: bool) -> None:
    first = _store(tmp_path, pid=111)
    folder = Path(first.start("net").folder)
    if marker:
        (folder / "net").mkdir()
        (folder / "net" / "netfix.json").write_text("{}\n")
    crash(first)  # the server died: its lock is gone, its marker stays
    second = _store(tmp_path, pid=222)
    second.start("next")
    end = json.loads((folder / "transcript.jsonl").read_text().splitlines()[-1])
    assert end["verdict"] == "UNPROVEN" and end["recovered"] is True
    assert ("network fixture ended with the server" in end["reason"]) is marker


async def test_a_check_after_a_refused_run_end_fails(wired) -> None:
    """The run stays open when its end is refused, but the fixture is gone: a zero count then proves nothing."""
    w = wired()
    await w.start_tool()
    ended = await _run_end(w)(None, "PASS")
    assert ended.cls is not ResultClass.OK and w.host.state == "stopped", ended.text
    spec = next(s for s in w.wiring.specs if s.name == TOOL)
    out = await spec.fn(None, action="check", check={"service": "api", "count": {"op": "eq", "value": 0}})
    assert out.cls is ResultClass.FAILED and "run end" in out.text, out.text


async def test_the_fixtures_own_unconfirmed_stop_latches_as_network_fix(wired) -> None:
    w = wired()
    w.gate._token = anyio.lowlevel.current_token()  # noqa: SLF001
    seen: list[str] = []
    real = w.guard.latch

    async def latch(console_id: str, reason: str, *, cls: str = "other") -> bool:
        seen.append(cls)
        return await real(console_id, reason, cls=cls)

    w.guard.latch = latch
    await anyio.to_thread.run_sync(w.wiring.net_unconfirmed, "a handler did not end")
    assert seen == ["network_fix"]
