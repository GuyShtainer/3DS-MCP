"""One claim of the console by the guard app (GUI-SITTING-PLAN section 3).

A ``Claim`` holds everything that lives from taking the console to letting it go: the engines, their senders, the socket
server, the ticks, the window lock and the cards. It is thrown away at let go and a new one is made; the process lives on.
"""

from __future__ import annotations

import atexit
import socket
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from threeds_mcp.config import ConfigError, state_dir
from threeds_mcp.guard import TAKEOVER_S, GuardEngine, GuardServer, is_neutral, listener_mode
from threeds_mcp.guardapp import words
from threeds_mcp.unattended import controlcmd, windowlock
from threeds_mcp.unattended.keeper import RETRY_SEND_S, KeeperTicker

SLEPT_S = 1.0  # the sleep clock ahead of the tick clock by this much: the machine slept


class _Sender:
    """A console's sender that remembers whether the last packet it was given was neutral and did leave."""

    def __init__(self, send: Callable[[bytes], None]) -> None:
        self._send = send
        self.neutral_left = False

    def __call__(self, packet: bytes) -> None:
        self.neutral_left = False
        self._send(packet)
        self.neutral_left = is_neutral(packet)


class HostTicker(KeeperTicker):
    """The keeper's ticker (a sleep during a play aborts and latches), which also ends the time after any sleep."""

    def __init__(self, engine: GuardEngine, clock: Callable[[], float], sleep_clock: Callable[[], float]) -> None:
        super().__init__(engine, clock, sleep_clock)
        self._seen = self._read()

    def step(self, now: float) -> bool:
        before = self._seen[0]
        asleep_before = self._seen[1]
        self._seen = self._read()
        if (self._seen[1] - asleep_before) - (self._seen[2] - before) > SLEPT_S:
            self.engine.end_lease()
        return super().step(now)


class Claim:
    """The engines and cards of one claim, not yet claimed until ``take``."""

    def __init__(self, parts: Any, sock_path: Path) -> None:
        """``parts`` is the host's ``HostParts``. Raises ``ConfigError`` for two consoles on one host."""
        self.parts = parts
        self.sock_path = sock_path
        served = parts.consoles()
        if len({entry[1].strip().rstrip(".").casefold() for entry in served}) != len(served):
            raise ConfigError("two consoles resolve to one host (console_host_duplicate)")
        self._udps: list[socket.socket] = []
        self._senders: list[_Sender] = []
        engine: GuardEngine | None = None
        for ident, address, port, folder in served:
            send, udp = parts.sender(address, port)
            self._udps.append(udp)
            sender = _Sender(send)
            self._senders.append(sender)
            if engine is None:
                engine = GuardEngine(sender, parts.clock, parts.wall, host=address, console_id=ident, state=folder)
            else:
                engine.add_console(ident, sender, address, folder or state_dir())
        assert engine is not None
        engine.front = words.APP
        self.engine = engine
        self.cards = parts.cards(engine)
        self.server: GuardServer | None = None
        self._lock_fd: int | None = None
        self.ticker: HostTicker | None = None
        self._tick_thread: threading.Thread | None = None
        self.tick_stop = threading.Event()
        self.asked: dict[int, Any] = {}  # questions seen waiting, by identity
        self._sends: dict[str, tuple[int, int, float | None]] = {}  # id -> (sent, errors, when the last one failed)

    @property
    def claimed(self) -> bool:
        return self.server is not None

    def take(self, *, take_over: bool) -> bool:
        """Take the socket and the window lock in ``run_guard``'s order, then neutral and the ticks. False: nothing is held."""
        server = GuardServer(self.engine, self.sock_path, question_s=self.parts.question_s)
        lock = windowlock.lock_path(self.sock_path)
        try:
            if take_over:
                answered = listener_mode(self.sock_path) is not None
                self._lock_fd = windowlock.take(lock)  # the keeper steps aside and removes its socket file
                deadline = time.monotonic() + TAKEOVER_S
                while (self.sock_path.exists() and time.monotonic() < deadline
                       and (answered or windowlock.held(controlcmd.keeper_lock(self.sock_path)))):  # fmt: skip
                    time.sleep(0.05)
                server.start()
                for member in self.engine.all_engines():
                    member.load_latch()  # a latch the keeper wrote while these engines were made
            else:
                server.start()  # claim the socket FIRST: a second guard must disturb nothing
                try:
                    self._lock_fd = windowlock.take(lock)
                except OSError as exc:
                    print(f"host: the window lock cannot be taken (error {exc.errno}); going on", file=sys.stderr)
        except (RuntimeError, OSError) as exc:
            print(f"host: the console was not claimed ({type(exc).__name__})", file=sys.stderr)
            self._release_lock()
            return False
        self.server = server
        atexit.register(self.engine.shutdown_neutral)
        self.engine.neutral_burst()  # neutral on start
        self.ticker = HostTicker(self.engine, self.parts.clock, self.parts.sleep_clock)
        self._tick_thread = threading.Thread(target=self.ticker.run, args=(self.tick_stop,), name="host-ticks")
        self._tick_thread.start()
        return True

    def retry_failed_sends(self) -> None:
        """While nobody plays on it, ask again for neutral on a console whose last send failed, as the keeper does."""
        now = self.parts.clock()
        for engine in self.engine.all_engines():
            sent, errors, failed = self._sends.get(engine.console_id, (0, 0, None))
            if engine.send_errors > errors:
                failed = now
            elif engine.packets_sent > sent:
                failed = None
            if failed is not None and now - failed >= self.parts.retry_s and self.engine.lease_remaining() is None:
                engine.neutral_if_idle()
                failed = now
            self._sends[engine.console_id] = (engine.packets_sent, engine.send_errors, failed)

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            windowlock.release(self._lock_fd)
            self._lock_fd = None

    def release(self) -> bool:
        """Neutral as the last packet, then the socket, then the lock. True when the last packets left as neutral."""
        neutral_sent = True  # nothing was claimed: nothing of ours can be held
        try:
            if self.server is not None:
                self.tick_stop.set()
                if self._tick_thread is not None and self._tick_thread.is_alive():
                    self._tick_thread.join(1)
                try:
                    self.engine.end_lease()
                    self.engine.shutdown_neutral()  # the last packets this claim ever sends are neutral
                    neutral_sent = all(sender.neutral_left for sender in self._senders)
                finally:
                    server, self.server = self.server, None
                    assert server is not None
                    server.close()
                    atexit.unregister(self.engine.shutdown_neutral)
        finally:
            self._release_lock()  # only now: the keeper claims the socket as soon as it is free
            for udp in self._udps:
                udp.close()
        return neutral_sent


__all__ = ["Claim", "HostTicker", "RETRY_SEND_S"]
