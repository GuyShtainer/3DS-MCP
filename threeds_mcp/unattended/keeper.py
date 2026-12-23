"""The keeper: the guard engine with rules instead of a person, for every paired console, with no terminal
(UNATTENDED-PLAN revision 4, 3.1, 3.2 point 1).

``run_keeper`` is the whole program. ``Keeper`` is one life of it: ``build`` makes the engines new from disk, ``serve``
claims the socket and starts, ``close`` ends neutral and frees the socket. Log lines go to stderr with a time and never
hold an address, a folder or a title id.
"""

from __future__ import annotations

import atexit
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from threeds_mcp.config import console_state_dir, ir_port, read_console_config
from threeds_mcp.consoles import audit, host_of
from threeds_mcp.guard import (
    EXIT_ALREADY_RUNNING,
    GuardEngine,
    GuardServer,
    Ticker,
    _host_key,
    make_udp_sender,
)
from threeds_mcp.unattended.peer import read_peer
from threeds_mcp.unattended.policy import Policy, PolicyError, load_installed, read_gateway_mac
from threeds_mcp.unattended.rules import Peer, PolicyRules

EXIT_STOPPED = 0
EXIT_TICK_FAILED = 1
EXIT_NOT_STARTED = 2  # no valid policy, or no console
ROUTER_REFRESH_S = 30.0  # well under GATEWAY_MAX_AGE_S
RETRY_SEND_S = 10.0  # of the sleep clock
LOOP_S = 0.1
_CAFFEINATE = "/usr/bin/caffeinate"
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

Sender = tuple[Callable[[bytes], None], socket.socket]


def log(text: str) -> None:
    """One timed line on stderr."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 3ds-mcp keeper: {text}", file=sys.stderr, flush=True)


# --- the real sources ------------------------------------------------------------


def installed_policy() -> Policy:
    """The installed policy, judged for today."""
    return load_installed(today=date.today())


def paired_consoles() -> dict[str, str]:
    """``{id: host}`` of the enabled paired consoles that ``audit`` gives a slot."""
    return {ident: host for ident in audit().slots if (host := host_of(ident)) is not None}


def menu_combo(console_id: str) -> str:
    """The menu combo text of that console's ``console.toml``."""
    return read_console_config(console_id=console_id).combo


def udp_sender(host: str) -> Sender:
    """A sender to the console's input port."""
    return make_udp_sender(host, ir_port(host))


def sleep_seconds() -> float:
    """Seconds that go on while the machine sleeps (Linux: BOOTTIME; macOS: MONOTONIC_RAW)."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC_RAW))


def keep_awake() -> None:
    """On a Mac, hold off idle sleep for as long as this process lives. Raises OSError when it cannot start."""
    if sys.platform != "darwin":
        return
    subprocess.Popen([_CAFFEINATE, "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)  # fmt: skip


@dataclass
class KeeperParts:
    """Every source and effect of the keeper; the defaults are the real ones.

    ``load()`` is read at every use; ``consoles()`` gives ``{id: host}``; ``folder(id)`` is a console's state folder;
    ``read_mac(host)`` reads the router; ``combo(id)`` is the menu combo text; ``sender(host)`` returns ``(send,
    socket)``; ``clock`` times the ticks; ``sleep_clock`` must go on during sleep; ``peer_of(conn)`` says who connected;
    ``start_awake()`` keeps the machine up; ``stop`` ends ``run_keeper``.
    """

    load: Callable[[], Policy] = installed_policy
    consoles: Callable[[], Mapping[str, str]] = paired_consoles
    folder: Callable[[str], Path] = console_state_dir
    read_mac: Callable[[str], str] = read_gateway_mac
    combo: Callable[[str], str] = menu_combo
    sender: Callable[[str], Sender] = udp_sender
    clock: Callable[[], float] = time.monotonic
    sleep_clock: Callable[[], float] = sleep_seconds
    wall: Callable[[], float] = time.time
    peer_of: Callable[[socket.socket], Peer | None] = read_peer
    start_awake: Callable[[], None] = keep_awake
    stop: threading.Event = field(default_factory=threading.Event)


# --- the keeper ------------------------------------------------------------------


class AlreadyRunning(Exception):
    """The socket could not be claimed; nothing was sent."""


class _WatchedSend:
    """A console's sender that remembers whether its last send failed; the error still reaches the engine."""

    def __init__(self, send: Callable[[bytes], None], sleep_clock: Callable[[], float]) -> None:
        self._send = send
        self._sleep_clock = sleep_clock
        self.failed_at: float | None = None  # sleep clock of the last send, when it failed
        self.error: int | None = None

    def __call__(self, packet: bytes) -> None:
        try:
            self._send(packet)
        except OSError as exc:
            self.error, self.failed_at = exc.errno, self._sleep_clock()
            raise
        self.failed_at = None


class Keeper:
    """One life of the keeper on ``sock_path``. ``engine`` and ``server`` are None until ``build`` succeeds."""

    def __init__(self, sock_path: Path, parts: KeeperParts) -> None:
        self.sock_path = Path(sock_path)
        self.parts = parts
        self.engine: GuardEngine | None = None
        self.server: GuardServer | None = None
        self.rules: PolicyRules | None = None
        self._udps: list[socket.socket] = []
        self._watched: dict[str, _WatchedSend] = {}
        self._said: set[tuple[str, int | None]] = set()
        self._claimed = False
        self._stop = threading.Event()
        self._ticker: Ticker | None = None
        self._tick_thread: threading.Thread | None = None

    @property
    def error(self) -> BaseException | None:
        """Why the tick thread failed, or None."""
        return None if self._ticker is None else self._ticker.error

    def build(self) -> bool:
        """Make the engines new from disk (each reads its latch); False when there is no console to serve. Sends nothing.

        Two ids on one host are both left out.
        """
        parts = self.parts
        consoles = dict(parts.consoles())
        uses = Counter(_host_key(host) for host in consoles.values())
        served = []
        for ident in sorted(consoles):
            if uses[_host_key(consoles[ident])] > 1:
                log(f"{ident} shares its host with another console; it is left out")
            else:
                served.append((ident, consoles[ident]))
        if not served:
            return False
        self.rules = PolicyRules(load=parts.load, consoles=parts.consoles, folder=parts.folder, read_mac=parts.read_mac,
                                 combo=parts.combo, sleep_clock=parts.sleep_clock, uid=os.getuid())  # fmt: skip
        engine: GuardEngine | None = None
        self._watched = {}
        for ident, host in served:
            send, udp = parts.sender(host)
            self._udps.append(udp)
            watched = self._watched[ident] = _WatchedSend(send, parts.sleep_clock)
            if engine is None:
                engine = GuardEngine(watched, parts.clock, parts.wall, host=host, state=parts.folder(ident),
                                     console_id=ident, rules=self.rules)  # fmt: skip
            else:
                engine.add_console(ident, watched, host, parts.folder(ident))
        assert engine is not None
        self.engine = engine
        self.server = GuardServer(engine, self.sock_path, peer_of=parts.peer_of)
        return True

    def serve(self) -> None:
        """Claim the socket, send neutral, start the ticks and the router reads; returns at once. Call ``close`` after.

        Raises ``AlreadyRunning`` when the socket is taken or cannot be made: no packet has been sent then.
        """
        assert self.engine is not None and self.server is not None and self.rules is not None, "build first"
        try:
            self.server.start()  # claim the socket FIRST: a second guard must disturb nothing
        except (RuntimeError, OSError) as exc:
            raise AlreadyRunning(type(exc).__name__) from exc
        self._claimed = True
        self._stop = threading.Event()
        atexit.register(self.engine.shutdown_neutral)
        self.engine.neutral_burst()  # neutral on start
        self._ticker = Ticker(self.engine, self.parts.clock)
        self._tick_thread = threading.Thread(target=self._ticker.run, args=(self._stop,), name="keeper-ticks")
        self._tick_thread.start()
        threading.Thread(target=self._read_router, args=(self.rules, self._stop), name="keeper-router", daemon=True).start()

    def _read_router(self, rules: PolicyRules, stop: threading.Event) -> None:
        """At once, then every ``ROUTER_REFRESH_S``. A failure is logged; the kept address grows old by itself."""
        while not stop.is_set():
            try:
                rules.refresh_gateway()
            except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, read again later
                log(f"the router could not be read ({type(exc).__name__})")
            stop.wait(ROUTER_REFRESH_S)

    def retry_failed_sends(self) -> None:
        """Ask again for neutral on a console whose last send failed (macOS may still be asking about the local
        network). That console only, and never while it plays."""
        assert self.engine is not None
        for ident, watched in self._watched.items():
            failed_at = watched.failed_at
            if failed_at is None:
                continue
            if (ident, watched.error) not in self._said:
                self._said.add((ident, watched.error))
                log(f"cannot send to {ident} (error {watched.error}): if macOS asks about the local network, "
                    "answer Allow; else the console is off")  # fmt: skip
            member = self.engine.member(ident)
            if member is not None and self.parts.sleep_clock() - failed_at >= RETRY_SEND_S:
                member.neutral_if_idle()

    def close(self) -> None:
        """Stop, end neutral and free the socket. Safe to call twice, and after a ``serve`` that claimed nothing."""
        try:
            if self._claimed:
                self._claimed = False
                assert self.engine is not None and self.server is not None
                self._stop.set()
                if self._tick_thread is not None and self._tick_thread.is_alive():
                    self._tick_thread.join(1)
                try:
                    self.engine.shutdown_neutral()  # the last packets the keeper ever sends are neutral
                finally:
                    self.server.close()
                    atexit.unregister(self.engine.shutdown_neutral)
        finally:
            for udp in self._udps:
                udp.close()
            self._udps = []


def _stop_on_signals(stop: threading.Event) -> Callable[[], None]:
    """The stop signals only set ``stop``; return an uninstaller. Off the main thread nothing is installed."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = {signum: signal.signal(signum, lambda _signum, _frame: stop.set()) for signum in _STOP_SIGNALS}

    def uninstall() -> None:
        for signum, old in previous.items():
            signal.signal(signum, old)

    return uninstall


def run_keeper(sock_path: Path, parts: KeeperParts | None = None) -> int:
    """Run the keeper until ``parts.stop`` or a stop signal; return an exit code.

    0: stopped. 1: the tick thread failed. 2: no valid policy at the start, or no console. 3: another guard owns the
    socket. With 2 and 3 nothing is sent. A wrong or unreadable router does not stop the start: the rules refuse until
    it is right.
    """
    parts = parts or KeeperParts()
    try:
        parts.load()
    except PolicyError as exc:
        log(f"not started: {exc.code}: {exc}")
        return EXIT_NOT_STARTED
    if parts.consoles is paired_consoles:
        for problem in audit().problems:  # names ids only
            log(problem.text)
    keeper = Keeper(sock_path, parts)
    uninstall = None
    try:
        if not keeper.build():
            log("not started: no console to serve")
            return EXIT_NOT_STARTED
        uninstall = _stop_on_signals(parts.stop)
        try:
            keeper.serve()
        except AlreadyRunning as exc:
            log(f"not started: the socket could not be claimed ({exc}); is another guard running? Nothing was sent.")
            return EXIT_ALREADY_RUNNING
        try:
            parts.start_awake()
        except OSError as exc:
            log(f"cannot keep the machine awake (error {exc.errno}); going on")
        log("serving")
        # Not stop.wait(): a stop signal's handler runs in this thread, and set() needs the lock that wait() may hold.
        while not parts.stop.is_set() and keeper.error is None:
            keeper.retry_failed_sends()
            time.sleep(LOOP_S)
    finally:
        try:
            keeper.close()
        finally:
            if uninstall is not None:
                uninstall()
    if keeper.error is not None:
        log(f"the tick thread failed ({type(keeper.error).__name__})")
        return EXIT_TICK_FAILED
    log("stopped")
    return EXIT_STOPPED
