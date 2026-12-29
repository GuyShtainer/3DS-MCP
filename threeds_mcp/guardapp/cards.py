"""The cards of the guard app (GUARD-APP-PLAN section 6, part 1): what the window shows and what a click does.

``Cards`` sits on a ``GuardEngine``. ``snapshot()`` gives the state line for the app, ``click(card, button)`` and
``stop()`` act and return the one result line, ``tick()`` notes what happened in between. It opens no pipe and starts no
thread; its one program is ``ps``, asked once per new hello for a name and an age.

The rule it keeps: only ``click`` (a person's act) grants time, answers a question yes or clears anything. ``snapshot``
and ``tick`` never do.
"""

from __future__ import annotations

import calendar
import math
import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from threeds_mcp.guard import Client, ConfirmRequest, GuardEngine, clean_text
from threeds_mcp.run.unknowns import LedgerError, Pending, UnknownLedger
from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S
from threeds_mcp.server.gate import module_update_latch
from threeds_mcp.server.latchfiles import Entry
from threeds_mcp.server.machinelock import LockHolder, MachineLock

SERVE_NAME = "3ds-mcp serve"
RUN_NAMES = frozenset({"3ds-mcp run", "3ds-mcp stress"})  # test runs: a click gives them time, as it does a chat
TIME_NAMES = RUN_NAMES | {SERVE_NAME}  # any other hello'd name is a helper: it may ask, it gets no time
STARTUP_HELLO_S = 60.0  # a server's first hello this soon after its process began is its own start, not a question
NOT_NOW_QUIET_S = 600.0
WARN_LEASE_S = 600.0
PS_TIMEOUT_S = 2.0
LONG_MINUTES = 120
SHORT_MINUTES = 30
STOP_REASON = "stopped"  # never "key n": a stop is not remembered as the owner's no
TAKEN_REASON = "taken over"
TIMEOUT_REASON = "timeout"
# A server says hello again at each refused call: its old connection closes a moment before the new hello arrives.
ABSENT_SHOWN_S = 2.0  # how long a chat that asks stays on its card without a connection
RECONNECT_WAIT_S = 1.0  # how long a click waits for that new hello
RECONNECT_POLL_S = 0.02
UNLOCK_LATCH_WAIT_S = 1.0  # how long an unlock waits for latch.lock: longer and the window stands still
LOST_WITHIN_S = 10.0  # a connection that closes this soon after a give took the time the owner just saw given
LOST_SHOWN_S = 120.0
LOST_HEADLINE = "The time you just gave is lost."
LOST_NOTE = ("The connection closed right after DONE. Nothing has time on the console. "
             "Click Allow again when it asks.")


@dataclass(frozen=True)
class ProcessInfo:
    """What a process table says about one process: its parent and when it began (wall clock, seconds)."""

    ppid: int
    started: float


ProcessTable = Callable[[int], "ProcessInfo | None"]
LockReader = Callable[[Path], "LockHolder | None"]


def ps_process(pid: int) -> ProcessInfo | None:
    """Read one process with ``ps``; None when it is gone or ``ps`` cannot say."""
    try:
        done = subprocess.run(["/bin/ps", "-o", "ppid=,lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"},
                              timeout=PS_TIMEOUT_S, check=True)  # fmt: skip
        fields = done.stdout.decode("ascii", "replace").split()
        started = time.mktime(time.strptime(" ".join(fields[1:6]), "%a %b %d %H:%M:%S %Y"))
        return ProcessInfo(int(fields[0]), started)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, OverflowError):
        return None


def read_lock_holder(directory: Path) -> LockHolder | None:
    """Who holds the console's machine lock, read without taking it."""
    return MachineLock(directory).holder()


@dataclass(frozen=True)
class Button:
    """One button of a card, as the app draws it."""

    id: str
    label: str
    yes: bool = False  # waits for the app's 1 s before it can be pressed
    place: str = "main"

    def as_json(self) -> dict[str, object]:
        return {"id": self.id, "label": self.label, "yes": self.yes, "place": self.place}


ALLOW_LONG = Button("allow_120", "Allow 2 hours", True)
ALLOW_SHORT = Button("allow_30", "Allow 30 minutes", True, "second")
BACK_TO_LONG = Button("allow_120", "Back to 2 hours", True)
GIVE = Button("give_120", "Give it to this chat for 2 hours", True)
GIVE_RUN = Button("give_120", "Give it to this test run for 2 hours", True)
LET_ASK = Button("let_ask", "Let it ask", True)
NOT_NOW = Button("not_now", "Not now", place="second")
YES = Button("yes", "Yes", True)
NO = Button("no", "No", place="second")
AGAIN = Button("again", "I am here. Ask me again", True)
LEAVE = Button("leave", "Leave it at no", place="second")
UNLOCK = Button("unlock", "I looked. Unlock", True, "alone")
NOT_YET = Button("not_yet", "Not yet", place="second")


@dataclass(frozen=True)
class Sheet:
    """A card of the app's own acts, given by the ``home`` function. A ``pinned`` one is shown after questions, locks and
    askers (a ``first`` one before askers too, so no time is given
    while it stands); an unpinned one only fills a quiet time, and lends ``running`` to the card of a chat whose time runs."""

    serial: int
    title: str
    body: str = ""
    lines: tuple[str, ...] = ()
    buttons: tuple[Button, ...] = ()
    headline: str = ""
    tone: str = "calm"
    pinned: bool = True
    first: bool = False
    running: tuple[Button, ...] = ()
    act: Callable[[str], tuple[bool, str]] | None = None
    picture: str | None = None  # a picture file the app draws above the words


@dataclass(frozen=True)
class _Who:
    """One server process as a click knows it: the pid and the code it says at each of its hellos."""

    pid: int
    code: str


@dataclass(frozen=True)
class _View:
    """One state of the window. ``key`` says which card it is: the same key keeps its number (and its ripe buttons), so
    words that change by themselves (the play line, the seconds left) stay out of it."""

    headline: str
    tone: str = "calm"
    note: str = ""
    kind: str = ""  # "" means no card
    key: tuple = ()
    title: str = ""
    body: str = ""
    lines: tuple[str, ...] = ()
    buttons: tuple[Button, ...] = ()
    ring: bool = False
    left_s: int | None = None
    home: Any = None  # the Sheet whose buttons this card carries
    subject: Any = None  # what a click acts on: a server, a question, a ran-out record, what the unlock card showed
    picture: str | None = None


@dataclass(frozen=True)
class _Drawn:
    number: int
    view: _View


@dataclass(frozen=True)
class _RanOut:
    """A question nobody answered in time. It stays until the owner clicks it."""

    serial: int
    pid: int
    helper: bool
    tool: str
    question: str


@dataclass(frozen=True)
class _ConsoleLock:
    """Everything that keeps one console locked, as the card shows it and the click compares it."""

    latched: bool
    reasons: tuple[str | None, tuple[Entry, ...]]
    owed: tuple[tuple[str, str], ...]
    unclear: Pending
    serial: str  # of the guard's own record: a second event with the same words has another one

    @property
    def locked(self) -> bool:
        return self.latched or bool(self.owed) or self.unclear.blocks


@dataclass
class _Chat:
    """What the cards remember of one server process, across its hellos."""

    info: ProcessInfo | None
    parent_started: float | None
    tokens: set[int] = field(default_factory=set)
    quiet_until: float = 0.0  # after "Not now"
    run: bool = False  # it says it is a test run


class Cards:
    """The card controller. Every public method may be called from any thread."""

    def __init__(self, engine: GuardEngine, *, clock: Callable[[], float] | None = None,
                 wall: Callable[[], float] = time.time, processes: ProcessTable = ps_process,
                 lock_holder: LockReader = read_lock_holder,
                 pause: Callable[[float], None] = time.sleep,
                 home: Callable[[], Sheet | None] | None = None) -> None:  # fmt: skip
        """``clock`` (monotonic, for the quiet time) defaults to the engine's own; ``wall`` is used for every time of
        day shown and for a process's age."""
        self._engine = engine
        self._clock = clock or engine.now
        self._wall = wall
        self._processes = processes
        self._lock_holder = lock_holder
        self._pause = pause
        self.home = home or (lambda: None)
        self._recent: dict[_Who, tuple[Client, float]] = {}  # who asked lately, and when it was last connected
        self._mutex = threading.RLock()
        self._drawn: _Drawn | None = None
        self._number = 0
        self._spent = False  # the drawn card was clicked
        self._chats: dict[int, _Chat] = {}  # by pid
        self._asking: dict[int, bool] = {}  # hello token -> is that hello a question
        self._handled: set[int] = set()  # hello tokens already answered (given, bound, not now, taken over)
        self._watched: list[ConfirmRequest] = []
        self._ran_out: list[_RanOut] = []
        self._ran_out_serial = 0
        self._stopped = ""  # the headline of a stop, until time is given again
        self._network_down = False
        self._sends: dict[str, tuple[int, int, bool]] = {}  # id -> (sent, errors, the last one failed)
        self._lock_seen: tuple = ()  # the lock card answered "Not yet": shown on, without a ring
        self._again = 0
        self._not_now = 0
        self._given: tuple[Client, float] | None = None  # who the last give went to, and when
        self._lost_until = 0.0  # until when the window says that the time just given is lost
        self._hurry_until = 0.0  # a Stop waits: until then a click waits for no reconnect

    # -- what the host reads ---------------------------------------------------------
    def marks(self) -> dict[str, int]:
        """Counters for the host's state file: how often "Ask me again" and "Not now" were clicked."""
        with self._mutex:
            return {"again": self._again, "not_now": self._not_now}

    def tick(self) -> None:
        """Note new hellos, questions that ran out and failed sends. It gives and answers nothing."""
        with self._mutex:
            self._observe()

    def snapshot(self) -> dict[str, Any]:
        """The state line (``{"t": "state", ...}``) for what is true now."""
        with self._mutex:
            self._observe()
            view, more = self._view()
            headline, tone, note = view.headline, view.tone, view.note
            if self._network_down:
                headline, tone = "Nothing reaches the network.", "locked"
                note = "macOS may be blocking this app: System Settings, Privacy & Security, Local Network."
            elif down := [ident for ident, (_, _, failed) in self._sends.items() if failed]:
                fine = [ident for ident in self._sends if ident not in down]
                note = f"{', '.join(down)} does not answer. {', '.join(fine)} is fine."
            elif self._clock() < self._lost_until and view.tone != "locked" and view.kind != "question":
                headline, tone, note = LOST_HEADLINE, "warn", LOST_NOTE
            card = self._draw(view)
            return {"t": "state", "headline": headline, "tone": tone, "note": note, "more": more, "card": card}

    def _draw(self, view: _View) -> dict[str, Any] | None:
        """Give the view its card number and remember it: a click is judged against the card last drawn."""
        if not view.kind:
            self._drawn = None
            return None
        if self._drawn is None or self._spent or self._drawn.view.key != view.key:
            self._number += 1
        self._drawn, self._spent = _Drawn(self._number, view), False
        card = {"id": self._number, "kind": view.kind, "title": view.title, "body": view.body, "list": list(view.lines),
                "left_s": view.left_s, "ring": view.ring, "buttons": [button.as_json() for button in view.buttons]}
        return {**card, "picture": view.picture} if view.picture else card

    # -- watching the engine ---------------------------------------------------------
    def _observe(self) -> None:
        self._watch_hellos()
        self._watch_questions()
        self._watch_sends()
        self._watch_given()

    def _watch_given(self) -> None:
        """Say so when the connection a give went to closes right after: the engine ended that time with it."""
        if self._given is None:
            return
        client, when = self._given
        if self._clock() - when >= LOST_WITHIN_S:
            self._given = None
        elif not self._engine.is_connected(client):
            self._given = None
            self._lost_until = self._clock() + LOST_SHOWN_S

    def _watch_hellos(self) -> None:
        for client in reversed(self._engine.hello_clients()):  # oldest first, so "a second time" is the later one
            if client.token in self._asking:
                continue
            chat = self._chat_of(client.pid)
            age = None
            if chat.info is not None:
                age = self._wall() - chat.info.started - (self._engine.now() - client.hello_at)
            chat.tokens.add(client.token)
            chat.run = client.name in RUN_NAMES
            self._asking[client.token] = (client.name != SERVE_NAME or age is None or age > STARTUP_HELLO_S
                                          or len(chat.tokens) > 1)  # fmt: skip

    def _chat_of(self, pid: int) -> _Chat:
        """The record of process ``pid``, read anew for each new hello: a pid that was given to another program starts clean."""
        info = self._processes(pid)
        known = self._chats.get(pid)
        if known is not None and (info is None or known.info is None or info.started == known.info.started):
            return known
        parent = self._processes(info.ppid) if info is not None else None
        chat = self._chats[pid] = _Chat(info, parent.started if parent is not None else None)
        return chat

    def _watch_questions(self) -> None:
        for request in self._engine.waiting_confirms():
            if all(request is not seen for seen in self._watched):
                self._watched.append(request)
                self._ran_out = [old for old in self._ran_out
                                 if (old.pid, old.question) != (request.client.pid, request.question)]  # fmt: skip
        still = []
        for request in self._watched:
            if not request.done:
                still.append(request)
            elif request.reason == TIMEOUT_REASON:
                self._ran_out_serial += 1
                self._ran_out.append(_RanOut(self._ran_out_serial, request.client.pid,
                                             request.client.name not in TIME_NAMES, request.tool, request.question))  # fmt: skip
        self._watched = still

    def _watch_sends(self) -> None:
        """Console by console: one that fails is named; the red headline only when all do."""
        for engine in self._engine.all_engines():
            sent, errors, failed = self._sends.get(engine.console_id, (0, 0, False))
            if engine.send_errors > errors:
                failed = True
            elif engine.packets_sent > sent:
                failed = False
            self._sends[engine.console_id] = (engine.packets_sent, engine.send_errors, failed)
        self._network_down = bool(self._sends) and all(failed for _, _, failed in self._sends.values())

    # -- names -----------------------------------------------------------------------
    def _clock_text(self, wall_time: float) -> str:
        return time.strftime("%H:%M", time.localtime(wall_time))

    def _name(self, pid: int) -> str:
        """"the chat opened at 17:23": when the server's parent began (the chat's own process)."""
        chat = self._chats.get(pid) or self._chat_of(pid)
        if chat.run:
            return "the test run you started"
        if chat.parent_started is None:
            return "a chat whose opening time is not known"
        return f"the chat opened at {self._clock_text(chat.parent_started)}"

    def _who(self, pid: int, helper: bool) -> str:
        return "a helper of Claude" if helper else self._name(pid)

    # -- what is shown ---------------------------------------------------------------
    def _view(self) -> tuple[_View, int]:
        """The most urgent state, and how many further things wait behind it."""
        bound = self._engine.bound_client()
        lease = self._engine.lease_remaining()
        sheet = self.home()
        askers = self._askers(bound)
        questions = self._engine.waiting_confirms()
        waiting = len(questions) + len(askers) + len(self._ran_out)
        update = self._update_open()
        locks = self._lock_states()
        if questions:
            view = self._question_view(questions[0], locked=any(each.locked for each in locks) or update)
        elif update:
            view = _View("Locked until the console's update is settled.", "locked", kind="update", key=("update",),
                         title="Nothing to click. Claude settles it.")  # fmt: skip
        elif any(each.locked for each in locks):
            view = self._lock_view(locks)
        elif sheet is not None and sheet.pinned and (sheet.first or not (askers or self._ran_out)):
            view = self._sheet_view(sheet, _View(sheet.headline, sheet.tone))
        elif askers:
            view = self._asker_view(askers[0], bound, lease)
        elif self._ran_out:
            view = self._ran_out_view(self._ran_out[0])
        elif bound is not None and bound.name in TIME_NAMES and lease is not None:
            view = self._running_view(bound, lease)
            if sheet is not None and sheet.running:
                view = replace(view, buttons=(*view.buttons, *sheet.running), home=sheet)
        else:
            view = self._quiet_view(bound)
            if sheet is not None and sheet.buttons and not view.kind:
                view = self._sheet_view(sheet, view)
        holding = self._holding_line(bound, lease, _chat_pid(view.subject) if view.kind in ("ask", "helper") else None)
        if holding and view.kind not in ("question", "lock", "update"):
            view = replace(view, note=holding)
        behind = waiting - (1 if view.kind in ("question", "ask", "helper", "ran_out") else 0)
        return view, max(0, behind)

    def _sheet_view(self, sheet: Sheet, over: _View) -> _View:
        """``sheet`` as a card, under the headline of ``over``."""
        key = ("home", sheet.serial, tuple(button.id for button in sheet.buttons))
        return replace(over, kind="home", key=key, title=sheet.title, body=sheet.body, lines=sheet.lines,
                       buttons=sheet.buttons, home=sheet, picture=sheet.picture)  # fmt: skip

    def _quiet_view(self, bound: Client | None) -> _View:
        """Nothing waits and nobody's time runs."""
        headline, tone = "Nobody has time on the console.", "calm"
        if self._stopped:
            headline, tone = self._stopped, "warn"
        if bound is None:
            if not self._stopped:
                headline = "Ready. Nobody has time on the console."
            return _View(headline, tone, "Tell Claude in any chat that you are ready. It asks here.")
        if bound.name not in TIME_NAMES:
            return _View(headline, tone, "A helper of Claude was let in to ask its question.")
        return _View(headline, tone, kind="bound", key=("bound", bound.pid, bound.code),
                     title=f"{_sentence(self._name(bound.pid))} had it last.",
                     buttons=(ALLOW_LONG,) if bound.name in RUN_NAMES else (ALLOW_LONG, ALLOW_SHORT),
                     subject=_Who(bound.pid, bound.code))  # fmt: skip

    def _running_view(self, bound: Client, lease: float) -> _View:
        until = self._clock_text(self._wall() + math.ceil(lease))
        playing = self._engine.status()["playing"]
        return _View(f"{_sentence(self._name(bound.pid))} has the console until {until}.",
                     "warn" if lease <= WARN_LEASE_S else "run", kind="running", key=("running", bound.pid),
                     body="Now: sending buttons" if playing else "Now: nothing", buttons=(BACK_TO_LONG,),
                     subject=_Who(bound.pid, bound.code))  # fmt: skip

    def _askers(self, bound: Client | None) -> list[Client]:
        """The chats that ask now, one per server (its newest hello), the ones that may ring first, newest first. One
        whose connection is gone is kept for ``ABSENT_SHOWN_S``, so that a reconnect does not make a new card."""
        now = self._clock()
        found: dict[_Who, Client] = {}
        for client in self._engine.hello_clients():  # newest first
            if self._asking.get(client.token) and client.token not in self._handled:
                found.setdefault(_Who(client.pid, client.code), client)
        self._recent.update({who: (client, now) for who, client in found.items()})
        self._recent = {who: seen for who, seen in self._recent.items() if now - seen[1] < ABSENT_SHOWN_S}
        for who, (client, _) in self._recent.items():
            if client.token not in self._handled:
                found.setdefault(who, client)
        askers = [c for c in found.values() if bound is None or c.pid != bound.pid]
        return sorted(sorted(askers, key=lambda c: c.token, reverse=True), key=self._is_quiet)

    def _is_quiet(self, client: Client) -> bool:
        chat = self._chats.get(client.pid)
        return chat is not None and self._clock() < chat.quiet_until

    def _asker_view(self, asker: Client, bound: Client | None, lease: float | None) -> _View:
        ring = not self._is_quiet(asker)
        holder = bound if bound is not None and lease is not None and bound.name in TIME_NAMES else None
        if asker.name not in TIME_NAMES:
            lines = ("The chat that has the console loses its time.",) if holder is not None else ()
            return _View("Claude wants to ask you one question.", "warn", kind="helper", ring=ring,
                         key=("helper", asker.pid, asker.code, holder is not None), title="A helper of Claude",
                         body="It gets no time. The chat has to ask again afterwards.", lines=lines,
                         buttons=(LET_ASK, NOT_NOW), subject=_Who(asker.pid, asker.code))  # fmt: skip
        run = asker.name in RUN_NAMES
        title = f"{_sentence(self._name(asker.pid))}."
        wants = "A test run you started wants the console."
        if holder is None:
            return _View(wants if run else "A chat wants to use the console.", "warn", kind="ask", ring=ring,
                         key=("ask", asker.pid, asker.code), title=title,
                         buttons=(ALLOW_LONG, NOT_NOW) if run else (ALLOW_LONG, ALLOW_SHORT, NOT_NOW),
                         subject=_Who(asker.pid, asker.code))  # fmt: skip
        return _View(wants if run else "Another chat wants the console.", "warn", kind="ask", ring=ring,
                     key=("take", asker.pid, asker.code, holder.pid), title=title,
                     body=f"This takes it from {self._name(holder.pid)}, and answers its open questions with no.",
                     buttons=(GIVE_RUN if run else GIVE, NOT_NOW), subject=_Who(asker.pid, asker.code))  # fmt: skip

    def _question_view(self, request: ConfirmRequest, *, locked: bool) -> _View:
        helper = request.client.name not in TIME_NAMES
        left = request.timeout_s - (self._engine.now() - request.asked_at)
        return _View(f"{_sentence(self._who(request.client.pid, helper))} asks:", "locked" if locked else "warn",
                     "The console is locked." if locked else "", kind="question", ring=True,
                     key=("question", id(request)), title="The question", body=request.question,
                     lines=(f"A yes allows this one thing, asked for by {request.tool}.",), buttons=(YES, NO),
                     left_s=max(0, math.ceil(left)), subject=request)  # fmt: skip

    def _ran_out_view(self, old: _RanOut) -> _View:
        return _View("Nobody answered. So the answer was no.", "warn", kind="ran_out", key=("ran_out", old.serial),
                     title=f"Nothing was approved. {_sentence(self._who(old.pid, old.helper))} had asked:",
                     body=old.question, buttons=(AGAIN, LEAVE), subject=old)  # fmt: skip

    def _holding_line(self, bound: Client | None, lease: float | None, asker: int | None) -> str:
        """Who holds the machine lock, when it is neither the chat whose time runs nor the chat that asks on this card."""
        for engine in self._engine.all_engines():
            holder = self._lock_holder(engine.state)
            if holder is None or holder.pid == asker or (bound is not None and lease is not None and holder.pid == bound.pid):
                continue
            who = _sentence(self._name(holder.pid))
            chat = self._chats.get(holder.pid)
            if chat is not None and chat.run:
                return f"{who} still holds the console. It lets go when it ends."
            if holder.last_used_wall is None:
                return f"{who} still holds the console. Tell Claude in that chat: let the console go."
            free = self._clock_text(holder.last_used_wall + LOCK_IDLE_RELEASE_S)
            return f"{who} still holds the console. It lets go by {free}, or tell Claude in that chat: let the console go."
        return ""

    # -- the lock --------------------------------------------------------------------
    def _update_open(self) -> bool:
        return any(module_update_latch(engine.state) is not None for engine in self._engine.all_engines())

    def _lock_states(self) -> tuple[_ConsoleLock, ...]:
        """Each console's latch, owed reasons and unclear calls, after a try to write what is owed."""
        states = []
        for engine in self._engine.all_engines():
            engine.save_latch()
            latched = engine.latch_state()[0]
            own, pending = engine.latch_snapshot()
            states.append(_ConsoleLock(latched, (own, tuple(pending)), tuple(engine.owed_reasons()),
                                       UnknownLedger(engine.state).state(),
                                       engine._latch_serial))  # noqa: SLF001  # fmt: skip
        return tuple(states)

    def _lock_view(self, locks: tuple[_ConsoleLock, ...]) -> _View:
        lines: list[str] = []
        for number, each in enumerate(locks, 1):
            where = f"console {number}: " if len(locks) > 1 else ""
            lines += [where + text for text in _lock_lines(each)]
        return _View("Locked. Something on the console is not clear.", "locked", kind="lock",
                     ring=self._lock_seen != ("lock", repr(locks)), key=("lock", repr(locks)),
                     title="Look at the console first.", lines=tuple(lines), buttons=(UNLOCK, NOT_YET), subject=locks)  # fmt: skip

    def _unlock(self, shown: tuple[_ConsoleLock, ...]) -> tuple[bool, str]:
        """Clear exactly what the card showed: the unclear calls first, so a half failure leaves the latch."""
        engines = self._engine.all_engines()
        with self._engine._lock:  # noqa: SLF001 - no reason may arrive between the compare and the clear
            if self._lock_states() != shown:
                return False, "NOT UNLOCKED. Something changed. Read the card again."
            for engine, each in zip(engines, shown, strict=True):
                if not each.unclear.blocks:
                    continue
                try:
                    if not UnknownLedger(engine.state).clear_shown(each.unclear):
                        return False, "NOT UNLOCKED. Something new arrived. Read the card again."
                except LedgerError:
                    return False, "NOT UNLOCKED. The list of unclear calls could not be cleared."
            for engine, each in zip(engines, shown, strict=True):
                if not (each.latched or each.owed):
                    continue
                cleared, _fresh = engine.clear_if_unchanged((each.reasons[0], list(each.reasons[1])),
                                                            lock_wait_s=UNLOCK_LATCH_WAIT_S)
                if not cleared:
                    return False, "NOT UNLOCKED. Something new arrived or could not be written. Read the card again."
        if any(each.locked for each in self._lock_states()):
            return False, "NOT UNLOCKED. Something is still not clear. Read the card again."
        return True, "Unlocked."

    # -- the person's acts -----------------------------------------------------------
    def click(self, card: int, button: str) -> dict[str, Any]:
        """Act on a click and return its one result line. A click for a card that is gone does nothing."""
        with self._mutex:
            self._observe()
            drawn = self._drawn
            if (drawn is None or self._spent or card != drawn.number
                    or button not in (each.id for each in drawn.view.buttons)):  # fmt: skip
                return _result(card, button, False, "NOT COUNTED. That card is gone.")
            self._spent = True
            if button == "not_yet":
                self._lock_seen = drawn.view.key
            ok, text = self._act(drawn.view, button)
            result = _result(card, button, ok, text)
            pid = _chat_pid(drawn.view.subject)
            if isinstance(pid, int):
                result["pid"] = pid
            return result

    def _act(self, view: _View, button: str) -> tuple[bool, str]:
        if view.home is not None and button in (each.id for each in (*view.home.buttons, *view.home.running)):
            return view.home.act(button)
        if button in ("allow_120", "give_120"):
            return self._give(view.subject, LONG_MINUTES)
        if button == "allow_30":
            return self._give(view.subject, SHORT_MINUTES)
        if button == "let_ask":
            return self._let_ask(view.subject)
        if button == "not_now":
            return self._say_not_now(view.subject)
        if button in ("yes", "no"):
            return self._answer(view.subject, button == "yes")
        if button in ("again", "leave"):
            return self._settle_ran_out(view.subject, button == "again")
        if button == "unlock":
            return self._unlock(view.subject)
        return True, "Still locked. Nothing was changed."

    def hurry(self) -> None:
        """A Stop is waiting behind the click that runs: end that click's wait for a reconnect. Takes no lock."""
        self._hurry_until = time.monotonic() + RECONNECT_WAIT_S

    def _newest(self, who: _Who) -> Client | None:
        """The server's newest hello: a click goes to it even when the card was drawn for an older one. Same pid AND
        same code, so no other program gets what the card was about (P6). A server that is just saying hello again is
        waited for, ``RECONNECT_WAIT_S`` at most, and not at all while a Stop waits (``hurry``)."""
        deadline = time.monotonic() + RECONNECT_WAIT_S
        while True:
            for client in self._engine.hello_clients():
                if _Who(client.pid, client.code) == who:
                    return client
            now = time.monotonic()
            if now >= deadline or now < self._hurry_until:
                return None
            self._pause(RECONNECT_POLL_S)

    def _take_from_others(self, client: Client, bound: Client | None) -> None:
        """After ``client`` was bound: the other chat's open questions end, not as the owner's no. ``bound`` is who
        had the console before."""
        for request in self._engine.waiting_confirms():
            if request.client.pid != client.pid:
                self._engine.answer_confirm(request, False, TAKEN_REASON)
        if bound is not None and bound.pid != client.pid:
            self._handled.add(bound.token)

    def _give(self, who: _Who, minutes: int) -> tuple[bool, str]:
        gone = False, "NOT GIVEN. The chat is gone. Tell Claude to try again."
        client = self._newest(who)
        if client is None or client.name not in TIME_NAMES:
            return gone
        bound = self._engine.bound_client()
        if not self._engine.grant_and_bind(minutes, client):
            return gone
        self._take_from_others(client, bound)
        self._handled.add(client.token)
        self._recent.pop(who, None)
        self._stopped = ""
        self._given, self._lost_until = (client, self._clock()), 0.0
        lease = self._engine.lease_remaining() or 0.0
        owner = "test run" if client.name in RUN_NAMES else "chat"
        return True, f"DONE. The {owner} has the console until {self._clock_text(self._wall() + math.ceil(lease))}."

    def _let_ask(self, who: _Who) -> tuple[bool, str]:
        client = self._newest(who)
        if client is None:
            return False, "NOT GIVEN. The helper is gone. Tell Claude to try again."
        bound = self._engine.bound_client()
        if not self._engine.bind(client):
            return False, "NOT GIVEN. The helper is gone. Tell Claude to try again."
        self._take_from_others(client, bound)
        self._handled.add(client.token)
        self._recent.pop(who, None)
        self._lost_until = 0.0
        return True, "DONE. It can ask now. It has no time."

    def _say_not_now(self, who: _Who) -> tuple[bool, str]:
        self._handled.update(c.token for c in self._engine.hello_clients() if c.pid == who.pid)
        self._recent.pop(who, None)
        chat = self._chats.get(who.pid)
        if chat is not None:
            chat.quiet_until = self._clock() + NOT_NOW_QUIET_S
        self._not_now += 1
        self._lost_until = 0.0
        return True, "Not now. Nothing was given."

    def _answer(self, request: ConfirmRequest, yes: bool) -> tuple[bool, str]:
        reason = "key y" if yes else "key n"  # "key n" is the only no today's servers remember as the owner's
        if not request.done:
            self._engine.answer_confirm(request, yes, reason)
        if request.reason != reason:
            return False, "NOT COUNTED. The question had already ended."
        return True, "YES, answered." if yes else "NO, answered."

    def _settle_ran_out(self, old: _RanOut, again: bool) -> tuple[bool, str]:
        self._ran_out = [each for each in self._ran_out if each.serial != old.serial]
        if not again:
            return True, "Left at no."
        self._again += 1
        return True, "Claude will be asked to ask again. Nothing is approved yet."

    def stop(self) -> dict[str, Any]:
        """Stop everything: no more time, neutral to every console, open questions end. Always works."""
        with self._mutex:
            self._observe()
            errors = sum(each.send_errors for each in self._engine.all_engines())
            self._engine.end_lease()  # first: no new script can start after the abort
            self._engine.note_person_stop()  # counted first: a play that ends by the abort already sees it
            self._engine.abort(STOP_REASON)
            self._engine.answer_all_confirms(STOP_REASON)
            sent = sum(each.send_errors for each in self._engine.all_engines()) == errors
            self._stopped = ("STOPPED. Neutral was sent." if sent else
                             "STOPPED. Neutral could not be sent. Look at the console.")  # fmt: skip
            self._given, self._lost_until = None, 0.0
            self._spent = True  # a card drawn before the stop cannot be clicked any more
            return _result(0, "stop", sent, self._stopped)


def _lock_lines(state: _ConsoleLock) -> list[str]:
    """The card's words for one console: every reason once, then the unclear calls. Run labels are left out."""
    own, pending = state.reasons
    texts = ([own] if own else []) + [entry.text for entry in pending] + [reason for reason, _cls in state.owed]
    lines = list(dict.fromkeys(clean_text(text) for text in texts))
    if state.latched and not lines:
        lines.append("latched")
    unclear = state.unclear
    lines += [f"unclear call: {_local_time(e.get('t'))} {clean_text(e.get('tool', '?'))}" for e in unclear.entries]
    if unclear.corrupt:
        lines.append("The list of unclear calls is damaged.")
    elif unclear.count > len(unclear.entries):
        lines.append(f"and {unclear.count - len(unclear.entries)} more, not listed")
    return lines


def _chat_pid(subject: object) -> object:
    """The process number of the chat a drawn card was about; anything but an int means it was about no one chat."""
    if isinstance(subject, ConfirmRequest):
        return subject.client.pid
    if isinstance(subject, (_RanOut, _Who)):
        return subject.pid
    return subject


def _local_time(stamp: object) -> str:
    """The ledger's UTC stamp as the owner's day and time."""
    try:
        seconds = calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return "at an unknown time"
    return time.strftime("%d %b %H:%M", time.localtime(seconds))


def _sentence(name: str) -> str:
    """``name`` with its first letter as a capital, to start a sentence."""
    return name[:1].upper() + name[1:]


def _result(card: int, button: str, ok: bool, text: str) -> dict[str, Any]:
    return {"t": "result", "card": card, "button": button, "ok": ok, "text": text}
