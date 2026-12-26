"""B5 N3b2: the places outside the tool that end the network fixture (plan rows T24, T28's ``emu_bind`` case).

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
from tests.test_emu_bind_run import hw, make
from tests.test_netfix_steps import _facade
from threeds_mcp.config import ConsoleConfig, console_state_dir, state_dir, write_console_config
from threeds_mcp.manifests import default_recipes_dir
from threeds_mcp.netfix import script as scripts
from threeds_mcp.netfix.api import StopOutcome
from threeds_mcp.netfix.host import HELPER_NAME
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.latchfiles import write_pending
from threeds_mcp.server.results import ResultClass
from threeds_mcp.server.wiring import build_wiring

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
