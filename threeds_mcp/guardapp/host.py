"""``guardapp host``: the process around the cards, a child of the guard app (GUARD-APP-PLAN 3 and 6).

It builds the guard's engine, socket server and ticker as ``run_guard`` does, with no terminal. The app sends clicks on
stdin and reads state lines on stdout, one JSON object each. Clicks come only over that pipe, and the host starts only
when its direct parent is the installed guard app: no socket operation grants, binds, answers or unlocks.

The cards are an object with ``snapshot() -> state dict``, ``click(card, button) -> result``, ``stop() -> result`` and
``tick()``; a result is a mapping with ``ok`` and ``text`` (and ``pid``, the chat it was about, if known), or ``(ok, text)``.
They are called from the main loop only.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import pwd
import queue
import signal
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
)
from threeds_mcp.guard import PROMPT_GRACE_S, GuardEngine, listener_mode, make_udp_sender, pid_is_alive
from threeds_mcp.guardapp import page, waitcmd
from threeds_mcp.guardapp.claim import RETRY_SEND_S, Claim
from threeds_mcp.guardapp.flows import FULL_OFF, TESTS, FlowParts, Flows
from threeds_mcp.guardapp.pagefiles import PageFiles
from threeds_mcp.server.answers import REASK_GAP_S
from threeds_mcp.unattended import controlcmd, seats, windowlock
from threeds_mcp.unattended.keeper import sleep_seconds

APP_ID = "org.threeds-mcp.guard"
APP_NAME = "3ds-mcp guard.app"
APP_EXE = "3ds-mcp-guard"
QUESTION_S = 120.0  # a question with no time of its own (section 2)
CLICK_GRACE_S = 1.0  # a yes-button of a card younger than this is refused (section 3)
ALIVE_LIMIT_S = 5.0  # without a sign of life from the app for this long it counts as hung
LOOK_S = 2.0  # how often an unclaimed host looks again
LOOP_S = 0.02
WRITER_END_S = 1.0
MAX_LINE_BYTES = 4096
HOST_CARD_BASE = 1_000_000_000  # card numbers of the host's own card, far from the cards'
EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
NOT_THE_APP = "the guard app's host starts only from the installed guard app"
GONE_CARD = "NOT COUNTED. That card is gone."
TOO_EARLY = "NOT COUNTED. Click again when the button is blue."
PAGE_TOO_EARLY = "NOT COUNTED. Wait a second, then click again."  # a page button does not turn blue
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
    retry_s: float = RETRY_SEND_S
    flows: FlowParts = field(default_factory=FlowParts)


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
        self._page: dict[str, tuple[bool, float | None]] = {}  # the page's buttons: (yes, when it went out as one)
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

    def judge_page(self, button: str) -> str:
        """As ``judge``, for a button of the switches page: each yes-button has its own second."""
        with self._ready:
            if button not in self._page:
                return GONE_CARD
            yes, since = self._page[button]
            if yes and (since is None or self._clock() - since < CLICK_GRACE_S):
                return PAGE_TOO_EARLY
            return ""

    def _note_page(self, line: dict[str, Any]) -> None:
        rows = (line.get("page") or {}).get("rows") or []
        buttons = [button for row in rows for button in row.get("buttons") or [] if not button.get("off")]
        with self._ready:
            before = self._page
            self._page = {}
            for button in buttons:
                was_yes, since = before.get(button["id"], (False, None))
                yes = bool(button.get("yes"))
                self._page[button["id"]] = (yes, since if yes and was_yes else None)

    def _page_went_out(self) -> None:
        with self._ready:
            now = self._clock()
            self._page = {ident: (yes, now if yes and since is None else since)
                          for ident, (yes, since) in self._page.items()}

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
            if line["t"] == "state":
                self._note_page(line)
            data = (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            try:
                while data:
                    data = data[os.write(self._fd, data) :]
            except OSError:  # the app is gone; the reader sees it too
                return
            if new:
                with self._ready:
                    self._sent_at = self._clock()
            if line["t"] == "state":
                self._page_went_out()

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
        self.sock_path = Path(guard_socket_path())
        self._claim_now = Claim(parts, self.sock_path)
        self._offset = 0  # of this claim's card numbers: a number is never used twice
        self._highest = 0
        self.flows = Flows(parts.flows, clock=parts.clock, wanted=parts.wanted, claimed=lambda: self._claim_now.claimed,
                           claim=self._take, let_go=self._let_go,
                           keeper_answers=lambda: listener_mode(self.sock_path) == "unattended")  # fmt: skip
        self.cards.home = self.flows.home
        self.page = PageFiles(self.flows, lambda: [engine.console_id for engine in self.engine.all_engines()],
                              clock=parts.clock, wall=parts.wall)
        self.flows.full_installed = self.page.full_is_on
        self._parent = parts.getppid()
        self._writer = _Writer(out_fd, parts.clock)
        self._reader = _Reader(in_fd, parts.clock, self._hurry)
        self._hung = False
        self._shown: dict[str, Any] | None = None
        self._next_look = 0.0
        self._host_card = HOST_CARD_BASE
        self._host_shows: tuple = ()
        self._blocked = ""  # "keeper" or "terminal" while another has the console
        self._awake: Any = None
        self._ran_out: list[tuple[int, str, float]] = []  # (pid, question, wall), oldest first as the cards show them
        self.state_path = waitcmd.state_file()
        old = waitcmd.read_state(self.state_path) or {}
        counter = old.get("n")
        self._state: dict[str, Any] = {"v": 1, "n": counter if isinstance(counter, int) else 0, "host": os.getpid(),
                                       "gone": False, "time": None, "again": None, "not_now": None, "unlocked": None}  # fmt: skip
        self._state_dirty = True

    # -- claiming ----------------------------------------------------------------
    @property
    def engine(self) -> GuardEngine:
        return self._claim_now.engine

    @property
    def cards(self) -> Any:
        return self._claim_now.cards

    def _hurry(self) -> None:
        hurry = getattr(self.cards, "hurry", None)
        if hurry is not None:
            hurry()

    def _obstacle(self) -> str:
        """Why the console may not be claimed now: "terminal" (another guard listens), "keeper" (it runs or is wanted), or ""."""
        mode = listener_mode(self.sock_path)
        if mode is not None and mode != "unattended":
            return "terminal"
        if mode == "unattended" or windowlock.held(controlcmd.keeper_lock(self.sock_path)) or self.parts.wanted():
            return "keeper"
        return ""

    def _take(self, take_over: bool = False) -> bool:
        """Claim with this claim's engines; an app's act may push a keeper aside, never a terminal window."""
        if take_over and listener_mode(self.sock_path) not in (None, "unattended"):
            return False
        if not self._claim_now.take(take_over=take_over):
            return False
        self._blocked = ""
        return True

    def _let_go(self) -> None:
        """Close the claim as at quit, keep the process, and make the next claim's parts. No claim by itself for a moment."""
        if not self._claim_now.claimed:
            return
        self.engine.answer_all_confirms("stopped")  # nobody is left to answer a waiting question
        self._claim_now.release()
        self._claim_now = Claim(self.parts, self.sock_path)
        self.cards.home = self.flows.home
        self._offset = self._highest
        self._ran_out = []
        self._blocked = ""
        self._next_look = self.parts.clock() + LOOK_S

    def _look(self) -> None:
        """While nothing is claimed: every ``LOOK_S`` claim the console if nothing is in the way."""
        now = self.parts.clock()
        if now < self._next_look or self.flows.hold:
            return
        self._next_look = now + LOOK_S
        blocked = self._obstacle()
        if not blocked and self._take():
            return
        self._blocked = blocked or "terminal"

    def _kept_from(self) -> bool:
        """True when the keeper has the console; just after a let go nobody has looked yet, so look now."""
        self._blocked = self._blocked or self._obstacle()
        return self._blocked == "keeper"

    def _blocked_state(self) -> dict[str, Any]:
        """The state while the app holds nothing: the pinned card of its own acts, else who has the console."""
        sheet, card, more = self.flows.sheet, None, 0
        if sheet is not None:
            headline, tone, note = sheet.headline, sheet.tone, ""
            shows = ("sheet", sheet.serial)
            card = {"kind": "home", "title": sheet.title, "body": sheet.body, "list": list(sheet.lines),
                    "buttons": [button.as_json() for button in sheet.buttons]}  # fmt: skip
            if sheet.picture:
                card["picture"] = sheet.picture
        elif self._kept_from():
            headline, tone, note = "Unattended mode has the console.", "warn", ""
            buttons = [{"id": "take_over", "label": "Take over", "yes": True, "place": "main"}, TESTS.as_json()]
            if self.flows.full_on():
                buttons.append(FULL_OFF.as_json())
            buttons.append({"id": "quit", "label": "Quit", "yes": False, "place": "second"})
            shows = ("keeper", tuple(button["id"] for button in buttons))
            card = {"kind": "keeper", "title": headline,
                    "body": "Take over to use it here. Unattended mode goes on when you quit this app.", "list": [],
                    "buttons": buttons}  # fmt: skip
        elif not self._blocked:
            headline, tone, note, shows = "Taking the console.", "calm", "", ()
        else:
            headline, tone, note = "An old guard window is open in a terminal.", "warn", "Close it. This app goes on by itself."
            shows = ()
        if shows != self._host_shows:
            self._host_shows = shows
            self._host_card += 1
        if card is not None:
            card = {"id": self._host_card, "left_s": None, "ring": False, **card}
        return {"t": "state", "headline": headline, "tone": tone, "note": note, "more": more, "card": card}

    # -- the app's talk ----------------------------------------------------------
    def _result(self, card: int, button: str, ok: bool, text: str) -> None:
        self._writer.put({"t": "result", "card": card, "button": button, "ok": ok, "text": text})

    def _handle(self, message: dict[str, Any]) -> None:
        kind = message["t"]
        if kind != "quit":
            self.page.seen()
        if kind == "quit":
            if self.flows.password_open:  # the app stays: the child that shows the window is ours
                self._writer.put({"t": "stay"})
                self._result(0, "quit", False, "Close the password window first.")
            else:
                self.stop.set()
        elif kind == "stop":
            self._stop_pressed()
        else:
            card, button = message.get("card"), message.get("button")
            if isinstance(card, int) and not isinstance(card, bool) and isinstance(button, str):
                self._click(card, button)

    def _page_click(self, button: str) -> None:
        refusal = self._writer.judge_page(button)
        if refusal:
            ok, text = False, refusal
        elif button in page.HAND_OVER:
            ok, text = self.flows.act(button)
            if button == FULL_OFF.id and ok:
                self._abort_play("full control off")
        else:
            done = self.page.click(button, self._claim_now.claimed)
            ok, text = done.ok, done.text
            if done.press_off:
                self._abort_play("switched off")
            elif done.ended and self._holds_time(done.ended):
                self._abort_play("chat ended")
        self.page.say(text)
        self._result(page.PAGE_ID, button, ok, text)

    def _abort_play(self, reason: str) -> None:
        """Off, End and the big Off act at once: a press that runs ends with neutral; an idle console gets nothing."""
        if self._claim_now.claimed:
            self.engine.abort_if_playing(reason)

    def _holds_time(self, chat: str) -> bool:
        """True when the time that runs now is the ended ``chat``'s."""
        bound = self.engine.bound_client() if self._claim_now.claimed else None
        return bound is not None and any(seat["chat"] == chat and seat.get("pid") == bound.pid for seat in seats.seats())

    def _click(self, card: int, button: str) -> None:
        if card == page.PAGE_ID:
            self._page_click(button)
            return
        refusal = self._writer.judge(card, button)
        if refusal:
            self._result(card, button, False, refusal)
        elif not self._claim_now.claimed:
            self._blocked_click(card, button)
        else:
            asker = self.engine.latest_unbound()  # before the click: it may bind
            ok, text, pid = _outcome(self.cards.click(card - self._offset, button))
            if ok:
                self._mark(button, pid, asker.pid if asker else None)
            self._result(card, button, ok, text)

    def _blocked_click(self, card: int, button: str) -> None:
        sheet = self.flows.sheet
        if card != self._host_card:
            self._result(card, button, False, GONE_CARD)
        elif sheet is not None and button in (each.id for each in sheet.buttons):
            self._result(card, button, *self.flows.act(button))
        elif sheet is not None or self._blocked != "keeper":
            self._result(card, button, False, GONE_CARD)
        elif button == "quit":
            self._result(card, button, True, "Unattended mode keeps the console.")
            self.stop.set()
        elif button in (FULL_OFF.id, TESTS.id):
            self._result(card, button, *self.flows.act(button))
        elif button != "take_over":
            self._result(card, button, False, GONE_CARD)
        elif not self._cancel_and_take():
            self._result(card, button, False, "NOT taken. Unattended mode did not let go. Try again.")
        else:
            self._result(card, button, True, "DONE. This app has the console.")

    def _cancel_and_take(self) -> bool:
        self.flows.cancel_tests()  # Take over: a running test writes no row
        return self._take(True)

    def _stop_pressed(self) -> None:
        self.flows.cancel_tests()
        if not self._claim_now.claimed:
            if listener_mode(self.sock_path) is not None:  # an abort is always safe to ask for
                ok = guardclient.abort(self.sock_path).get("ok") is True
            else:
                before = sum(each.send_errors for each in self.engine.all_engines())
                self.engine.neutral_burst()
                ok = before == sum(each.send_errors for each in self.engine.all_engines())
            self._result(0, "stop", ok, "STOPPED. Neutral was sent." if ok else "Neutral could NOT be sent. Look at the console.")
            if self.flows.switching or self._blocked == "keeper":
                self.flows.stopped()  # the answer above is out first; the console is taken on the next turn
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
            if id(request) not in self._claim_now.asked:
                self._claim_now.asked[id(request)] = request
                pid = request.client.pid
                self._ran_out = [old for old in self._ran_out if old[:2] != (pid, request.question)]
                if self._state["again"] and self._state["again"]["pid"] == pid:
                    self._state["again"] = None
                    self._state_dirty = True
        for key, request in list(self._claim_now.asked.items()):
            if request.done:
                del self._claim_now.asked[key]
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
        claimed = self._claim_now.claimed
        silent = self.parts.clock() - self._reader.alive_at > ALIVE_LIMIT_S
        if silent and not self._hung and claimed:
            self._end_input("the guard app does not answer")
        self._hung = silent
        if not claimed:
            self._look()
        while not self._reader.inbox.empty() and not self.stop.is_set():
            self._handle(self._reader.inbox.get())
        self.flows.tick()
        if not self._claim_now.claimed:
            state = self._blocked_state()
        else:
            self.cards.tick()
            self._claim_now.retry_failed_sends()
            self._watch_questions()
            state = {**self.cards.snapshot(), "t": "state"}
            if state.get("card"):
                number = state["card"]["id"] + self._offset
                self._highest = max(self._highest, number)
                state["card"] = {**state["card"], "id": number}
        state["page"] = self.page.line(self._claim_now.claimed)
        top = self.page.headline
        if state.get("tone") != "locked" and page.takes_over(state.get("headline", ""), top):
            state["headline"], state["tone"] = top[0], top[1]
        if state != self._shown:
            self._shown = state
            self._writer.put(state)
        self._watch_time()
        self._save_state()

    def run(self) -> int:
        """Serve the app until it quits, goes, or a stop signal; return an exit code."""
        try:
            self.page.seen()
            self._look()
            while not self.stop.is_set() and not self._app_gone():
                ticker = self._claim_now.ticker
                if ticker is not None and (ticker.error is not None or self._claim_now.tick_stop.is_set()):
                    print(f"host: the tick thread failed ({type(ticker.error).__name__})", file=sys.stderr)
                    return EXIT_FAILED
                if self._claim_now.server is not None and not self._claim_now.server.listening():
                    print("host: the socket thread ended", file=sys.stderr)
                    return EXIT_FAILED
                self._step()
                time.sleep(LOOP_S)  # not stop.wait(): a stop signal's handler sets ``stop`` in this thread
            if self._app_gone() and self._claim_now.claimed:
                self._end_input("the guard app is gone")
            return EXIT_OK
        finally:
            self.close()

    def close(self) -> None:
        """End the password window, let the console go (neutral last, lock last), then the goodbye line."""
        neutral_sent = True
        try:
            self.flows.close()
            neutral_sent = self._claim_now.release()
        except Exception:
            neutral_sent = False
            raise
        finally:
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
