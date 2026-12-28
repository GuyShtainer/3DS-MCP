"""``guardapp host``: the process around the cards, a child of the guard app (GUARD-APP-PLAN 3 and 6).

It builds the guard's engine, socket server and ticker as ``run_guard`` does, with no terminal. The app sends clicks on
stdin and reads state lines on stdout, one JSON object each. Clicks come only over that pipe, and the host starts only
when its direct parent is the installed guard app: no socket operation grants, binds, answers or unlocks.

The cards are an object with ``snapshot() -> state dict``, ``click(card, button) -> result``, ``stop() -> result`` and
``tick()``; a result is a mapping with ``ok`` and ``text`` (and ``pid``, the chat it was about, if known), or ``(ok, text)``.
They are called from the main loop only.
"""

from __future__ import annotations

import atexit
import ctypes
import errno
import json
import os
import pwd
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp import consoles, guardclient
from threeds_mcp.config import (
    ONE_CONSOLE_ID,
    ConfigError,
    console_state_dir,
    guard_socket_path,
    ir_port,
    resolve_host,
    state_dir,
)
from threeds_mcp.guard import (
    PROMPT_GRACE_S,
    TAKEOVER_S,
    GuardEngine,
    GuardServer,
    is_neutral,
    listener_mode,
    make_udp_sender,
    pid_is_alive,
)
from threeds_mcp.guardapp import waitcmd, words
from threeds_mcp.server.answers import REASK_GAP_S
from threeds_mcp.unattended import controlcmd, windowlock
from threeds_mcp.unattended.keeper import KeeperTicker, sleep_seconds

APP_ID = "org.threeds-mcp.guard"
APP_NAME = "3ds-mcp guard.app"
APP_EXE = "3ds-mcp-guard"
QUESTION_S = 120.0  # a question with no time of its own (section 2)
CLICK_GRACE_S = 1.0  # a yes-button of a card younger than this is refused (section 3)
ALIVE_LIMIT_S = 5.0  # without a sign of life from the app for this long it counts as hung
SLEPT_S = 1.0  # the sleep clock ahead of the tick clock by this much: the machine slept
LOOK_S = 2.0  # how often an unclaimed host looks again
LOOP_S = 0.02
WRITER_END_S = 1.0
MAX_LINE_BYTES = 4096
HOST_CARD_BASE = 1_000_000_000  # card numbers of the host's own card, far from the cards'
EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
NOT_THE_APP = "the guard app's host starts only from the installed guard app"
GONE_CARD = "NOT COUNTED. That card is gone."
TOO_EARLY = "NOT COUNTED. Click again when the button is blue."
NO_ANSWER = "NOT COUNTED. The guard did not answer."
assert CLICK_GRACE_S > PROMPT_GRACE_S  # stricter than the terminal window's wait


# --- who may start the host ------------------------------------------------------


def app_dir() -> Path:
    """The installed app, in the user's Applications folder. From the password database: ``HOME`` cannot move it."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / "Applications" / APP_NAME


def app_exe() -> Path:
    """The program inside the installed app."""
    return app_dir() / "Contents" / "MacOS" / APP_EXE


def parent_program(pid: int) -> str | None:
    """The executable file of process ``pid`` as the kernel knows it (not its ``argv[0]``, which its starter chooses);
    None when that cannot be had (also on anything but macOS)."""
    if sys.platform != "darwin":
        return None
    buffer = ctypes.create_string_buffer(4096)
    try:
        length = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buffer, len(buffer))
    except (OSError, AttributeError):
        return None
    return os.fsdecode(buffer.value) if length > 0 else None


def is_installed_app(program: str | None) -> bool:
    """True when ``program`` is the installed guard app's, links followed on both sides."""
    return bool(program) and os.path.isabs(program) and os.path.realpath(program) == os.path.realpath(app_exe())


def parent_is_app() -> bool:
    """True when this process's direct parent is the installed guard app."""
    return is_installed_app(parent_program(os.getppid()))


# --- the parts -------------------------------------------------------------------


def _real_cards(engine: GuardEngine) -> Any:
    from threeds_mcp.guardapp import cards  # late: the package's other part

    return cards.Cards(engine)


def served_consoles() -> list[tuple[str, str, int, Path | None]]:
    """``(id, host, port, latch folder)`` of each console, chosen as ``3ds-mcp guard`` chooses them."""
    ids = [ident for ident in consoles.enabled_ids() if consoles.host_of(ident) is not None]
    if not ids or ids == [ONE_CONSOLE_ID]:
        host = resolve_host(None)
        return [(ONE_CONSOLE_ID, host, ir_port(host), None)]
    served = []
    for ident in ids:
        host = resolve_host(None, ident)
        served.append((ident, host, ir_port(host), console_state_dir(ident)))
    return served


def _keep_awake() -> subprocess.Popen[bytes] | None:
    """Hold off idle sleep until the returned process is ended (or this one ends)."""
    if sys.platform != "darwin":
        return None
    return subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip


@dataclass(frozen=True)
class HostParts:
    """Every source and effect of the host; the defaults are the real ones."""

    cards: Callable[[GuardEngine], Any] = field(default_factory=lambda: _real_cards)
    consoles: Callable[[], list[tuple[str, str, int, Path | None]]] = field(default_factory=lambda: served_consoles)
    sender: Callable[[str, int], tuple[Callable[[bytes], None], socket.socket]] = field(default_factory=lambda: make_udp_sender)
    parent_ok: Callable[[], bool] = field(default_factory=lambda: parent_is_app)
    getppid: Callable[[], int] = field(default_factory=lambda: os.getppid)
    wanted: Callable[[], bool] = field(default_factory=lambda: lambda: controlcmd.Parts().wanted())
    clock: Callable[[], float] = field(default_factory=lambda: time.monotonic)
    sleep_clock: Callable[[], float] = field(default_factory=lambda: sleep_seconds)
    wall: Callable[[], float] = field(default_factory=lambda: time.time)
    keep_awake: Callable[[], Any] = field(default_factory=lambda: _keep_awake)
    question_s: float = QUESTION_S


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


# --- the pipes -------------------------------------------------------------------


class _Writer:
    """The one thread that writes to the app, never under the engine lock. Every result goes out; of the state lines only
    the newest waits, so a full pipe cannot stop anything."""

    def __init__(self, fd: int, clock: Callable[[], float]) -> None:
        self._fd = fd
        self._clock = clock
        self._lines: list[dict[str, Any]] = []
        self._ready = threading.Condition()
        self._ending = False
        self._card: int | None = None
        self._yes: frozenset[str] = frozenset()
        self._buttons: frozenset[str] = frozenset()
        self._sent_at: float | None = None
        self._thread = threading.Thread(target=self._run, name="host-writer", daemon=True)
        self._thread.start()

    def put(self, line: dict[str, Any]) -> None:
        with self._ready:
            if line["t"] == "state":
                self._lines = [each for each in self._lines if each["t"] != "state"]
            self._lines.append(line)
            self._ready.notify()

    def judge(self, card: int, button: str) -> str:
        """Why the click may not be passed on, or "". A card must have gone out; its yes-buttons also 1 s ago."""
        with self._ready:
            if card != self._card or button not in self._buttons:
                return GONE_CARD
            if button in self._yes and (self._sent_at is None or self._clock() - self._sent_at < CLICK_GRACE_S):
                return TOO_EARLY
            return ""

    def _note_card(self, line: dict[str, Any]) -> bool:
        """Take over the card of a state line that is about to go out; True when it is a new one."""
        card = line.get("card") or {}
        buttons = card.get("buttons") or []
        with self._ready:
            new = card.get("id") != self._card
            self._card = card.get("id")
            self._buttons = frozenset(b["id"] for b in buttons)
            self._yes = frozenset(b["id"] for b in buttons if b.get("yes"))
            if new:
                self._sent_at = None
            return new

    def _run(self) -> None:
        while True:
            with self._ready:
                while not self._lines and not self._ending:
                    self._ready.wait()
                if not self._lines:
                    return
                line = self._lines.pop(0)
            new = line["t"] == "state" and self._note_card(line)
            data = (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            try:
                while data:
                    data = data[os.write(self._fd, data) :]
            except OSError:  # the app is gone; the reader sees it too
                return
            if new:
                with self._ready:
                    self._sent_at = self._clock()

    def close(self) -> None:
        """Send what waits, for at most ``WRITER_END_S``."""
        with self._ready:
            self._ending = True
            self._ready.notify()
        self._thread.join(WRITER_END_S)


class _Reader:
    """The thread that reads the app. Any good line is a sign of life; the clicks queue up for the main loop."""

    def __init__(self, fd: int, clock: Callable[[], float], stopping: Callable[[], None] | None = None) -> None:
        self._fd = fd
        self._clock = clock
        self._stopping = stopping  # told of a Stop or a Quit before the main loop gets to it
        self.alive_at = clock()
        self.gone = threading.Event()
        self.inbox: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        threading.Thread(target=self._run, name="host-reader", daemon=True).start()

    def _run(self) -> None:
        buffer = b""
        try:
            while chunk := os.read(self._fd, MAX_LINE_BYTES):
                *lines, buffer = (buffer + chunk).split(b"\n")
                for line in lines:
                    self._take(line)
                if len(buffer) > MAX_LINE_BYTES:
                    break  # not the app's talk
        except OSError:
            pass
        self.gone.set()

    def _take(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(message, dict) or message.get("t") not in ("click", "stop", "alive", "quit"):
            return
        self.alive_at = self._clock()
        if message["t"] in ("stop", "quit") and self._stopping is not None:
            self._stopping()
        if message["t"] != "alive":
            self.inbox.put(message)


def _outcome(value: object) -> tuple[bool, str, int | None]:
    """``(ok, text, pid)`` of what the cards returned; anything not understood is not a success."""
    if isinstance(value, Mapping):
        pid = value.get("pid")
        return value.get("ok") is True, str(value.get("text", "")), pid if isinstance(pid, int) else None
    if isinstance(value, tuple) and len(value) == 2:
        return value[0] is True, str(value[1]), None
    return False, NO_ANSWER, None


# --- the host --------------------------------------------------------------------


class Host:
    """One life of the host: claim, serve the app, close."""

    def __init__(self, parts: HostParts, in_fd: int, out_fd: int, stop: threading.Event) -> None:
        self.parts = parts
        self.stop = stop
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
        self.sock_path = Path(guard_socket_path())
        self.server: GuardServer | None = None
        self._lock_fd: int | None = None
        self._ticker: HostTicker | None = None
        self._tick_thread: threading.Thread | None = None
        self._tick_stop = threading.Event()
        self._parent = parts.getppid()
        self._writer = _Writer(out_fd, parts.clock)
        self._reader = _Reader(in_fd, parts.clock, getattr(self.cards, "hurry", None))
        self._hung = False
        self._shown: dict[str, Any] | None = None
        self._next_look = 0.0
        self._host_card = HOST_CARD_BASE
        self._blocked = ""  # "keeper" or "terminal" while nothing is claimed
        self._awake: Any = None
        self._asked: dict[int, Any] = {}  # questions seen waiting, by identity
        self._ran_out: list[tuple[int, str, float]] = []  # (pid, question, wall), oldest first as the cards show them
        self.state_path = waitcmd.state_file()
        old = waitcmd.read_state(self.state_path) or {}
        counter = old.get("n")
        self._state: dict[str, Any] = {"v": 1, "n": counter if isinstance(counter, int) else 0, "host": os.getpid(),
                                       "gone": False, "time": None, "again": None, "not_now": None, "unlocked": None}  # fmt: skip
        self._state_dirty = True

    # -- claiming ----------------------------------------------------------------
    def _obstacle(self) -> str:
        """Why the console may not be claimed now: "terminal" (another guard listens), "keeper" (it runs or is wanted), or ""."""
        mode = listener_mode(self.sock_path)
        if mode is not None and mode != "unattended":
            return "terminal"
        if mode == "unattended" or windowlock.held(controlcmd.keeper_lock(self.sock_path)) or self.parts.wanted():
            return "keeper"
        return ""

    def _claim(self, *, take_over: bool) -> bool:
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
        self._blocked = ""
        atexit.register(self.engine.shutdown_neutral)
        self.engine.neutral_burst()  # neutral on start
        self._ticker = HostTicker(self.engine, self.parts.clock, self.parts.sleep_clock)
        self._tick_thread = threading.Thread(target=self._ticker.run, args=(self._tick_stop,), name="host-ticks")
        self._tick_thread.start()
        return True

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            windowlock.release(self._lock_fd)
            self._lock_fd = None

    def _look(self) -> None:
        """While nothing is claimed: every ``LOOK_S`` claim the console if nothing is in the way."""
        now = self.parts.clock()
        if now < self._next_look:
            return
        self._next_look = now + LOOK_S
        blocked = self._obstacle()
        if not blocked and self._claim(take_over=False):
            return
        blocked = blocked or "terminal"
        if blocked != self._blocked:
            self._blocked = blocked
            self._host_card += 1

    def _blocked_state(self) -> dict[str, Any]:
        card, note = None, "Close it. This app goes on by itself."
        headline = "An old guard window is open in a terminal."
        if self._blocked == "keeper":
            headline, note = "Unattended mode has the console.", ""
            card = {"id": self._host_card, "kind": "keeper", "title": headline,
                    "body": "Take over to use it here. Unattended mode goes on when you quit this app.", "list": [],
                    "left_s": None, "ring": False,
                    "buttons": [{"id": "take_over", "label": "Take over", "yes": True, "place": "main"},
                                {"id": "quit", "label": "Quit", "yes": False, "place": "second"}]}  # fmt: skip
        return {"t": "state", "headline": headline, "tone": "warn", "note": note, "more": 0, "card": card}

    # -- the app's talk ----------------------------------------------------------
    def _result(self, card: int, button: str, ok: bool, text: str) -> None:
        self._writer.put({"t": "result", "card": card, "button": button, "ok": ok, "text": text})

    def _handle(self, message: dict[str, Any]) -> None:
        kind = message["t"]
        if kind == "quit":
            self.stop.set()
        elif kind == "stop":
            self._stop_pressed()
        else:
            card, button = message.get("card"), message.get("button")
            if isinstance(card, int) and not isinstance(card, bool) and isinstance(button, str):
                self._click(card, button)

    def _click(self, card: int, button: str) -> None:
        refusal = self._writer.judge(card, button)
        if refusal:
            self._result(card, button, False, refusal)
        elif self._blocked:
            self._blocked_click(card, button)
        else:
            asker = self.engine.latest_unbound()  # before the click: it may bind
            ok, text, pid = _outcome(self.cards.click(card, button))
            if ok:
                self._mark(button, pid, asker.pid if asker else None)
            self._result(card, button, ok, text)

    def _blocked_click(self, card: int, button: str) -> None:
        if card != self._host_card or self._blocked != "keeper":
            self._result(card, button, False, GONE_CARD)
        elif button == "quit":
            self._result(card, button, True, "Unattended mode keeps the console.")
            self.stop.set()
        elif listener_mode(self.sock_path) not in (None, "unattended") or not self._claim(take_over=True):
            self._result(card, button, False, "NOT taken. Unattended mode did not let go. Try again.")
        else:
            self._result(card, button, True, "DONE. This app has the console.")

    def _stop_pressed(self) -> None:
        if self._blocked:
            if listener_mode(self.sock_path) is not None:  # an abort is always safe to ask for
                ok = guardclient.abort(self.sock_path).get("ok") is True
            else:
                before = sum(each.send_errors for each in self.engine.all_engines())
                self.engine.neutral_burst()
                ok = before == sum(each.send_errors for each in self.engine.all_engines())
            self._result(0, "stop", ok, "STOPPED. Neutral was sent." if ok else "Neutral could NOT be sent. Look at the console.")
            return
        try:
            ok, text, _ = _outcome(self.cards.stop())
        except Exception:
            self._end_input("stop")  # a Stop must work whatever the cards do; then the fault ends the host
            self.engine.answer_all_confirms("stopped")
            raise
        self._result(0, "stop", ok, text)

    # -- the state file ----------------------------------------------------------
    def _next_n(self) -> int:
        self._state["n"] += 1
        self._state_dirty = True
        return self._state["n"]

    def _mark(self, button: str, pid: int | None, asker: int | None) -> None:
        """What a counted click means for a chat that waits."""
        if button in ("again", "leave"):
            shown = self._ran_out.pop(0) if self._ran_out else None  # the card settles the oldest
            if button == "leave":
                self._state["again"] = None
                self._state_dirty = True
                return
            chat, ran_out = (shown[0], shown[2]) if shown else (None, self.parts.wall())
            if pid is not None:
                chat = pid
            # the server asks again no sooner
            self._state["again"] = {"n": self._next_n(), "pid": chat, "after": ran_out + REASK_GAP_S}
        elif button == "not_now":
            chat = pid if pid is not None else asker
            self._state["not_now"] = {"n": self._next_n(), "pid": chat, "at": self.parts.wall()}
        elif button == "unlock":
            self._state["unlocked"] = {"n": self._next_n()}
        elif button in ("allow_120", "allow_30", "give_120"):
            self._state["not_now"] = None
            self._state_dirty = True

    def _watch_questions(self) -> None:
        """Note each question that ran out, and drop the "again" mark once its chat has asked."""
        for request in self.engine.waiting_confirms():
            if id(request) not in self._asked:
                self._asked[id(request)] = request
                pid = request.client.pid
                self._ran_out = [old for old in self._ran_out if old[:2] != (pid, request.question)]
                if self._state["again"] and self._state["again"]["pid"] == pid:
                    self._state["again"] = None
                    self._state_dirty = True
        for key, request in list(self._asked.items()):
            if request.done:
                del self._asked[key]
                if request.reason == "timeout":
                    self._ran_out.append((request.client.pid, request.question, self.parts.wall()))

    def _watch_time(self) -> None:
        """Keep "time given until" right, and hold off idle sleep exactly while time runs."""
        left, bound = self.engine.lease_remaining(), self.engine.bound_client()
        entry = self._state["time"]
        if left is None or bound is None:
            if entry is not None:
                self._state["time"] = None
                self._state_dirty = True
        else:
            until = self.parts.wall() + left
            if entry is None or entry["pid"] != bound.pid or abs(entry["until"] - until) > 2.0:
                self._state["time"] = {"n": self._next_n(), "pid": bound.pid, "until": until}
        try:
            if left is not None and self._awake is None:
                self._awake = self.parts.keep_awake()
            elif left is None and self._awake is not None:
                self._end_awake()
        except OSError as exc:
            print(f"host: cannot keep the machine awake (error {exc.errno})", file=sys.stderr)

    def _end_awake(self) -> None:
        if self._awake is not None:
            self._awake.terminate()
            self._awake.wait()
            self._awake = None

    def _save_state(self) -> None:
        if not self._state_dirty:
            return
        try:
            waitcmd.write_state(self.state_path, self._state)
        except OSError as exc:  # tried again at the next change; it gives no right to anything
            print(f"host: the state file cannot be written ({errno.errorcode.get(exc.errno or 0, 'error')})", file=sys.stderr)
        self._state_dirty = False

    # -- the loop ----------------------------------------------------------------
    def _end_input(self, reason: str) -> None:
        self.engine.abort(reason)
        self.engine.end_lease()

    def _app_gone(self) -> bool:
        return self._reader.gone.is_set() or self.parts.getppid() != self._parent

    def _step(self) -> None:
        silent = self.parts.clock() - self._reader.alive_at > ALIVE_LIMIT_S
        if silent and not self._hung and not self._blocked:
            self._end_input("the guard app does not answer")
        self._hung = silent
        if self._blocked:
            self._look()
        while not self._reader.inbox.empty() and not self.stop.is_set():
            self._handle(self._reader.inbox.get())
        if self._blocked:
            state = self._blocked_state()
        else:
            self.cards.tick()
            self._watch_questions()
            state = {**self.cards.snapshot(), "t": "state"}
        if state != self._shown:
            self._shown = state
            self._writer.put(state)
        self._watch_time()
        self._save_state()

    def run(self) -> int:
        """Serve the app until it quits, goes, or a stop signal; return an exit code."""
        try:
            self._look()
            while not self.stop.is_set() and not self._app_gone():
                if self._ticker is not None and (self._ticker.error is not None or self._tick_stop.is_set()):
                    print(f"host: the tick thread failed ({type(self._ticker.error).__name__})", file=sys.stderr)
                    return EXIT_FAILED
                if self.server is not None and not self.server.listening():
                    print("host: the socket thread ended", file=sys.stderr)
                    return EXIT_FAILED
                self._step()
                time.sleep(LOOP_S)  # not stop.wait(): a stop signal's handler sets ``stop`` in this thread
            if self._app_gone() and not self._blocked:
                self._end_input("the guard app is gone")
            return EXIT_OK
        finally:
            self.close()

    def close(self) -> None:
        """Neutral as the last packet, then the socket, then the lock; the goodbye line last of all."""
        claimed = self.server is not None
        neutral_sent = True  # nothing was claimed: nothing of ours can be held
        try:
            if claimed:
                self._tick_stop.set()
                if self._tick_thread is not None and self._tick_thread.is_alive():
                    self._tick_thread.join(1)
                try:
                    self.engine.end_lease()
                    self.engine.shutdown_neutral()  # the last packets the host ever sends are neutral
                    neutral_sent = all(sender.neutral_left for sender in self._senders)
                finally:
                    server, self.server = self.server, None
                    assert server is not None
                    server.close()
                    atexit.unregister(self.engine.shutdown_neutral)
        except Exception:
            neutral_sent = False
            raise
        finally:
            self._release_lock()  # only now: the keeper claims the socket as soon as it is free
            for udp in self._udps:
                udp.close()
            self._end_awake()
            self._state.update(gone=True, time=None)
            self._next_n()
            self._save_state()
            self._writer.put({"t": "bye", "neutral_sent": neutral_sent})
            self._writer.close()


def _stop_on_signals(stop: threading.Event) -> Callable[[], None]:
    """The stop signals set ``stop`` (the loop then closes with neutral); return an uninstaller. Main thread only."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    signums = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous = {signum: signal.signal(signum, lambda _signum, _frame: stop.set()) for signum in signums}

    def uninstall() -> None:
        for signum, old in previous.items():
            signal.signal(signum, old)

    return uninstall


def main(parts: HostParts | None = None, in_fd: int = 0, out_fd: int = 1, stop: threading.Event | None = None) -> int:
    """``guardapp host``. 0: ended cleanly. 1: a thread of the engine failed. 2: not started by the installed guard app, or
    no usable console; nothing was claimed or sent."""
    parts = parts or HostParts()
    if not parts.parent_ok():
        print(f"3ds-mcp: {NOT_THE_APP}", file=sys.stderr)
        return EXIT_REFUSED
    stop = stop or threading.Event()
    keep = None
    if out_fd == 1:  # the app's pipe carries the protocol alone: a stray print goes to stderr
        sys.stdout.flush()
        keep = out_fd = os.dup(1)
        os.dup2(2, 1)
    uninstall = _stop_on_signals(stop)
    try:
        try:
            host = Host(parts, in_fd, out_fd, stop)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return EXIT_REFUSED
        return host.run()
    finally:
        uninstall()
        if keep is not None:
            os.dup2(keep, 1)
            os.close(keep)
