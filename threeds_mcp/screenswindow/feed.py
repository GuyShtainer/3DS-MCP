"""Keeps one console's stream on for the screens window, with no fixed end (``3ds-mcp screens feed``).

It restarts a stream that ends, waits longer after each failure (at most ``BACKOFF_MAX_S``), takes lighter settings after a
stream that did not last and goes back to the best ones after a steady time. It gives way: while the holder of the console's
machine lock says it wants the link (``in_use``, ``server/machinelock.py``), the stream is stopped. ``n3ds_quiet`` needs
nothing here: the console itself ends the stream and refuses a new one until the time is up.

A stream is all it asks for: no input, no grant, no latch read or written. What it prints holds words and codes only.
"""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path

from threeds_mcp.config import console_state_dir
from threeds_mcp.link import frames
from threeds_mcp.link.client import default_link_target
from threeds_mcp.link.livefiles import FOLDER_NAME
from threeds_mcp.link.stream import StreamSession
from threeds_mcp.link.streamhub import StreamHub
from threeds_mcp.server.machinelock import MachineLock

BOTH = frames.SCREEN_TOP | frames.SCREEN_BOTTOM
QUALITY = 1  # med
MODES = ((BOTH, 1, 6), (BOTH, 2, 8), (frames.SCREEN_TOP, 1, 4))  # (screens, scale, max fps), best first
QUICK_S = 60.0  # a stream that ends sooner than this did not last: the next one is lighter
STEADY_S = 300.0  # this long after stepping down, a stream that still runs is swapped for the best one
RESUME_S = 2.0  # the link stays free this long before the stream comes back, so a row of tool calls is one pause
BACKOFF_MAX_S = 10.0
BAD_KEY_WAIT_S = 60.0  # a refused key is not asked again and again
POLL_S = 0.25
WINDOW_CHECK_S = 2.0


def link_in_use(state_folder: Path) -> bool:
    """True while a live process holds the console's machine lock and has not said the link is free."""
    holder = MachineLock(state_folder).holder()
    return holder is not None and holder.in_use


def _backoff(times: int) -> float:
    return min(2.0 ** min(times - 1, 10), BACKOFF_MAX_S)


class Feed:
    """One look at a time: ``step`` starts, stops or leaves the hub's stream as things stand now."""

    def __init__(self, hub: StreamHub, in_use: Callable[[], bool], *, clock: Callable[[], float] = time.monotonic,
                 say: Callable[[str], None] = lambda line: None) -> None:  # fmt: skip
        self._hub, self._in_use, self._clock, self._say = hub, in_use, clock, say
        self.mode = 0
        self._session: StreamSession | None = None  # the stream this feed started and believes to run
        self._started = self._lowered = self._next = 0.0
        self._quick = self._failed = 0  # streams in a row that did not last; starts in a row that did not hold
        self._said = ""

    def step(self) -> None:
        now = self._clock()
        if self._in_use():
            if self._session is not None:
                self._say("stepping aside: a tool needs the console")
                self.close()
            self._failed, self._next = 0, now + RESUME_S
        elif self._session is not None:
            self._watch(now)
        elif now >= self._next:
            self._start(now)

    def close(self) -> None:
        """Stop this feed's stream, if it has one."""
        if self._session is not None:
            self._hub.stop()
            self._session = None

    def _watch(self, now: float) -> None:
        session = self._session
        if session.state == "running":
            if self.mode and now - self._lowered >= STEADY_S:
                self._say("steady: back to the best picture")
                self.close()
                self.mode, self._next = 0, now
            return
        self._session = None
        lived = now - self._started
        last = session.records()[-1:]
        quiet = bool(last) and last[0].kind == "stopped" and last[0].code == frames.ErrorCode.BUSY  # n3ds_quiet, not a weak link
        if lived < QUICK_S and not quiet:
            self._quick += 1
            if self.mode < len(MODES) - 1:
                self.mode += 1
            self._lowered = now
        else:
            self._quick = 0
        self._next = now + _backoff(max(self._quick, 1))
        self._say(f"the stream ended after {lived:.0f} s ({session.state}); next setting {self.mode}")

    def _start(self, now: float) -> None:
        screens, scale, fps = MODES[self.mode]
        try:
            settled = self._hub.start(screens=screens, quality=QUALITY, scale=scale, max_fps=fps)
            code = settled.code
        except Exception as exc:  # noqa: BLE001 - the feed outlives a broken console file; only the type: a message can name the host
            code = type(exc).__name__
        session = self._hub.live()
        if session is None:
            self._failed += 1
            self._next = self._clock() + (BAD_KEY_WAIT_S if code == "bad_key" else _backoff(self._failed))
            if code != self._said:
                self._say(f"no stream yet ({code}); trying again")
                self._said = code
            return
        self._session, self._started, self._failed, self._said = session, now, 0, ""
        self._say(f"the stream is on, setting {self.mode}")


def run(console_id: str, window_open: Callable[[], bool]) -> int:
    """Feed ``console_id``'s window until the window is gone or the process is told to end. Returns 0."""
    ending = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda *_: ending.set())
    folder = console_state_dir(console_id)
    hub = StreamHub(lambda: default_link_target(console_id), live_dir=folder / FOLDER_NAME)
    feed = Feed(hub, lambda: link_in_use(folder), say=lambda line: print(time.strftime("%H:%M:%S"), line, flush=True))
    checked = float("-inf")
    try:
        while not ending.is_set():
            if time.monotonic() - checked >= WINDOW_CHECK_S:
                checked = time.monotonic()
                try:
                    if not window_open():
                        break
                except Exception as exc:  # noqa: BLE001 - a failed look at the process table is not a closed window
                    print(f"the window could not be looked for ({type(exc).__name__})", flush=True)
            feed.step()
            ending.wait(POLL_S)
    finally:
        feed.close()
    return 0
