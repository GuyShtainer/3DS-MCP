"""The one live screen of the server (PLAN 5.4): which stream runs, and the never-both rule.

The hub owns at most one ``StreamSession`` (the built-in stream, ``source="rosalina"``) and knows whether an NTR-HR stream was
started by the Mac (``source="ntr"``). The two never run together: starting one while the other runs is REFUSED and nothing is
sent. The NTR receiver is not built here (PLAN X3: ``docs/phase2/stream/PLAN.md`` keeps owning it); it plugs in as
``ntr_starter`` / ``ntr_stopper``, and without one ``source="ntr"`` is REFUSED ``ntr_unavailable``. The hub only knows what the
Mac started: it never probes the console for an NTR that a person started by hand.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from threeds_mcp.link import frames
from threeds_mcp.link.client import LinkTarget, ResultKind, Settled, _ok, _refused
from threeds_mcp.link.livefiles import LiveFiles
from threeds_mcp.link.stream import StreamSession

SOURCES = ("rosalina", "ntr")
STOP_LOCK_S = 2.0  # real seconds a stop waits behind a start before it gives up (PLAN 9.3: no FAILED deadline after the fact)


class StreamHub:
    """``target`` returns the ``LinkTarget`` or None (no key stored). ``session_factory`` builds the session (a test passes one
    with a short silence limit). ``live_dir`` is the folder of this console that the newest picture of each screen is written
    to while a stream runs (``link/livefiles.py``); None writes nothing."""

    def __init__(
        self,
        target: Callable[[], LinkTarget | None],
        *,
        session_factory: Callable[[LinkTarget], StreamSession] = StreamSession,
        ntr_starter: Callable[[], Settled] | None = None,
        ntr_stopper: Callable[[], Settled] | None = None,
        live_dir: Path | None = None,
    ) -> None:
        self._target = target
        self._factory = session_factory
        self._live_dir = live_dir
        self._ntr_starter, self._ntr_stopper = ntr_starter, ntr_stopper
        self._session: StreamSession | None = None
        self.ntr_running = False
        self._lock = threading.Lock()  # start and stop never interleave: n3ds_stream_stop is a SAFETY tool and may run beside a start

    @property
    def session(self) -> StreamSession | None:
        """The newest built-in session, in whatever state it ended up (None before the first start)."""
        return self._session

    def live(self) -> StreamSession | None:
        """The built-in session while it runs, else None."""
        found = self._session
        return found if found is not None and found.state == "running" else None

    def start(self, source: str = "rosalina", *, screens: int = frames.SCREEN_TOP, quality: int = 2, scale: int = 1,
              max_fps: int = 0, pin: int = 0) -> Settled:  # fmt: skip
        """Start a stream (under the hub lock, so a stop cannot land between the checks and the send). REFUSED ``bad_argument`` (unknown source), ``stream_running`` (NTR asked while the built-in stream runs),
        ``ntr_running`` (built-in asked while NTR runs), ``ntr_unavailable``, ``already_running``, and the session's own results."""
        if source not in SOURCES:
            return _refused("bad_argument", "source is rosalina or ntr")
        with self._lock:
            return self._start_locked(source, screens, quality, scale, max_fps, pin)

    def _start_locked(self, source: str, screens: int, quality: int, scale: int, max_fps: int, pin: int) -> Settled:
        if source == "ntr":
            if self.live() is not None:
                return _refused("stream_running", "the built-in stream runs; stop it first: the two streams never run together")
            if self.ntr_running:
                return _refused("already_running", "the NTR stream is already running")
            if self._ntr_starter is None:
                return _refused("ntr_unavailable", "the NTR-HR receiver is not part of this build")
            settled = self._ntr_starter()
            self.ntr_running = settled.kind in (ResultKind.OK, ResultKind.UNKNOWN)  # an UNKNOWN start may be running
            return settled
        if self.ntr_running:
            return _refused("ntr_running", "the NTR stream runs; stop it first: the two streams never run together")
        if self.live() is not None:
            return _refused("already_running", "a stream is already running; stop it first")
        target = self._target()
        if target is None:
            return _refused("not_paired", "no link key is stored; install the fork and pair first")
        if self._session is not None:
            self._session.stop()
        self._session = self._factory(target)
        if self._live_dir is not None:
            self._session.live_files = LiveFiles(self._live_dir)
        return self._session.start(screens, quality, scale, max_fps, pin)

    def stop(self) -> Settled:
        """Stop whichever stream the Mac started. OK also when none runs. A start that is still connecting holds the lock: after
        ``STOP_LOCK_S`` the stop sends nothing and is REFUSED ``start_in_progress`` (call it again when the start returns)."""
        if not self._lock.acquire(timeout=STOP_LOCK_S):
            return _refused("start_in_progress", "a stream start is connecting; nothing was sent; call n3ds_stream_stop again when it returns")
        try:
            return self._stop_locked()
        finally:
            self._lock.release()

    def _stop_locked(self) -> Settled:
        if self.ntr_running:
            settled = self._ntr_stopper() if self._ntr_stopper is not None else _ok("not_running", "the NTR stream is marked stopped")
            self.ntr_running = False
            return settled
        if self._session is None:
            return _ok("not_running", "no stream was running")
        return self._session.stop()
