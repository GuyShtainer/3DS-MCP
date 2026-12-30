"""The keeper: the guard engine with rules instead of a person, for every paired console, with no terminal
(UNATTENDED-PLAN revision 4, 3.1, 3.2 point 1).

``run_keeper`` is the whole program. ``Keeper`` is one life of it: ``build`` makes the engines new from disk, ``serve``
claims the socket and starts, ``close`` ends neutral and frees the socket. While a guard window holds its lock the
keeper is closed and waits; then it builds and serves again, the same way as at a start (3.2 point 5). A console that
latches is parked and the owner is told once (3.2 point 6). Once a day, after the quiet hours, the owner is told what the
keeper did (4.3). A play the machine slept through is aborted and latched,
and a changed console list rebuilds the keeper once no script plays (3.2 points 7 and 8). The guard app's Off and the end of
a chat abort that chat's play at once, with no latch; a question a chat filed for the owner sends one phone message. Where the policy says
``latch.mode = "recover"``, ``recovery`` checks a latched console and clears it (3.7). Log lines go to stderr with a time
and never hold an address, a folder or a title id.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from pathlib import Path

from threeds_mcp.config import console_state_dir, ir_port, read_console_config, state_dir
from threeds_mcp.consoles import audit, host_of
from threeds_mcp.guard import (
    EXIT_ALREADY_RUNNING,
    STALL_S,
    GuardEngine,
    GuardServer,
    Ticker,
    _host_key,
    is_neutral,
    listener_mode,
    make_udp_sender,
)
from threeds_mcp.unattended import jobs, seats, windowlock
from threeds_mcp.unattended import positions as switches
from threeds_mcp.unattended.digest import Stopped, collect, note_park, read_sent, running_build, write_sent
from threeds_mcp.unattended.digest import text as digest_text
from threeds_mcp.unattended.housekeeping import Housekeeping
from threeds_mcp.unattended.notify import notify_once, retry_notice, send_message
from threeds_mcp.unattended.park import REPLACEABLE, clear_park, read_park, write_park
from threeds_mcp.unattended.peer import read_peer
from threeds_mcp.unattended.policy import Policy, PolicyError, in_quiet_hours, load_installed, read_gateway_mac
from threeds_mcp.unattended.recovery import Recovery
from threeds_mcp.unattended.refused import clear_refusal, note_refusal, read_refusal
from threeds_mcp.unattended.rules import Peer, PolicyRules

EXIT_STOPPED = 0
EXIT_TICK_FAILED = 1
EXIT_NOT_STARTED = 2  # no valid policy, or no console
ROUTER_REFRESH_S = 30.0  # of the sleep clock; well under GATEWAY_MAX_AGE_S
ROUTER_POLL_S = 1.0  # how often the router thread looks at the sleep clock
RETRY_SEND_S = 10.0  # of the sleep clock
RETRY_HELD_S = 1.0  # the same, while the console may still hold an input
LOOP_S = 0.1
LATCH_LOOK_S = 2.0  # of the sleep clock
RESUME_RETRY_S = 1.0  # after a try to serve again that failed
CONSOLE_LOOK_S = 2.0  # of the sleep clock
POLICY_LOOK_S = 60.0  # of the sleep clock
ASK_LOOK_S = 2.0  # of the sleep clock
ASK_TEXT = "3ds-mcp: a chat waits for your yes or no. Open the guard app."  # nothing a chat wrote goes into it
NOTICE_AGAIN_S = (30.0, 120.0, 600.0, 3600.0)  # the waits after a failed phone send; the last one repeats
POLICY_GONE_TEXT = (
    "3ds-mcp: the policy file cannot be used any more ({code}), so nothing plays. In Terminal, run: 3ds-mcp policy doctor"
)
REBUILD_LOOP_S = 0.01  # the main loop's sleep while a rebuild waits for the scripts to end
_END_WITH_THE_LATCH = ("latched_wait", "recover_failed", "app_open", "recover_cap")
SLEPT_REASON = "the Mac slept during a play: the end of the script is not proven"
# What of a refusal may be logged: the op and the code. The rest can hold a pid, a folder or a client's own text.
_REFUSED_OP = re.compile(r"REFUSED (hello|play|confirm)\b")
_REFUSED_CODE = re.compile(r": ([a-z_]+)(?::|$)|\((GUARD_HOST_MISMATCH)\)")
_CAFFEINATE = "/usr/bin/caffeinate"
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

Sender = tuple[Callable[[bytes], None], socket.socket]


def log(text: str) -> None:
    """One timed line on stderr. A line that cannot be written is lost: a full disk must not end the keeper."""
    with contextlib.suppress(OSError, ValueError):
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


def _file_mark(path: os.PathLike[str]) -> tuple[int, int, int] | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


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
    socket)``; ``clock`` times the ticks; ``sleep_clock`` must go on during sleep and times the keeper's waits;
    ``ticker_sleep_clock`` is the same clock as the ticker reads it, against ``clock``, to see a sleep (its own field, so
    that a fake can move the waits without saying the machine slept); ``peer_of(conn)`` says who connected;
    ``start_awake()`` keeps the machine up; ``notify(folder, id, argv)`` tells the owner about a park, once; ``stop`` ends ``run_keeper``.
    ``digest_folder()`` is where the day's digest leaves its mark; ``wall`` gives its days and hours.
    ``start_job(job, id, neutral)`` starts ``maint <job>`` as a child; None (the default): no recovery, every latch waits.
    """

    load: Callable[[], Policy] = installed_policy
    consoles: Callable[[], Mapping[str, str]] = paired_consoles
    folder: Callable[[str], Path] = console_state_dir
    read_mac: Callable[[str], str] = read_gateway_mac
    combo: Callable[[str], str] = menu_combo
    sender: Callable[[str], Sender] = udp_sender
    clock: Callable[[], float] = time.monotonic
    sleep_clock: Callable[[], float] = sleep_seconds
    ticker_sleep_clock: Callable[[], float] = sleep_seconds
    wall: Callable[[], float] = time.time
    peer_of: Callable[[socket.socket], Peer | None] = read_peer
    start_awake: Callable[[], None] = keep_awake
    notify: Callable[[Path, str, list[str]], object] = notify_once
    stop: threading.Event = field(default_factory=threading.Event)
    start_job: Callable[[str, str, bool | None], subprocess.Popen[bytes]] | None = None
    digest_folder: Callable[[], Path] = state_dir


def real_parts() -> KeeperParts:
    """The parts of the program as it runs: every default, and the recovery's real child."""
    return KeeperParts(start_job=jobs.start_child)


# --- the keeper ------------------------------------------------------------------


@dataclass
class _Again:
    """When a message that did not reach the phone is tried next; kept in memory only, on the sleep clock."""

    due: float
    tries: int = 0
    delivered: bool = False
    key: object = None  # which park it is about

    def take(self, now: float) -> bool:
        """True when a try is due; the one after it is then set."""
        if self.delivered or now < self.due:
            return False
        self.due = now + NOTICE_AGAIN_S[min(self.tries, len(NOTICE_AGAIN_S) - 1)]
        self.tries += 1
        return True


class AlreadyRunning(Exception):
    """The socket could not be claimed; nothing was sent."""


class _WatchedSend:
    """A console's sender that remembers whether its last send failed, and whether the last packet that did leave held an
    input; the error still reaches the engine."""

    def __init__(self, send: Callable[[bytes], None], sleep_clock: Callable[[], float]) -> None:
        self._send = send
        self._sleep_clock = sleep_clock
        self.failed_at: float | None = None  # sleep clock of the last send, when it failed
        self.error: int | None = None
        self.held = False  # the last packet that left was not neutral
        self.neutral_at: float | None = None  # sleep clock of the last neutral packet that left

    def __call__(self, packet: bytes) -> None:
        try:
            self._send(packet)
        except OSError as exc:
            self.error, self.failed_at = exc.errno, self._sleep_clock()
            raise
        self.failed_at, self.held = None, not is_neutral(packet)
        if not self.held:
            self.neutral_at = self._sleep_clock()


class KeeperTicker(Ticker):
    """The guard's ticker, which also sees that the machine slept: ``sleep_clock`` moved on further than ``clock``.

    A sleep longer than ``STALL_S`` during a script aborts it and latches that console, before any further packet of it.
    A sleep with no script playing changes nothing.
    """

    def __init__(self, engine: GuardEngine, clock: Callable[[], float], sleep_clock: Callable[[], float]) -> None:
        super().__init__(engine, clock)
        self._sleep_clock = sleep_clock
        self._last = self._read()

    def _read(self) -> tuple[float, float, float]:
        """``(clock, sleep_clock, clock)``: the sleep clock read between two reads of the tick clock."""
        return self._clock(), self._sleep_clock(), self._clock()

    def step(self, now: float) -> bool:
        """As ``Ticker.step``, after the look for a sleep."""
        last_before, last_asleep, _ = self._last
        self._last = self._read()
        _, asleep, after = self._last
        # At most what was really slept: a thread held up between two reads must not look like a sleep.
        if (asleep - last_asleep) - (after - last_before) > STALL_S:
            ids = self.engine.abort_and_latch(SLEPT_REASON)
            if ids:
                log(f"the machine slept during a play; latched {', '.join(ids)}")
            self._last = self._read()
        return super().step(now)


def _servable(consoles: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """``({id: host}, left out)`` in id order; ids that share a host are all left out."""
    uses = Counter(_host_key(host) for host in consoles.values())
    served = {ident: consoles[ident] for ident in sorted(consoles) if uses[_host_key(consoles[ident])] == 1}
    return served, sorted(set(consoles) - set(served))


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
        self.deaf = False  # the socket thread ended while serving
        self._built = False  # the engines' latches have not been taken over yet by ``close``
        self._next_save = 0.0
        # These outlive a step aside: the latches not on disk, what was parked, who is being told, what was logged.
        self._owed: dict[str, dict[str, str]] = {}  # {id: {reason: class}}
        self._parked: set[str] = set()  # latched consoles whose park is written
        self._telling: dict[str, threading.Thread] = {}
        self._again: dict[str, _Again] = {}  # parks whose phone message failed
        self._parks_noted: set[tuple[str, str, float]] = set()  # ``(id, reason, since)`` already in the park log
        self._phone: list[str] = []  # the phone command of the last policy that could be read
        self._policy_good = False
        self._policy_again: _Again | None = None  # the message "the policy cannot be used" still to be delivered
        self._policy_code = ""
        self._policy_telling: threading.Thread | None = None
        self._next_policy_look = 0.0
        self._next_digest_look = 0.0
        self._digest_telling: threading.Thread | None = None  # collects and sends, or sends again
        self._digest_again: _Again | None = None  # the last digest's message, until it is delivered
        self._digest_message = ""
        self._digest_policy: Policy | None = None  # the policy the last digest was made with
        try:
            self._phone = list(parts.load().notify_command)
            self._policy_good = True
        except PolicyError:
            pass  # run_keeper does not start on such a policy
        self._logged: set[str] = set()
        self._next_look = 0.0
        self.rebuild_due = False  # the console list is no longer what the engines serve
        self._next_console_look = 0.0
        self._switches_judged: dict[str, tuple[object, tuple[int, int, int] | None]] = {}  # {id: (play, the file's mark)}
        self._next_ask_look = 0.0
        self._ask_again: _Again | None = None  # the message about waiting questions; its key is when the round began
        self._ask_telling: threading.Thread | None = None
        self.recovery = Recovery(self)
        self.housekeeping = Housekeeping(self)

    @property
    def error(self) -> BaseException | None:
        """Why the tick thread failed, or None."""
        return None if self._ticker is None else self._ticker.error

    def build(self) -> bool:
        """Make the engines new from disk (each reads its latch); False when there is no console to serve. Sends nothing.

        Two ids on one host are both left out. A latch that never reached the disk is set again from memory, so only a process
        that ends while neither latch file can be written forgets it (the server that asked holds its own).
        """
        parts = self.parts
        self.rebuild_due = False
        self._switches_judged = {}
        served, shared = _servable(dict(parts.consoles()))
        for ident in shared:
            self._log_once(f"{ident} shares its host with another console; it is left out")
        if not served:
            return False
        self.rules = PolicyRules(load=parts.load, consoles=parts.consoles, folder=parts.folder, read_mac=parts.read_mac,
                                 combo=parts.combo, sleep_clock=parts.sleep_clock, uid=os.getuid(), wall=parts.wall)  # fmt: skip
        engine: GuardEngine | None = None
        self._watched = {}
        for ident, host in served.items():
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
        self._built = True
        for ident in served:
            member = engine.member(ident)
            assert member is not None
            for reason, cls in self._owed.pop(ident, {}).items():  # before anything is served
                member.set_latch(reason, cls=cls)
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
        self._next_look = self.parts.sleep_clock() + LATCH_LOOK_S
        self._next_console_look = self.parts.sleep_clock() + CONSOLE_LOOK_S
        self._stop = threading.Event()
        atexit.register(self.engine.shutdown_neutral)
        self.engine.neutral_burst()  # neutral on start
        self._judge_parks()  # before the first look at the latches
        self._ticker = KeeperTicker(self.engine, self.parts.clock, self.parts.ticker_sleep_clock)
        self._tick_thread = threading.Thread(target=self._ticker.run, args=(self._stop,), name="keeper-ticks")
        self._tick_thread.start()
        threading.Thread(target=self._read_router, args=(self.rules, self._stop), name="keeper-router", daemon=True).start()

    def _read_router(self, rules: PolicyRules, stop: threading.Event) -> None:
        """At once, then every ``ROUTER_REFRESH_S`` of the sleep clock, so a wake reads again at once. A failure is logged;
        the kept address grows old by itself."""
        while not stop.is_set():
            try:
                rules.refresh_gateway()
            except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, read again later
                log(f"the router could not be read ({type(exc).__name__})")
            awake_due = time.monotonic() + ROUTER_REFRESH_S
            due = self.parts.sleep_clock() + ROUTER_REFRESH_S
            while not stop.wait(min(ROUTER_REFRESH_S, ROUTER_POLL_S)):
                if time.monotonic() >= awake_due or self.parts.sleep_clock() >= due:
                    break

    def look_at_consoles(self) -> None:
        """Every ``CONSOLE_LOOK_S``: compare the console list with what the engines serve and set ``rebuild_due``.

        Waiting with the rebuild is safe: the rules refuse a moved or removed console from its next play on.
        """
        assert self.engine is not None
        now = self.parts.sleep_clock()
        if now < self._next_console_look:
            return
        self._next_console_look = now + CONSOLE_LOOK_S
        try:
            wanted = _servable(dict(self.parts.consoles()))[0]
        except Exception as exc:  # noqa: BLE001 - a console file mid-change: the rules refuse; look again
            self._log_once(f"the console list could not be read ({type(exc).__name__})")
            return
        self.rebuild_due = wanted != {engine.console_id: engine.host for engine in self.engine.all_engines()}

    def save_latches(self) -> None:
        """Every ``LATCH_LOOK_S``: write again any latch that is not on disk."""
        assert self.engine is not None
        now = self.parts.sleep_clock()
        if now < self._next_save:
            return
        self._next_save = now + LATCH_LOOK_S
        for engine in self.engine.all_engines():
            if not engine.save_latch():
                self._log_once(f"the latch of {engine.console_id} is not on disk yet; writing it again")

    def _take_owed(self) -> None:
        """The last try to write, then keep every reason that is still only in memory. Once per build: a later try of these
        engines could write back a latch that a person has cleared since."""
        if not self._built:
            return
        self._built = False
        assert self.engine is not None
        for engine in self.engine.all_engines():
            if not engine.save_latch():
                self._owed.setdefault(engine.console_id, {}).update(engine.owed_reasons())

    def look_at_switches(self) -> None:
        """Abort a play that the guard app's switches refuse now, or whose chat was ended there. A play is judged when it is
        new and when ``positions.json`` changed. The time never cuts a play off."""
        assert self.engine is not None
        for member in self.engine.all_engines():
            play = member._play  # noqa: SLF001 - one read; abort_play acts only if it is still this one
            if play is None:
                continue
            mark = tuple(_file_mark(state_dir() / name) for name in (switches.POSITIONS_FILE, switches.SAID_FILE))
            judged = self._switches_judged.get(member.console_id)
            if judged is not None and judged[0] is play and judged[1] == mark:
                continue
            self._switches_judged[member.console_id] = (play, mark)
            reason = self._why_cut(member.console_id, play.owner)
            if reason:
                self.engine.abort_play(play, reason)
                log(f"the play on {member.console_id} was stopped by the guard app")

    def _why_cut(self, console_id: str, owner: int | None) -> str:
        """Why the play of client ``owner`` must stop now, "" when it goes on. An inner error stops it."""
        assert self.engine is not None and self.rules is not None
        try:
            refused = self.rules.switches_refusal(console_id)
            if refused:
                return refused
            ended = set(switches.load().ended)
            if not ended:
                return ""
            pids = {seat.get("pid") for seat in seats.seats() if seat.get("chat") in ended}
            owned = any(client.token == owner and client.pid in pids for client in self.engine.hello_clients())
            return "chat_ended: the chat was ended in the guard app" if owned else ""
        except Exception as exc:  # noqa: BLE001 - unknown is not "may go on"
            self._log_once(f"the switches could not be looked at ({type(exc).__name__})")
            return f"rules_error: {type(exc).__name__}"

    def look_at_asks(self) -> None:
        """Every ``ASK_LOOK_S``: drop dead questions, and tell the owner once that one waits.

        One message, then none until the guard app was opened or clicked (it touches ``asks/seen``), and none in the quiet
        hours. A failed send is tried again after ``NOTICE_AGAIN_S``. It goes out on its own thread.
        """
        now = self.parts.sleep_clock()
        if now < self._next_ask_look:
            return
        self._next_ask_look = now + ASK_LOOK_S
        if self._ask_telling is not None and self._ask_telling.is_alive():
            return
        try:
            wall = self.parts.wall()
            switches.drop_dead_asks(wall)
            waiting = switches.asks()
            try:
                seen = os.lstat(state_dir() / switches.ASKS_DIR / switches.SEEN_FILE).st_mtime
            except FileNotFoundError:
                seen = 0.0
            if self._ask_again is not None and seen > float(self._ask_again.key):  # type: ignore[arg-type]
                self._ask_again = None  # the owner looked: the next new question is told again
            if not any(ask["filed"] > seen for ask in waiting):
                return
            policy = self.parts.load()
            if in_quiet_hours(policy, datetime.fromtimestamp(wall)):
                return
            if self._ask_again is None:
                self._ask_again = _Again(now, key=wall)
            again = self._ask_again
            if not again.take(now):
                return
        except Exception as exc:  # noqa: BLE001 - no message is owed to a failed look: log the type, look again
            self._log_once(f"the questions could not be looked at ({type(exc).__name__})")
            return
        argv, first = list(policy.notify_command), again.tries == 1

        def tell() -> None:
            try:
                again.delivered = send_message(ASK_TEXT, argv, banner=first)
            except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, try again when due
                self._log_once(f"the owner could not be told about a question ({type(exc).__name__})")

        self._ask_telling = threading.Thread(target=tell, name="keeper-notify-ask")  # not a daemon, as above
        self._ask_telling.start()

    def retry_failed_sends(self) -> None:
        """Ask again for neutral on a console whose last send failed (macOS may still be asking about the local
        network). That console only, and never while it plays; sooner while it may still hold an input."""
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
            if member is not None and self.parts.sleep_clock() - failed_at >= (RETRY_HELD_S if watched.held else RETRY_SEND_S):
                member.neutral_if_idle()

    def _judge_parks(self) -> None:
        """Remove the parks that end with the latch, where the console's latch files are gone (a person cleared it in the
        window): ``latched_wait``, and the recovery's ``recover_failed``, ``app_open`` and ``recover_cap``. Run at each
        build and at each look at the latches, so that a park that could not be removed once goes at a later look."""
        assert self.engine is not None
        for engine in self.engine.all_engines():
            ident = engine.console_id
            latched = engine.latch_state()[0]
            if not latched:
                self._parked.discard(ident)
            folder = self.parts.folder(ident)
            record = read_park(folder)
            if latched or record is None or record.reason not in _END_WITH_THE_LATCH:
                continue
            try:
                clear_park(folder, only=record)
            except OSError as exc:
                self._log_once(f"the park of {ident} could not be removed (error {exc.errno})")

    def look_at_latches(self) -> None:
        """Every ``LATCH_LOOK_S``: park a console that newly latched, and tell the owner about any park not yet told. A latch
        that the recovery serves is not parked here: the recovery decides.

        The message goes out on its own thread, one at a time per console. A failure is logged and tried again at the
        next look; a phone message that failed is tried again after ``NOTICE_AGAIN_S``. A latched console counts as
        parked only while the park that stands is ``latched_wait``, so another park's end does not lose its message.
        """
        assert self.engine is not None
        now = self.parts.sleep_clock()
        if now < self._next_look:
            return
        self._next_look = now + LATCH_LOOK_S
        self._judge_parks()
        for engine in self.engine.all_engines():
            ident = engine.console_id
            folder = self.parts.folder(ident)
            try:
                if not engine.latch_state()[0]:
                    self._parked.discard(ident)
                elif ident not in self._parked and not self.recovery.serves(ident):
                    if write_park(folder, "latched_wait", clock=self.parts.wall).reason == "latched_wait":
                        self._parked.add(ident)
            except OSError as exc:
                self._log_once(f"the park of {ident} could not be written (error {exc.errno})")
                continue
            record = read_park(folder)
            if record is not None:
                self._note_park(folder, ident, record.reason, record.since)
            if record is not None and record.reason not in REPLACEABLE:
                self._parked.discard(ident)  # it replaced ours: park again once it is cleared
            telling = self._telling.get(ident)
            if telling is not None and telling.is_alive():
                continue
            again = None
            if record is None or (record.notified and not record.notify_failed):
                self._again.pop(ident, None)
                continue
            if record.notified:
                again = self._again.get(ident)
                if again is None or again.key != (record.reason, record.since):
                    again = self._again[ident] = _Again(now + NOTICE_AGAIN_S[0], 1, key=(record.reason, record.since))
                if not again.take(now):
                    continue
            # Not a daemon: a stop waits for a message that is on its way (the park is already marked as told).
            thread = self._telling[ident] = threading.Thread(target=self._tell, args=(folder, ident, again),
                                                             name="keeper-notify")  # fmt: skip
            thread.start()

    def _note_park(self, folder: Path, ident: str, reason: str, since: float) -> None:
        """One line in the console's park log for a park this keeper has not noted yet."""
        if (ident, reason, since) in self._parks_noted:
            return
        try:
            note_park(folder, reason, since)
        except OSError as exc:
            self._log_once(f"the park of {ident} could not be noted (error {exc.errno})")
        else:
            self._parks_noted.add((ident, reason, since))

    def _tell(self, folder: Path, ident: str, again: _Again | None = None) -> None:
        """The first message of a park, or with ``again`` one more try of a phone message that failed."""
        try:
            try:
                self._phone = list(self.parts.load().notify_command)
            except Exception as exc:  # noqa: BLE001 - an unusable policy must not silence the owner's message
                self._log_once(f"the policy cannot be read for a message ({type(exc).__name__}); using the last command")
            if again is None:
                self.parts.notify(folder, ident, list(self._phone))
            elif retry_notice(folder, ident, list(self._phone)):
                again.delivered = True
        except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, try at the next look
            self._log_once(f"the owner could not be told about {ident} ({type(exc).__name__})")

    def look_at_policy(self) -> None:
        """Every ``POLICY_LOOK_S``: tell the owner once when a policy that was good can no longer be used.

        The message goes out on its own thread and names only the refusal's code; a failed send is tried again after
        ``NOTICE_AGAIN_S``, until the policy is good again. It also keeps the phone command of a good policy.
        """
        now = self.parts.sleep_clock()
        if now >= self._next_policy_look:
            self._next_policy_look = now + POLICY_LOOK_S
            try:
                self._phone = list(self.parts.load().notify_command)
            except PolicyError as exc:
                if self._policy_good:
                    self._policy_good = False
                    self._policy_code = exc.code
                    self._policy_again = _Again(now)
                    log(f"the policy cannot be used any more ({exc.code})")
            except Exception as exc:  # noqa: BLE001 - not a refusal of the policy: log the type, look again
                self._log_once(f"the policy could not be looked at ({type(exc).__name__})")
            else:
                self._policy_good, self._policy_again = True, None
        again, telling = self._policy_again, self._policy_telling
        if again is None or (telling is not None and telling.is_alive()) or not again.take(now):
            return
        text, argv, first = POLICY_GONE_TEXT.format(code=self._policy_code), list(self._phone), again.tries == 1

        def tell() -> None:
            try:
                again.delivered = send_message(text, argv, banner=first)
            except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, try again when due
                self._log_once(f"the owner could not be told about the policy ({type(exc).__name__})")

        self._policy_telling = threading.Thread(target=tell, name="keeper-notify-policy")  # not a daemon, as above
        self._policy_telling.start()

    def look_at_digest(self) -> None:
        """Once a day, at or after the end of the quiet hours, say what each served console did (``digest``).

        Due is looked at every ``POLICY_LOOK_S``. Reading and sending are on a thread of their own. The day's mark is on disk
        before the message goes out, so a crash loses one digest and never repeats one. A message that did not reach the
        phone is tried again after ``NOTICE_AGAIN_S`` with the same text, but not in the quiet hours.
        """
        if self._digest_telling is not None and self._digest_telling.is_alive():
            return
        now = self.parts.sleep_clock()
        again = self._digest_again
        if again is not None and not self._digest_quiet() and again.take(now):
            self._start_digest(partial(self._send_digest, again))
            return
        if now < self._next_digest_look:
            return
        self._next_digest_look = now + POLICY_LOOK_S
        due = self._digest_due()
        if due is not None:
            assert self.engine is not None
            folders = {engine.console_id: self.parts.folder(engine.console_id) for engine in self.engine.all_engines()}
            self._start_digest(partial(self._make_digest, *due, folders))

    def _digest_quiet(self) -> bool:
        """True in the quiet hours of the policy the last digest was made with."""
        policy = self._digest_policy
        return policy is not None and in_quiet_hours(policy, datetime.fromtimestamp(self.parts.wall()))

    def _digest_due(self) -> tuple[Policy, date, float, int] | None:
        """``(policy, today, since, until)`` when today's digest is due. With no readable mark, today is marked as said.

        A mark whose ``until`` lies ahead was written by a wrong clock: it is written anew with this second, and its day is
        kept when that is at most 7 days ahead, else it becomes today. Nothing is due at that look.
        """
        try:
            policy = self.parts.load()
        except PolicyError:
            return None  # look_at_policy tells the owner
        except Exception as exc:  # noqa: BLE001 - not a refusal of the policy: log the type, look again
            self._log_once(f"the policy could not be looked at ({type(exc).__name__})")
            return None
        until = int(self.parts.wall())  # whole seconds, as the lines are stamped: none falls between two spans
        local = datetime.fromtimestamp(until)
        folder = self.parts.digest_folder()
        sent = read_sent(folder)
        if sent is None:
            try:
                write_sent(folder, local.date(), until)
            except OSError as exc:
                self._log_once(f"the mark of the daily digest could not be written (error {exc.errno})")
            return None
        day, since = sent
        if since > until:
            try:
                write_sent(folder, day if (day - local.date()).days <= 7 else local.date(), until)
            except OSError as exc:
                self._log_once(f"the mark of the daily digest could not be written (error {exc.errno})")
            return None
        if day >= local.date() or local.time() < policy.quiet_hours.end or in_quiet_hours(policy, local):
            return None
        self._phone = list(policy.notify_command)
        return policy, local.date(), since, until

    def _start_digest(self, work: Callable[[], None]) -> None:
        # Not a daemon, as the other messages: a stop waits for a send that is on its way.
        self._digest_telling = threading.Thread(target=work, name="keeper-digest")
        self._digest_telling.start()

    def _make_digest(self, policy: Policy, day: date, since: float, until: int, folders: Mapping[str, Path]) -> None:
        """Read the evidence, mark the day, send. A stop before the mark leaves the digest for the next start."""
        stopped = self.parts.stop.is_set
        try:
            counts = {ident: collect(folder, since, until, stopped) for ident, folder in folders.items()}
            builds = {ident: running_build(folder) for ident, folder in folders.items()}
            read = switches.load()
            ends = read.until if read.state == switches.SET else None
            message = digest_text(day, counts, policy, builds, ends=ends, now=until)
            if stopped():
                return
            try:
                write_sent(self.parts.digest_folder(), day, until)
            except OSError as exc:
                self._log_once(f"the mark of the daily digest could not be written (error {exc.errno}); nothing was sent")
                return
        except Stopped:
            return
        except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, look again when due
            self._log_once(f"the daily digest could not be made ({type(exc).__name__})")
            return
        self._digest_message, self._digest_policy = message, policy
        again = self._digest_again = _Again(self.parts.sleep_clock())
        again.take(again.due)
        self._send_digest(again)

    def _send_digest(self, again: _Again) -> None:
        """One try of the digest's message; the banner is shown at the first only."""
        try:
            again.delivered = send_message(self._digest_message, list(self._phone), banner=again.tries == 1)
        except Exception as exc:  # noqa: BLE001 - the thread boundary: log the type, try again when due
            self._log_once(f"the daily digest could not be sent ({type(exc).__name__})")

    def log_refusals(self) -> None:
        """Log each refused hello, play or confirm by its code, each line once, so that repeats cannot flood the log."""
        assert self.engine is not None
        for engine in self.engine.all_engines():
            for text in tuple(engine.actions):
                op = _REFUSED_OP.match(text)
                if op is None:
                    continue
                code = _REFUSED_CODE.search(text)
                self._log_once(f"refused {op[1]}: {(code[1] or code[2]) if code else 'no code'}")

    def _log_once(self, line: str) -> None:
        if line not in self._logged:
            self._logged.add(line)
            log(line)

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
            self._take_owed()


def _stop_on_signals(stop: threading.Event) -> Callable[[], None]:
    """The stop signals only set ``stop``; return an uninstaller. Off the main thread nothing is installed."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = {signum: signal.signal(signum, lambda _signum, _frame: stop.set()) for signum in _STOP_SIGNALS}

    def uninstall() -> None:
        for signum, old in previous.items():
            signal.signal(signum, old)

    return uninstall


def _serve_again(keeper: Keeper) -> bool:
    """After a step aside: the same path as a start, the engines new from disk. False to wait and look again."""
    try:
        built = keeper.build()
    except Exception as exc:  # noqa: BLE001 - a console file mid-change: log the type, try again
        keeper._log_once(f"could not build ({type(exc).__name__}); trying again")
        keeper.close()
        return False
    if not built:
        keeper._log_once("no console to serve; waiting")
        return False
    try:
        keeper.serve()
    except AlreadyRunning:
        keeper.close()  # before the next build
        return False
    log("serving")
    return True


def _run(keeper: Keeper, serving: bool) -> None:
    """The main loop: step aside while a window holds its lock, serve again when it is free."""
    parts, lock = keeper.parts, windowlock.lock_path(keeper.sock_path)
    next_try = 0.0
    # Not stop.wait(): a stop signal's handler runs in this thread, and set() needs the lock that wait() may hold.
    while not parts.stop.is_set() and keeper.error is None:
        if windowlock.held(lock):
            keeper.recovery.terminate_all()  # signals only, so the last neutral is not held up
            keeper.housekeeping.terminate_all()
            try:
                if serving:
                    serving = False
                    keeper.log_refusals()
                    keeper.close()
                    log("a guard window holds the console; stepped aside")
            finally:
                keeper.recovery.end_all()
                keeper.housekeeping.end_all()
        elif serving:
            assert keeper.server is not None
            if not keeper.server.listening():
                keeper.deaf = True
                log("the socket thread ended; stopping so that the keeper is started again")
                break
            keeper.save_latches()
            keeper.look_at_switches()
            keeper.retry_failed_sends()
            keeper.look_at_latches()
            keeper.recovery.look()
            keeper.housekeeping.look()
            keeper.look_at_consoles()
            keeper.look_at_policy()
            keeper.look_at_digest()
            keeper.look_at_asks()
            assert keeper.engine is not None
            if keeper.rebuild_due and keeper.engine.close_if_idle():
                serving, next_try = False, 0.0  # served again below the window check, at the next pass
                keeper.log_refusals()
                keeper.close()
                log("the console list changed; building again")
        elif time.monotonic() >= next_try:
            serving = _serve_again(keeper)
            next_try = 0.0 if serving else time.monotonic() + RESUME_RETRY_S
        if serving:
            keeper.log_refusals()
        time.sleep(REBUILD_LOOP_S if keeper.rebuild_due else LOOP_S)
    if keeper.engine is not None:
        keeper.log_refusals()


def _log_problems(parts: KeeperParts) -> None:
    """Log what is wrong with the owner's own console files."""
    if parts.consoles is paired_consoles:
        for problem in audit().problems:  # names ids only
            log(problem.text)


def run_keeper(sock_path: Path, parts: KeeperParts | None = None) -> int:
    """Run the keeper until ``parts.stop`` or a stop signal; return an exit code.

    0: stopped. 1: the tick thread or the socket thread ended. 2: no valid policy at the start, or no console. 3: another keeper owns the
    socket (or it cannot be claimed at all). With 2 and 3 nothing is sent. A guard window at the start is waited for. A wrong or unreadable router does not stop the start: the rules refuse until
    it is right.
    """
    parts = parts or real_parts()
    try:
        parts.load()
    except PolicyError as exc:
        note_refusal(exc.code, f"not started: {exc.code}: {exc}", log=log)
        return EXIT_NOT_STARTED
    keeper = Keeper(sock_path, parts)
    uninstall = None
    try:
        if not keeper.build():
            if read_refusal() != "no_console":  # started again each minute: said once, like the refusal
                _log_problems(parts)
            note_refusal("no_console", "not started: no console to serve", log=log)
            return EXIT_NOT_STARTED
        uninstall = _stop_on_signals(parts.stop)
        serving = False
        if windowlock.held(windowlock.lock_path(sock_path)):
            keeper.close()
            log("a guard window holds the console; waiting")
        else:
            try:
                keeper.serve()
                serving = True
            except AlreadyRunning as exc:
                keeper.close()
                if listener_mode(sock_path) in (None, "unattended"):  # nobody answers, or another keeper does
                    note_refusal("already_running", f"not started: the socket could not be claimed ({exc}); is another guard running? "
                                 "Nothing was sent.", log=log)
                    return EXIT_ALREADY_RUNNING
                log("a guard window owns the socket; waiting")
        clear_refusal()
        _log_problems(parts)
        try:
            parts.start_awake()
        except OSError as exc:
            log(f"cannot keep the machine awake (error {exc.errno}); going on")
        if serving:
            log("serving")
        _run(keeper, serving)
    finally:
        try:
            keeper.recovery.terminate_all()  # before the last neutral, without a wait
            keeper.housekeeping.terminate_all()
            keeper.close()
        finally:
            try:
                keeper.recovery.end_all()
                keeper.housekeeping.end_all()
            finally:
                if uninstall is not None:
                    uninstall()
    if keeper.error is not None:
        log(f"the tick thread failed ({type(keeper.error).__name__})")
        return EXIT_TICK_FAILED
    if keeper.deaf:
        return EXIT_TICK_FAILED
    log("stopped")
    return EXIT_STOPPED
