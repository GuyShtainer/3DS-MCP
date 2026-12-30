"""The screens window kept live (``screenswindow/feed.py``) and the gate's half of giving way. A scripted console on the
loopback and a clock the test moves: no real console, server or window."""

import select
import struct
import threading

import pytest

from tests.fakes.clock import FakeClock
from tests.link._shared import KEY
from tests.link.scripted import ScriptedConsole
from tests.link.test_stream import _real_payload, wait_until
from tests.server_helpers import build
from tests.test_screenswindow import FakeParts
from threeds_mcp import consoles, screenswindow
from threeds_mcp.input import input_specs
from threeds_mcp.link import frames
from threeds_mcp.link.client import LinkTarget
from threeds_mcp.link.stream import StreamSession
from threeds_mcp.link.streamhub import StreamHub
from threeds_mcp.screenswindow import feed
from threeds_mcp.server import gate as gate_module
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.registry import Kind, ToolSpec
from threeds_mcp.server.results import ok


class Console:
    """Takes every STREAM_START, sends one frame and serves until it is told to ``drop`` or to say the console is quiet."""

    def __init__(self):
        self.asked, self.ends = [], []
        self.scripted = ScriptedConsole(KEY, self._scenario)

    def _scenario(self, conn):
        start = conn.read_frame()
        end = {"how": None}
        self.asked.append(tuple(start.payload[:4]))  # screens, quality, scale, max fps
        self.ends.append(end)
        conn.ok()
        conn.send(frames.T_FRAME, _real_payload(), 0)
        while not self.scripted.stopping.is_set():
            if end["how"] == "drop":
                return
            if end["how"] == "quiet":
                conn.send(frames.T_FRAME, struct.pack("<HI", frames.ErrorCode.BUSY, 0), frames.STREAM_F_STOPPED)
                end["how"] = "drop"
            elif select.select([conn.sock], [], [], 0.02)[0] or conn.buffer:
                if conn.read_frame().type == frames.T_BYE:
                    return
                conn.ok()


class Rig:
    def __init__(self, folder):
        self.console, self.clock, self.in_use = Console(), FakeClock(), False
        self.hub = StreamHub(lambda: LinkTarget("127.0.0.1", KEY, self.console.scripted.port),
                             session_factory=lambda t: StreamSession(t, silence_s=20.0), live_dir=folder)  # fmt: skip
        self.feed = feed.Feed(self.hub, lambda: self.in_use, clock=self.clock.mono)

    def step(self, seconds=0.0):
        self.clock.advance(seconds)
        self.feed.step()

    def lose(self, after, how="drop"):
        self.console.ends[-1]["how"] = how
        assert wait_until(lambda: self.hub.live() is None)
        self.step(after)

    def close(self):
        self.feed.close()
        self.console.scripted.stop()


@pytest.fixture
def rig(tmp_path):
    made = Rig(tmp_path / "live")
    yield made
    made.close()


def settings(mode):
    screens, scale, fps = feed.MODES[mode]
    return (screens, feed.QUALITY, scale, fps)


def test_a_stream_lost_after_a_long_run_comes_back_as_it_was(rig):
    rig.step()
    rig.lose(after=feed.QUICK_S + 1)
    rig.step(0.5)
    assert len(rig.console.asked) == 1  # not at once
    rig.step(0.6)
    assert rig.console.asked == [settings(0), settings(0)] and rig.hub.live() is not None


def test_quick_losses_step_down_and_the_wait_grows_to_its_bound(rig):
    rig.step()
    for waited in (1, 2, 4, 8, feed.BACKOFF_MAX_S, feed.BACKOFF_MAX_S):
        rig.lose(after=3)
        seen = len(rig.console.asked)
        rig.step(waited - 0.1)
        assert len(rig.console.asked) == seen, waited
        rig.step(0.2)
        assert len(rig.console.asked) == seen + 1, waited
    last = len(feed.MODES) - 1
    assert rig.console.asked == [settings(min(n, last)) for n in range(7)]


def test_a_steady_stream_goes_back_to_the_best_picture(rig):
    rig.step()
    rig.lose(after=3)
    rig.step(1)
    rig.step(feed.STEADY_S - 2)
    assert rig.console.asked == [settings(0), settings(1)]
    rig.step(3)
    rig.step()
    assert rig.console.asked == [settings(0), settings(1), settings(0)] and rig.hub.live() is not None


def test_a_console_told_to_be_quiet_is_not_taken_for_a_weak_link(rig):
    rig.step()
    rig.lose(after=3, how="quiet")
    rig.step(1)
    assert rig.console.asked == [settings(0), settings(0)]


def test_it_steps_aside_while_the_lock_says_the_link_is_in_use(rig, tmp_path):
    lock = MachineLock(tmp_path / "state")
    rig.feed = feed.Feed(rig.hub, lambda: feed.link_in_use(tmp_path / "state"), clock=rig.clock.mono)
    rig.step()
    assert rig.hub.live() is not None
    assert lock.acquire() is None
    rig.step()
    assert rig.hub.live() is None
    rig.step(600)
    assert len(rig.console.asked) == 1
    lock.mark(False)  # the server still holds the console; no tool needs the link
    rig.step(0.1)
    assert len(rig.console.asked) == 1  # a moment is left between tool calls
    rig.step(feed.RESUME_S)
    assert rig.console.asked == [settings(0), settings(0)]
    lock.release()


def test_no_stream_yet_is_said_once_and_tried_again_later():
    lines, asked, clock = [], [], FakeClock()
    hub = StreamHub(lambda: asked.append(1))  # no stored key: nothing is sent
    one = feed.Feed(hub, lambda: False, clock=clock.mono, say=lines.append)
    for _ in range(40):
        one.step()
        clock.advance(1)
    assert 3 < len(asked) < 10 and len(lines) == 1 and "not_paired" in lines[0]


# ---- the gate's half ------------------------------------------------------------------------------------------------
@pytest.mark.anyio
@pytest.mark.parametrize("stays", [False, True])
async def test_a_tool_takes_the_link_for_its_call_and_an_input_tool_does_not(monkeypatch, stays):
    seen = []

    async def n3ds_t_tool(session):
        seen.append(feed.link_in_use(harness.gate.directory))
        return ok("done")

    if stays:
        monkeypatch.setattr(gate_module, "VIEW_STAYS", frozenset({"n3ds_t_tool"}))
    harness = build(specs=[ToolSpec("n3ds_t_tool", n3ds_t_tool, Kind.CONSOLE, "test", ToolBudget.of(4.0))])
    try:
        await harness.call("n3ds_t_tool")
        await harness.call("n3ds_t_tool")  # the second call finds the lock already held
        assert seen[-1] is not stays
        assert harness.gate.lock.held and not feed.link_in_use(harness.gate.directory)  # held, the link free again
        harness.gate.view_probe = lambda: True  # this server's own stream runs
        harness.gate.refresh_view()
        assert feed.link_in_use(harness.gate.directory)
    finally:
        harness.gate.lock.release()


def test_the_tools_that_leave_the_view_on_are_the_input_tools_and_the_screen():
    assert gate_module.VIEW_STAYS - {"n3ds_screen"} == gate_module.INPUT_TOOLS <= {spec.name for spec in input_specs()}


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---- the command ----------------------------------------------------------------------------------------------------
def test_start_runs_one_feed_for_the_chosen_console_and_stop_ends_it(isolated_env, monkeypatch):
    monkeypatch.setattr(consoles, "audit", lambda: consoles.Audit(("n1", "n2"), ()))
    fake = FakeParts()
    assert screenswindow.main("start", fake.parts, console_id="n2") == 0
    assert fake.started[1][0][1:] == ["-m", "threeds_mcp", "screens", "feed", "--console", "n2"]
    again = FakeParts(f"  41 {screenswindow.app_exe()}\n  44 /x/python -m threeds_mcp screens feed --console n2\n")
    assert screenswindow.main("start", again.parts, console_id="n2") == 0 and again.started == []
    assert screenswindow.main("stop", again.parts) == 0 and [pid for pid, _ in again.killed] == [41, 44]


def test_start_without_a_name_feeds_every_enabled_console_once(isolated_env, monkeypatch):
    """Red when only the first console gets a feed, or one that has a feed gets a second."""
    monkeypatch.setattr(consoles, "audit", lambda: consoles.Audit(("n1", "n2", "o1"), ()))
    fake = FakeParts(f"  41 {screenswindow.app_exe()}\n  44 /x/python -m threeds_mcp screens feed --console n2\n")
    assert screenswindow.main("start", fake.parts) == 0
    assert [argv[-1] for argv, _ in fake.started] == ["n1", "o1"]


def test_no_feed_for_a_console_that_is_not_enabled(isolated_env, monkeypatch):
    monkeypatch.setattr(consoles, "audit", lambda: consoles.Audit(("n1",), ()))
    fake = FakeParts()
    assert screenswindow.main("start", fake.parts, console_id="n2") == 0 and len(fake.started) == 1  # the window only
    assert screenswindow.main("feed", fake.parts, console_id="n2") == 1
