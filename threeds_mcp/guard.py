"""The guard: ``3ds-mcp guard``, the foreground program that executes all input.

Three layers, so the safety logic is testable without a terminal:

* ``GuardEngine`` is a pure, tick-driven state machine. It owns the lease (in memory
  only), the playing script and the neutral tail. The clock and the packet sender are
  injected; ``tick()`` is called 60 times a second by the loop.
* ``GuardServer`` is the Unix-socket front (mode 0600, JSON lines, ops ``status``, ``play``,
  ``abort`` and, since protocol 2, ``hello``, ``confirm`` and ``latch``: there is NO grant
  operation and NO socket op that clears the latch).
* ``KeyHandler`` + ``run_loop`` + ``run_guard`` are the thin TTY layer (termios/poll).

Safety properties (each has a test):

* One full 20-byte packet on every tick while a script plays; idle means silent.
* Every script, abort and shutdown ends in the exact neutral packet; after a script a
  bounded tail repeats it (the next tick, then every 250 ms for 2 s); a new play may
  cut the tail short.
* A client that disconnects mid-script aborts it; ``abort`` sends neutral at once.
* Neutral on start, on ``q``, on SIGINT/SIGTERM/SIGHUP, on Ctrl-Z (before stopping) and at
  exit. SIGKILL and laptop sleep cannot be caught: the console keeps the last state, and
  ``3ds-mcp neutral`` is the cure.
* Ticking runs on its own thread, never behind terminal output (output is non-blocking and
  drops frames) and a stall watchdog aborts a script whose tick is more than 100 ms late.

Binding (strict by default; ``guard --phase0`` restores "any local process may play until the
first hello", for the Phase 0 sittings only): ``hello`` returns a random per-hello token; every
``play`` and ``confirm`` must send it and come from the bound pid, which must still be alive. The
binding, its lease and its script end when the hello connection closes, the pid dies or another
client is bound. The latch records are re-read before every play and confirm and on every status.

Honest limit of the lease: it is granted by "a keypress on a TTY". The guard refuses to
run without a terminal, but a program that allocates a pty (``script``, expect, pexpect)
can type that key too; this is a convention that the assistant is not given a terminal,
not a boundary that a hostile local process cannot cross.
"""

from __future__ import annotations

import atexit
import errno
import json
import os
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import sys
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from threeds_mcp import __version__, guardclient
from threeds_mcp.config import ONE_CONSOLE_ID
from threeds_mcp.config import state_dir as default_state_dir
from threeds_mcp.guardapp import words
from threeds_mcp.hostdigest import digests_equal, host_digest
from threeds_mcp.ir import neutral_packet, send_neutral_sequence
from threeds_mcp.server.latchfiles import (
    OTHER_CLASS,
    POWER_CLASS,
    POWER_FILE,
    Entry,
    _write_entries,
    class_of,
    latch_lock,
    log_latch,
    needs_person,
    new_serial,
    read_entries,
    stricter_class,
    write_pending,
)
from threeds_mcp.server.latchlog import append_event
from threeds_mcp.script import (
    ScriptError,
    Step,
    script_from_json,
    ticks_for,
    total_ms,
    validate_script,
)
from threeds_mcp.unattended import windowlock

if TYPE_CHECKING:  # type names only: at run time the guard takes only windowlock from unattended/
    from threeds_mcp.unattended.rules import KeeperRules, Peer

TICK_S = 1 / 60
TAIL_INTERVAL_S = 0.25
TAIL_DURATION_S = 2.0
TAIL_PACKETS = int(TAIL_DURATION_S / TAIL_INTERVAL_S) + 1  # next tick, then 8 more
SHUTDOWN_NEUTRALS = 3
STALL_S = 0.1  # a tick this late while playing aborts the script
MAX_JSON_DEPTH = 8
EXIT_ALREADY_RUNNING = 3
TAKEOVER_S = 3.0  # how long a window waits for the keeper to free the socket
LEASE_MIN_MINUTES = 1
LEASE_MAX_MINUTES = 120
MAX_REQUEST_BYTES = 1 << 20
NOT_SENT_REASON = "a packet could not be sent"
ACCEPT_RETRY_S = 0.1  # after an accept that failed
SECOND_REASON_WAIT_S = 0.05  # of latch.lock, held while the engine lock is: more would stop every console's ticks
_EPS = 1e-9

PROTOCOL = 3  # 3: one engine per console, ops that name an id, the host digest (MULTI-CONSOLE 2.6); 2 had one console
FEATURES = ("hello", "confirm", "latch", "bind", "consoles")
LATCH_FILE = "latch.json"  # guard-owned
PENDING_FILE = "latch-pending.json"  # server-written when the guard was gone
CONFIRM_DEFAULT_S = 60.0
CONFIRM_MAX_S = 120.0
PROMPT_GRACE_S = 0.3  # keys typed before a confirm was drawn plus this are discarded
BELL_MIN_GAP_S = 5.0  # the window rings at most this often (HF-GV)
UNANSWERED_REASONS = ("timeout", "client gone")  # a confirm that ended with no key press
BELL_REFLEX_S = 1.0  # after a bell, y and Enter in a key prompt are discarded this long (M3: a bell must not train a reflex y)
COUNTDOWN_STEP_S = 5  # the waiting-confirm row counts down in whole steps of this many seconds
BELL = "\a"
HOST_UNREACHABLE_HINT = " (on a Mac: Local Network privacy for the app running the guard)"
MAX_TEXT = 200
# A confirm question may be longer: a manifest's first sight lists every path and size in full (W1-6). It is the
# last line of a full-screen redraw, so it wraps instead of being cut on screen; control characters are still replaced.
MAX_QUESTION = 1000
MAX_NAME = 64
MAX_CODE = 16

BANNER = (
    "3ds-mcp guard: run this under `caffeinate` (a sleeping laptop stops the packets). "
    "A SIGKILL or laptop sleep leaves the last input HELD on the console: "
    "run `3ds-mcp neutral` from any terminal. "
    "The lease is granted by a keypress on a TTY in this window; that is a convention, "
    "not a barrier against a program that opens its own pty."
)


@dataclass
class _Play:
    """One playing script (internal)."""

    steps: tuple[Step, ...]
    packets: list[bytes]
    step_starts: dict[int, int]  # tick index -> step index
    next_tick: int = 0
    sent_ms: list[float] = field(default_factory=list)
    status: str | None = None  # "done" | "aborted"
    reason: str = ""
    anchor_wall: float = 0.0
    anchor_mono: float = 0.0
    finished: threading.Event = field(default_factory=threading.Event)
    console_id: str = ONE_CONSOLE_ID
    owner: int | None = None  # keeper mode: the token of the client that asked for it
    step_left: bool = False  # a packet of the current step left the Mac
    failing_since: float | None = None  # engine clock of the first of the failed sends in a row


@dataclass(frozen=True)
class PlayOutcome:
    """The engine's answer to a finished play (also what the socket replies with)."""

    ok: bool
    status: str
    error: str
    sent_ms: list[float]
    anchor_wall: float
    anchor_mono: float


def clean_text(value: object, limit: int = MAX_TEXT) -> str:
    """Return ``value`` as one line of printable text, cut to ``limit`` (terminal-safe).

    Anything a client sends is shown in the guard window, so control characters (escape
    sequences included) are replaced before they can reach the terminal.
    """
    text = value if isinstance(value, str) else ""
    return "".join(c if c.isprintable() else "?" for c in text)[:limit]


def _record_reason(path: Path) -> str | None:
    """Inspect a latch record: None when it is absent, else the reason it stands for.

    Only ENOENT means "absent". Any other error (an unreadable state dir, a symlink, a
    directory, bad JSON) is a record that cannot be trusted, so it latches. ``Path.exists()``
    is not used: it hides permission errors.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{path.name} unreadable ({errno.errorcode.get(exc.errno or 0, 'error')})"
    if stat.S_ISLNK(mode):
        return f"{path.name} unreadable (a symlink)"
    if not stat.S_ISREG(mode):
        return f"{path.name} unreadable (not a file)"
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.loads(handle.read(MAX_REQUEST_BYTES))
    except (OSError, ValueError, RecursionError):
        return f"{path.name} unreadable"
    reason = data.get("reason") if isinstance(data, dict) else None
    return str(reason) if isinstance(reason, str) and reason else f"{path.name} present"


def pid_is_alive(pid: int) -> bool:
    """True when a process with ``pid`` exists (EPERM counts as existing). Never raises."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def peer_pid(sock: socket.socket) -> int | None:
    """Return the pid of the process on the other end of a Unix socket, or None if unknown.

    macOS: ``LOCAL_PEERPID``; Linux: ``SO_PEERCRED``. Never raises.
    """
    try:
        if sys.platform == "darwin":
            return int(sock.getsockopt(0, 2))  # SOL_LOCAL=0, LOCAL_PEERPID=2
        size = struct.calcsize("3i")
        pid, _uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
        return int(pid)
    except (OSError, AttributeError, struct.error):
        return None


@dataclass(frozen=True)
class Client:
    """A program that said ``hello`` and keeps its connection open."""

    token: int
    pid: int
    name: str
    code: str
    secret: str = field(default="", repr=False, compare=False)  # the hello reply's token: never shown or logged
    hello_at: float = field(default=0.0, repr=False, compare=False)  # engine clock at the hello: the chooser shows its age
    peer: Peer | None = field(default=None, repr=False, compare=False)  # keeper mode: who the rules admitted

    def label(self) -> str:
        """Return ``name pid P, code C`` for the window and the prompts."""
        return f"{self.name} pid {self.pid}, code {self.code}"


@dataclass
class ConfirmRequest:
    """One pending yes/no question from the bound client (internal)."""

    client: Client
    tool: str
    question: str
    timeout_s: float
    event: threading.Event = field(default_factory=threading.Event)
    answer: bool = False
    reason: str = ""
    drawn_at: float | None = None  # engine clock when the window first showed it
    asked_at: float = 0.0  # engine clock when it was queued (display only: the countdown row)
    hold_s: float = 0.0  # how long after it is drawn a key may not answer it (R-5: the confirm before it ended unanswered)

    @property
    def done(self) -> bool:
        """Whether it has been answered, timed out or cancelled."""
        return self.event.is_set()


class GuardEngine:
    """The tick-driven guard state machine (no sockets, no terminal)."""

    def __init__(
        self,
        send: Callable[[bytes], None],
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        host: str = "",
        state: Path | None = None,
        phase0: bool = False,
        pid_alive: Callable[[int], bool] = pid_is_alive,
        sleep: Callable[[float], None] = time.sleep,
        console_id: str = ONE_CONSOLE_ID,
        shared: GuardEngine | None = None,
        rules: KeeperRules | None = None,
    ) -> None:
        """One engine serves one console. The first engine of a guard owns the lease, the binding and the confirms; each engine
        added with ``add_console`` shares them (one critical section, one lock) and has its own play, tail, sender, counters and latch.

        With ``rules`` (the keeper, no person) there is no binding and no lease: every hello'd client the rules admit may play."""
        if rules is not None and phase0:
            raise ValueError("phase0 has no rules")
        self.rules = rules  # read from the root only
        self.console_id = console_id
        self._shared = shared
        self.members: dict[str, GuardEngine] = {console_id: self}
        self._send_raw = send
        self._sleep = sleep  # the neutral step's waits (PLAN 4.3)
        self.phase0 = phase0  # True: any local process may play until the first hello (the sittings)
        self._pid_alive = pid_alive
        self._clock = clock
        self._wall = wall
        self.host = host
        self._lock = shared._lock if shared is not None else threading.RLock()
        self._lease_until: float | None = None
        self._play: _Play | None = None
        self._tail_left = 0
        self._tail_next_at = 0.0
        self.actions: deque[str] = deque(maxlen=10)
        self.send_errors = 0
        self.person_stops = 0  # the e, n and q keys so far; only the root's is counted
        self.front = words.WINDOW  # which guard a person acts in; the guard app's host says APP
        self.packets_sent = 0
        self._closed = False  # set by close()/shutdown_neutral(): no play packet may follow
        self._closed_neutral_sent = False
        self.state = Path(state) if state is not None else default_state_dir()
        self._latched = False
        self._latch_reason = ""
        self._latch_serial = ""  # of the guard's own record
        self._latch_cls = OTHER_CLASS
        self._unrecorded = False  # an event did not reach the disk: what is there is not all that happened
        self._own_unwritten = False  # the last write of latch.json failed
        self._owed: dict[str, str] = {}  # {second reason: class} that did not reach latch-pending.json
        self._hello: dict[int, Client] = {}
        self._bound: Client | None = None
        self._enforcing = False  # phase0 only, sticky: set by the first hello
        self._next_token = 1
        self._confirms: deque[ConfirmRequest] = deque()
        self.last_refusal = ""
        self.last_refusal_pid: int | None = None
        self.last_refusal_at: float | None = None  # engine clock of the latest refusal (display only)
        self.refusals = 0
        self.load_latch()

    # -- the consoles of this guard (protocol 3) ----------------------------------
    @property
    def root(self) -> GuardEngine:
        """The engine that owns the lease, the binding and the confirms."""
        return self._shared or self

    def add_console(self, console_id: str, send: Callable[[bytes], None], host: str, state: Path) -> GuardEngine:
        """Add a console's own engine: its sender, its host, its latch folder, its play; the lease and binding are this engine's."""
        if self._shared is not None:
            return self._shared.add_console(console_id, send, host, state)
        with self._lock:
            if console_id in self.members:
                raise ValueError(f"console {console_id} is already served")
            member = GuardEngine(send, self._clock, self._wall, host=host, state=state, phase0=self.phase0,
                                 pid_alive=self._pid_alive, sleep=self._sleep, console_id=console_id, shared=self)  # fmt: skip
            self.members[console_id] = member
            return member

    def all_engines(self) -> list[GuardEngine]:
        """Every engine this one speaks for: all consoles from the root, itself from a member."""
        with self._lock:
            return list(self.members.values()) if self._shared is None else [self]

    def member(self, console_id: str | None) -> GuardEngine | None:
        """The engine for ``console_id``; None for an id this guard does not serve (no id means the only one, when there is only one)."""
        root = self.root
        if console_id is None:
            return next(iter(root.members.values())) if len(root.members) == 1 else None
        return root.members.get(console_id)

    def digest_of(self) -> str:
        """This console's host digest (B1): it is never printed."""
        return host_digest(self.console_id, self.host)

    # -- helpers -----------------------------------------------------------------
    def _note(self, text: str) -> None:
        self.actions.append(text)

    def _send(self, packet: bytes) -> bool:
        """Send one packet; return whether it left."""
        try:
            self._send_raw(packet)
            self.packets_sent += 1
            return True
        except OSError as exc:  # never silent: shown in status and in the action log
            self.send_errors += 1
            hint = HOST_UNREACHABLE_HINT if exc.errno == errno.EHOSTUNREACH else ""
            self._note(f"SEND ERROR: {exc}{hint}")
            return False

    def _start_tail(self) -> None:
        self._tail_left = TAIL_PACKETS
        self._tail_next_at = 0.0  # due now: the first tail packet goes on the very next tick


    # -- the durable latch -------------------------------------------------------
    def now(self) -> float:
        """Return the engine clock."""
        return self._clock()

    def load_latch(self) -> None:
        """Read ``latch.json`` and ``latch-pending.json`` from the state dir and latch on any record.

        Called at start and again before every play and confirm, on every status and on ``c``,
        so a record the server wrote while the guard ran is noticed (P1). A record that exists
        but cannot be read as ``{"reason": ...}``, or any error other than "file missing" while
        looking (P5), latches the guard. A pending record is copied into ``latch.json`` so the
        latch no longer depends on it, with that record's serial and class: a re-read is not an event. Never un-latches: only
        ``clear_latch`` and ``clear_checked`` do.
        """
        with self._lock:
            found = {name: _record_reason(self.state / name) for name in (LATCH_FILE, PENDING_FILE)}
            reasons = [reason for reason in found.values() if reason is not None]
            if not reasons:
                return
            if not self._latched:
                self._latched = True
                self._latch_reason = clean_text(reasons[0])
                taken = read_entries(self.state / (LATCH_FILE if found[LATCH_FILE] is not None else PENDING_FILE))
                if taken:
                    self._latch_serial, self._latch_cls = taken[0].serial, taken[0].cls
                self._note(f"LATCHED: {self._latch_reason}")
            if found[LATCH_FILE] is None:
                self._persist_latch()

    def _persist_latch(self) -> bool:
        """Write ``latch.json`` atomically with mode 0600; return whether it reached the disk."""
        temp = self.state / (LATCH_FILE + ".tmp")
        record = {"reason": self._latch_reason, "wall": self._wall(), "pid": os.getpid(),
                  "serial": self._latch_serial, "class": self._latch_cls}
        try:
            self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.state / LATCH_FILE)
        except OSError as exc:
            self._own_unwritten = True
            self._note(f"LATCH NOT PERSISTED: {exc}")
            return False
        self._own_unwritten = False
        return True

    def _own_owed(self) -> bool:
        """Latched, and latch.json does not hold the record of memory."""
        return self._latched and (self._own_unwritten or not os.path.lexists(self.state / LATCH_FILE))

    def _write_second(self, text: str, cls: str) -> bool:
        """Append a second reason to latch-pending.json without waiting long (the caller holds the engine lock); one that did
        not get there is owed."""
        try:
            write_pending(text, self.state, console_id=self.console_id, cls=cls, lock_wait_s=SECOND_REASON_WAIT_S)
        except OSError as exc:
            self._unrecorded = True
            self._owed[text] = stricter_class(self._owed.get(text, cls), cls)
            self._note(f"LATCH REASON NOT PERSISTED: {exc}")
            return False
        self._owed.pop(text, None)
        return True

    def save_latch(self) -> bool:
        """Write again what of this console's latch is not on disk; True when nothing is owed. The record keeps its serial and
        class: a retry is not a new event."""
        with self._lock:
            if self._own_owed():
                self._persist_latch()
            for text, cls in list(self._owed.items()):
                self._write_second(text, cls)
            return not (self._own_owed() or self._owed)

    def owed_reasons(self) -> list[tuple[str, str]]:
        """``(reason, class)`` of each reason that is not on disk, the guard's own record first."""
        with self._lock:
            own = [(self._latch_reason, self._latch_cls)] if self._own_owed() else []
            return own + list(self._owed.items())

    def set_latch(self, reason: str, cls: str = OTHER_CLASS) -> bool:
        """Latch and persist; return whether the reason reached the disk. ``cls`` is the latch class (``latchfiles.CLASSES``).

        The first reason is the guard's own record (``latch.json``). A reason that arrives while the console is already latched is
        appended to ``latch-pending.json`` under ``latch.lock`` (M2-1), so ``c`` lists it and ``y`` cannot clear a reason nobody was
        shown. The guard's own text again is a new event of its record: a new serial (a record that has none keeps none).
        """
        with self._lock:
            text = clean_text(reason) or "latched by a client"
            cls = class_of(cls)
            if not self._latched:
                self._latched = True
                self._latch_reason = text
                self._latch_serial, self._latch_cls = new_serial(), cls
                self._note(f"LATCHED: {self._latch_reason}")
                return self._persist_event()
            if text == self._latch_reason:
                self._latch_serial = new_serial() if self._latch_serial else ""
                self._latch_cls = stricter_class(self._latch_cls, cls)
                return self._persist_event()
            persisted = self._persist_latch()
            if not self._write_second(text, cls):
                return False
            self._note(f"LATCHED (another reason): {text}")
            return persisted

    def _persist_event(self) -> bool:
        """Write the guard's own record for a new event, then its history line; return whether the record reached the disk."""
        persisted = self._persist_latch()
        if not persisted:
            self._unrecorded = True
        log_latch(self.state, self.console_id,
                  Entry(self._latch_reason, self.console_id, serial=self._latch_serial, cls=self._latch_cls))
        return persisted

    def latch_snapshot(self) -> tuple[str | None, list[Entry]]:
        """The reasons this console holds now: the guard's own record (one reason, or None) and the pending entries (S3). What ``c``
        shows, and what the clear later takes away and nothing else."""
        with self._lock:
            return _record_reason(self.state / LATCH_FILE), list(read_entries(self.state / PENDING_FILE) or [])

    def clear_latch(self, shown: tuple[str | None, list[Entry]] | None = None) -> bool:
        """Clear what the human was shown (S3, R2-S2) and nothing else; True only when this console is no longer latched.

        Under ``latch.lock`` the whole way (m2-3): the guard's record goes only when it is still the one shown, and the pending file is
        rewritten without the entries shown (deleted only when none are left), so a reason added after the list was drawn survives and
        the console stays latched. ``shown`` None takes what is on disk now. Only the ``c`` key calls this: no socket op does.
        What is taken leaves one ``clear`` line by ``person`` in the history; a history that cannot be written does not stop it.
        """
        return self._clear(shown, strict=False)[0]

    def clear_if_unchanged(self, shown: tuple[str | None, list[Entry]], *,
                           lock_wait_s: float | None = None) -> tuple[bool, tuple[str | None, list[Entry]] | None]:
        """Re-read the reasons and clear ``shown``, all under ``latch.lock`` (m2-3). Returns ``(cleared, fresh)``: when the reasons on
        disk are no longer the ones shown, nothing is cleared and ``fresh`` holds them (the caller shows them again); otherwise ``fresh``
        is None and ``cleared`` says whether the console is free."""
        return self._clear(shown, strict=True, lock_wait_s=lock_wait_s)

    def _clear(self, shown: tuple[str | None, list[Entry]] | None, *, strict: bool,
               lock_wait_s: float | None = None) -> tuple[bool, tuple[str | None, list[Entry]] | None]:
        wait = {} if lock_wait_s is None else {"wait_s": lock_wait_s}  # None: latch_lock's own, long wait
        with self._lock:
            try:
                with latch_lock(self.state, **wait):
                    current = self.latch_snapshot()
                    if strict and current != shown:
                        return False, current
                    taken = shown if shown is not None else current
                    entries = self._log_person_clear(taken)
                    self._remove_shown(taken)
                    if any(entry.cls == POWER_CLASS for entry in entries):  # the person has looked: the power off record goes too
                        for name in (POWER_FILE, POWER_FILE + ".bad"):
                            (self.state / name).unlink(missing_ok=True)
            except OSError as exc:
                self._note(f"latch NOT cleared: {exc}")
                return False, None
            return self._unlatch(), None

    def _unlatch(self) -> bool:
        """After a clear took records from disk: forget the latch in memory and read again; True when the console is free."""
        self._latched = False
        self._latch_reason = ""
        self._latch_serial, self._latch_cls = "", OTHER_CLASS
        self.load_latch()  # a record left behind (a reason that arrived after the list was shown) latches again
        if self._latched:
            self._note("latch NOT fully cleared: a reason arrived after the list was shown")
            return False
        self._unrecorded = self._own_unwritten = False
        self._owed.clear()
        self._note("latch cleared")
        return True

    def _clear_line(self, by: str, entries: list[Entry]) -> dict[str, object]:
        """The history line of a clear of ``entries``."""
        return {"t": self._wall(), "event": "clear", "by": by, "console": self.console_id,
                "serials": [e.serial for e in entries], "classes": [e.cls for e in entries], "texts": [e.text for e in entries]}

    def _log_person_clear(self, taken: tuple[str | None, list[Entry]]) -> list[Entry]:
        """The line for what a person's clear is about to take, and those entries; the caller holds ``latch.lock``."""
        own: list[Entry] = []
        if taken[0] is not None and _record_reason(self.state / LATCH_FILE) == taken[0]:
            own = read_entries(self.state / LATCH_FILE) or []
        entries = own + [e for e in read_entries(self.state / PENDING_FILE) or [] if e in taken[1]]
        if not entries and not self._latched:
            return entries
        try:
            append_event(self.state, self._clear_line("person", entries))
        except OSError as exc:
            self._note(f"clear not written to the latch history: {exc}")
        return entries

    def clear_checked(self, serials: Collection[str], evidence: Mapping[str, object]) -> bool:
        """The machine's clear (UNATTENDED-PLAN 3.7): clear this console's latch when what is on disk is exactly what was checked;
        True only when the console is free. Every refusal changes nothing.

        The caller must have done this: noted ``serials`` before the first step of the check of every latched class, run that
        check with all of it passing, and read directly before this call that the policy still says ``latch.mode = "recover"``.
        ``evidence`` (each check and the value it read) is written to the history before anything is removed. No socket op, no key
        and no tool calls this.
        """
        with self._lock:
            if self.root.rules is None:
                return self._not_cleared("only a keeper with rules clears by machine")
            try:
                with latch_lock(self.state):
                    current = self.latch_snapshot()
                    entries = (read_entries(self.state / LATCH_FILE) or []) + current[1]
                    if not entries:
                        return self._not_cleared("there is no latch on disk")
                    if self._unrecorded:
                        return self._not_cleared("a reason did not reach the disk")
                    if any(needs_person(e) for e in entries):  # an unreadable record has no serial
                        return self._not_cleared("a person must look at this one")
                    if {e.serial for e in entries} != set(serials):
                        return self._not_cleared("the latch is not the one that was checked")
                    if not evidence:
                        return self._not_cleared("there is no evidence")
                    try:
                        append_event(self.state, {**self._clear_line("maint_recover", entries), "evidence": dict(evidence)})
                    except (OSError, TypeError, ValueError, RecursionError) as exc:
                        return self._not_cleared(f"the evidence could not be written ({type(exc).__name__})")
                    self._remove_shown(current)
            except OSError as exc:
                return self._not_cleared(str(exc))
            return self._unlatch()

    def _not_cleared(self, why: str) -> bool:
        self._note(f"latch NOT cleared: {why}")
        return False

    def _remove_shown(self, taken: tuple[str | None, list[Entry]]) -> None:
        """Remove ``taken`` from disk; the caller holds ``latch.lock``. The guard's record goes only when it is still the one taken."""
        if _record_reason(self.state / LATCH_FILE) == taken[0]:
            for name in (LATCH_FILE, LATCH_FILE + ".tmp"):
                (self.state / name).unlink(missing_ok=True)
        entries = read_entries(self.state / PENDING_FILE)
        if entries is None:
            return
        keep = [entry for entry in entries if entry not in taken[1]]
        if not keep:
            (self.state / PENDING_FILE).unlink(missing_ok=True)
        elif len(keep) != len(entries):
            _write_entries(self.state, keep)

    def latch_state(self) -> tuple[bool, str]:
        """Return ``(latched, reason)`` after re-reading both records."""
        with self._lock:
            self.load_latch()
            return self._latched, self._latch_reason

    # -- binding -----------------------------------------------------------------
    def register_hello(self, pid: int, name: str, code: str, peer: Peer | None = None) -> Client:
        """Record a hello'd client (its pid was already checked against the peer pid).

        The returned client carries a fresh random ``secret``: the server sends it back to the
        hello connection only, and every play and confirm must present it.
        """
        with self._lock:
            client = Client(self._next_token, pid, clean_text(name, MAX_NAME), clean_text(code, MAX_CODE),
                            secrets.token_hex(16), self._clock(), peer)  # fmt: skip
            self._next_token += 1
            self._hello[client.token] = client
            self._enforcing = True
            self._note(f"hello: {client.label()}")
            return client

    def _unbind(self, why: str) -> None:
        """Drop the binding (if any), end its lease and abort its script (caller holds the lock)."""
        if self._bound is None:
            return
        label = self._bound.label()
        self._bound = None
        self._note(f"unbound: {label} {why}")
        self.end_lease()  # a new binding always needs a new grant (P6)
        self.abort_if_playing(f"bound client {why}")

    def drop_client(self, client: Client) -> None:
        """A hello connection closed: forget the client, unbind it at once, abort its script."""
        with self._lock:
            self._hello.pop(client.token, None)
            for request in list(self._confirms):
                if request.client.token == client.token:
                    self._finish_confirm(request, False, "client gone")
            if self._bound is not None and self._bound.token == client.token:
                self._unbind("disconnected")
            if self.root.rules is not None:  # its own plays only: another client's go on
                for engine in self.all_engines():
                    play = engine._play
                    if play is not None and play.owner == client.token:
                        self.abort_play(play, "client disconnected")

    def is_connected(self, client: Client) -> bool:
        """True while ``client``'s hello connection is still open (the same hello)."""
        with self._lock:
            return self._hello.get(client.token) is client

    def hello_count(self) -> int:
        """Return how many hello'd clients are connected."""
        with self._lock:
            return len(self._hello)

    def bind(self, client: Client) -> bool:
        """Bind ``client`` (user decision in the window); False if it has already gone.

        Binding a different client than the current one drops the lease first (P6).
        """
        self._need_a_person()
        with self._lock:
            if self._hello.get(client.token) is not client:
                return False
            if self._bound is None or self._bound.token != client.token:
                self._unbind("replaced")
                self.end_lease()
            self._bound = client
            self._note(f"bound: {client.label()}")
            return True

    def grant_and_bind(self, minutes: int, client: Client | None) -> bool:
        """Bind ``client`` (if any) and grant the lease in one step; False when the client is gone.

        Nothing is granted when the client vanished while the user typed (P7). Raises
        ValueError for bad minutes, before anything changes.
        """
        self._need_a_person()
        with self._lock:
            self._check_minutes(minutes)
            if client is not None and not self.bind(client):
                return False
            self.grant(minutes)
            return True

    def bound_client(self) -> Client | None:
        """Return the bound client, if any."""
        with self._lock:
            return self._bound

    def latest_hello(self) -> Client | None:
        """Return the most recent hello'd client (the one a grant or `b` would name)."""
        with self._lock:
            return self._hello[max(self._hello)] if self._hello else None

    def hello_clients(self, *, unbound_only: bool = False) -> list[Client]:
        """Return the hello'd clients, newest first (``unbound_only`` leaves out the bound one)."""
        with self._lock:
            tokens = [t for t in self._hello if not (unbound_only and self._bound is not None and t == self._bound.token)]
            return [self._hello[t] for t in sorted(tokens, reverse=True)]

    def latest_unbound(self) -> Client | None:
        """Return the most recent hello'd client that is not the bound one."""
        with self._lock:
            loose = [t for t in self._hello if self._bound is None or t != self._bound.token]
            return self._hello[max(loose)] if loose else None

    def is_bound_pid(self, pid: int | None) -> bool:
        """True only when ``pid`` is the bound client's pid AND that process still exists.

        A dead bound pid drops the binding here (P3): a forked child can keep the hello socket
        open after the bound process is gone, and the OS may hand its pid to someone else.
        """
        with self._lock:
            bound = self._bound
            if bound is None or pid is None or pid != bound.pid:
                return False
            if not self._pid_alive(bound.pid):
                self._unbind("process exited")
                return False
            return True

    def _refuse(self, op: str, pid: int | None) -> str:
        text = f"{op} from pid {pid}"
        self.refusals += 1
        if text != self.last_refusal:  # a flood must not push everything else out of the log
            self._note(f"REFUSED {text}: not the bound client")
        self.last_refusal = text
        self.last_refusal_pid = pid
        self.last_refusal_at = self._clock()
        # no code here: a code is a secret to the redactor, and n3ds_status shows it (M4)
        return f"not the bound client: {words.allow_client(self.root.front)}"

    def _authorized(self, pid: int | None, secret: object) -> bool:
        """The bound client, by pid AND per-hello token (caller holds the lock)."""
        if not self.is_bound_pid(pid) or self._bound is None:
            return False
        return isinstance(secret, str) and secrets.compare_digest(
            secret.encode("utf-8"), self._bound.secret.encode("utf-8"))  # fmt: skip

    @property
    def enforcing(self) -> bool:
        """True once a hello was seen (only meaningful in ``phase0`` mode)."""
        return self._enforcing

    # -- keeper mode: rules instead of a person -----------------------------------
    def _need_a_person(self) -> None:
        if self.root.rules is not None:
            raise RuntimeError("unattended: there is no person to bind or grant")

    def _admitted(self, pid: int | None, secret: object) -> Client | None:
        """The living hello'd client with this pid AND this per-hello token (caller holds the lock). A dead one is dropped,
        alone."""
        if not isinstance(secret, str):
            return None
        for client in list(self._hello.values()):
            if client.pid != pid or not secrets.compare_digest(secret.encode("utf-8"), client.secret.encode("utf-8")):
                continue
            if self._pid_alive(client.pid):
                return client
            self.drop_client(client)
            return None
        return None

    def _refuse_unattended(self, op: str, pid: int | None, why: str = "unattended: no admitted client") -> str:
        with self._lock:
            self.refusals += 1
            self._note(f"REFUSED {op} from pid {pid}: {why}")
            return why

    def _play_unattended(self, pid: int | None, secret: object, steps: object, console_id: str | None,
                         digest: object) -> tuple[_Play | None, str]:  # fmt: skip
        """``play_for`` of the keeper, on the root. The rules read files, so they run WITHOUT the lock (the 60 Hz tick needs it);
        the client is looked up again in the critical section that starts the script."""
        assert self.rules is not None
        with self._lock:
            engine = self.member(console_id)
            if engine is None:
                return None, "this guard does not serve that console" if console_id else "the play names no console"
            client = self._admitted(pid, secret)
            if client is None:
                return None, self._refuse_unattended("play", pid)
        refusal = self.rules.admit(client.peer, client.name) or self.rules.judge(engine.console_id, engine.host, play=True)
        if refusal:
            return None, self._refuse_unattended("play", pid, refusal)
        try:
            script = validate_script(steps)  # type: ignore[arg-type]
        except ScriptError as exc:
            return None, f"invalid script: {exc}"
        refusal = self.rules.check_script(engine.console_id, script)
        if refusal:
            return None, self._refuse_unattended("play", pid, refusal)
        with self._lock:
            if self._hello.get(client.token) is not client:
                return None, self._refuse_unattended("play", pid)
            if len(self.members) > 1 or digest is not None:
                if not digests_equal(digest, engine.digest_of()):
                    engine._note(f"REFUSED play on {engine.console_id}: host digest differs (GUARD_HOST_MISMATCH)")
                    return None, f"GUARD_HOST_MISMATCH: the host of {engine.console_id} differs between the server and the guard"
            return engine.start_play(script, owner=client.token)

    def check_play_caller(self, pid: int | None, secret: object = None) -> str:
        if self._shared is not None:
            return self._shared.check_play_caller(pid, secret)
        return self._check_play_caller(pid, secret)

    def _check_play_caller(self, pid: int | None, secret: object = None) -> str:
        """Return "" when the caller may play, else the refusal text (and show the refusal).

        Strict by default: only the bound client, with its hello token. In ``phase0`` mode any
        local client may play until the first hello (the sittings' probes).
        """
        with self._lock:
            if (self.phase0 and not self._enforcing) or self._authorized(pid, secret):
                return ""
            return self._refuse("play", pid)

    def check_confirm_caller(self, pid: int | None, secret: object = None) -> str:
        """Return "" when the caller is the bound client with its token, else the refusal text.

        In keeper mode: any admitted client with its token.
        """
        with self._lock:
            if self.root.rules is not None:
                return "" if self._admitted(pid, secret) else self._refuse_unattended("confirm", pid)
            return "" if self._authorized(pid, secret) else self._refuse("confirm", pid)

    # -- confirm -----------------------------------------------------------------
    def request_confirm(self, client_pid: int, question: str, tool: str, timeout_s: float,
                        secret: str | None = None) -> ConfirmRequest | None:  # fmt: skip
        """Queue a question from the bound client; None when it is not bound or the guard is closing.

        The socket always passes the hello ``secret`` (it is checked here, in the same critical
        section as the queueing); with ``secret=None`` only the pid is checked (engine-level callers).
        """
        with self._lock:
            self.load_latch()
            if self._closed:
                return None
            if self.root.rules is not None:  # nobody can say yes: a finished no, never queued
                client = self._admitted(client_pid, secret)
                if client is None:
                    return None
                request = ConfirmRequest(client, clean_text(tool, MAX_NAME), clean_text(question, MAX_QUESTION), 0.0)
                self._finish_confirm(request, False, "unattended")
                return request
            if not self.is_bound_pid(client_pid) or self._bound is None:
                return None
            if secret is not None and not self._authorized(client_pid, secret):
                return None
            bound = max(0.0, min(float(timeout_s), CONFIRM_MAX_S))
            request = ConfirmRequest(self._bound, clean_text(tool, MAX_NAME), clean_text(question, MAX_QUESTION), bound,
                                     asked_at=self._clock())  # fmt: skip
            self._confirms.append(request)
            return request

    def _finish_confirm(self, request: ConfirmRequest, answer: bool, reason: str) -> None:
        if request.event.is_set():
            return
        request.answer, request.reason = answer, reason
        request.event.set()
        was_asked = bool(self._confirms) and self._confirms[0] is request
        try:
            self._confirms.remove(request)
        except ValueError:
            pass
        if was_asked and reason in UNANSWERED_REASONS and self._confirms:
            self._confirms[0].hold_s = BELL_REFLEX_S  # R-5: a key meant for the one that went away must not answer the next

    def answer_confirm(self, request: ConfirmRequest, answer: bool, reason: str = "") -> None:
        """Answer ``request`` (a key press, a timeout or a cancel)."""
        with self._lock:
            self._finish_confirm(request, answer, reason)

    def answer_all_confirms(self, reason: str) -> None:
        """Answer every pending confirm no (quit, shutdown)."""
        with self._lock:
            for request in list(self._confirms):
                self._finish_confirm(request, False, reason)

    def active_confirm(self) -> ConfirmRequest | None:
        """Return the confirm that is currently asked (the oldest), if any."""
        with self._lock:
            return self._confirms[0] if self._confirms else None

    def waiting_confirms(self) -> list[ConfirmRequest]:
        """Return every pending confirm, oldest first (a copy)."""
        with self._lock:
            return list(self._confirms)

    def pending_confirms(self) -> int:
        """Return how many confirms are waiting, the asked one included."""
        with self._lock:
            return len(self._confirms)

    # -- lease -------------------------------------------------------------------
    @staticmethod
    def _check_minutes(minutes: object) -> None:
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise ValueError("minutes must be an integer")
        if not LEASE_MIN_MINUTES <= minutes <= LEASE_MAX_MINUTES:
            raise ValueError(f"minutes must be {LEASE_MIN_MINUTES}-{LEASE_MAX_MINUTES}")

    def grant(self, minutes: int) -> None:
        """Grant a lease of ``minutes`` (1-120). Only the TTY layer calls this."""
        self._need_a_person()
        self._check_minutes(minutes)
        with self._lock:
            self._lease_until = self._clock() + minutes * 60
            self._note(f"lease granted: {minutes} min")

    def lease_remaining(self) -> float | None:
        """Return the seconds left on the lease, or None when there is none."""
        if self._shared is not None:
            return self._shared.lease_remaining()
        with self._lock:
            if self._lease_until is None:
                return None
            left = self._lease_until - self._clock()
            if left <= 0:
                self._lease_until = None
                return None
            return left

    def end_lease(self) -> None:
        """End the lease."""
        with self._lock:
            if self._lease_until is not None:
                self._note("lease ended")
            self._lease_until = None

    def neutral_if_idle(self) -> bool:
        """Ask for the neutral tail again on THIS console, from the next tick; nothing is sent or stopped while a script
        plays on it (False). The keeper's retry after a send that failed."""
        with self._lock:
            if self._play is not None:
                return False
            self._start_tail()
            return True

    # -- playing -----------------------------------------------------------------
    def start_play(self, steps: object, owner: int | None = None) -> tuple[_Play | None, str]:
        """Validate and start a script; return ``(play, "")`` or ``(None, error)``.

        Refused whole when the script is invalid, there is no lease, or one is playing.
        A new play cuts the neutral tail short. The lease is checked here, once. In keeper mode there is no lease: ``owner``, the
        token of an admitted client, is required instead.
        """
        try:
            script = validate_script(steps)  # type: ignore[arg-type]
        except ScriptError as exc:
            return None, f"invalid script: {exc}"
        with self._lock:
            if self._closed:
                return None, "guard is shutting down"
            self.load_latch()  # a pending record written while we run latches now (P1)
            if self._latched:
                return None, f"latched: {self._latch_reason}"
            if self.root.rules is not None:
                if owner is None:
                    return None, "unattended: no admitted client"
            elif self.lease_remaining() is None:
                return None, "no lease"
            if self._play is not None:
                return None, "busy: a script is already playing"
            packets: list[bytes] = []
            starts: dict[int, int] = {}
            for index, step in enumerate(script):
                starts[len(packets)] = index
                packets.extend([step.packet()] * ticks_for(step.ms))
            play = _Play(script, packets, starts, console_id=self.console_id, owner=owner)
            self._play = play
            self._tail_left = 0  # cut the tail short
            self._note(f"play: {len(script)} steps, {total_ms(script)} ms")
            return play, ""

    def play_for(self, pid: int | None, secret: object, steps: object, console_id: str | None = None,
                 digest: object = None) -> tuple[_Play | None, str]:  # fmt: skip
        """Check the caller, the console and its host digest, and start the script in ONE critical section (P4).

        An unbind cannot land between the check and the start. The play runs on ``console_id``'s own engine (one play per console, so
        plays on different ids run at once). With more than one console a request must name its id and carry that console's digest:
        REFUSED ``GUARD_HOST_MISMATCH`` when it differs, nothing is sent (B1). Returns ``(play, "")`` or ``(None, refusal_or_error)``.
        """
        root = self.root
        if root.rules is not None:
            return root._play_unattended(pid, secret, steps, console_id, digest)
        with root._lock:
            engine = root.member(console_id)
            if engine is None:
                return None, "this guard does not serve that console" if console_id else "the play names no console"
            refusal = root.check_play_caller(pid, secret)
            if refusal:
                return None, refusal
            if len(root.members) > 1 or digest is not None:
                if not digests_equal(digest, engine.digest_of()):
                    engine._note(f"REFUSED play on {engine.console_id}: host digest differs (GUARD_HOST_MISMATCH)")
                    return None, f"GUARD_HOST_MISMATCH: the host of {engine.console_id} differs between the server and the guard"
            return engine.start_play(steps)

    def play_outcome(self, play: _Play) -> PlayOutcome:
        """Return the outcome of a finished ``play``."""
        ok = play.status == "done"
        error = "" if ok else (play.reason or play.status or "unfinished")
        return PlayOutcome(ok, play.status or "", error, list(play.sent_ms),
                           play.anchor_wall, play.anchor_mono)  # fmt: skip

    def note_person_stop(self) -> None:
        """A person pressed e, n or q. STATUS carries the count, so a server's call over several consoles can end all its lists."""
        with self._lock:
            self.root.person_stops += 1

    def abort(self, reason: str = "abort", console_id: str | None = None) -> bool:
        """Abort script(s) and send neutral NOW (not on the next tick), then the tail.

        With no ``console_id``: every console's engine (the stop fan-out, the e and n keys, a stall: R2-N1). With one: that console's
        play only, never another's. False for an id this guard does not serve (nothing was aborted).
        """
        with self._lock:
            if console_id is None:
                targets = self.all_engines()
            else:
                found = self.member(console_id)
                if found is None:
                    return False
                targets = [found]
            for engine in targets:
                engine._abort_own(reason)
            return True

    def _abort_own(self, reason: str) -> None:
        with self._lock:
            play = self._play
            if play is not None:
                self._finish(play, "aborted", reason)
            self._send(neutral_packet())
            self._start_tail()
            self._note(f"neutral ({reason})")

    def abort_if_playing(self, reason: str) -> bool:
        """Abort and send neutral only when a script is playing; return whether one was.

        From the root, one console playing aborts EVERY console's engine and sends neutral to each: the stall watchdog and an unbind
        cannot trust any console's schedule (R2-N13).
        """
        with self._lock:
            if not any(engine._play is not None for engine in self.all_engines()):
                return False
            self.abort(reason)
            return True

    def abort_and_latch(self, reason: str) -> list[str]:
        """In one locked section: abort every script that is playing, send neutral, and latch those of which a packet was
        sent or tried; return the latched ids. A console with no script is left alone."""
        with self._lock:
            playing = [engine for engine in self.all_engines() if engine._play is not None]
            return [engine.console_id for engine in playing if engine._abort_latch_own(reason)]

    def _abort_latch_own(self, reason: str) -> bool:
        """Abort this console's play and latch it (class ``input``); no latch for a play of which no packet was tried."""
        with self._lock:
            play = self._play
            self._abort_own(reason)
            if play is None or play.next_tick == 0:
                return False
            self.set_latch(reason, cls="input")
            return True

    def close_if_idle(self) -> bool:
        """In one locked section: mark every console's engine closing and return True when none plays; else return False
        and change nothing. No script can start between the look and the mark."""
        with self._lock:
            engines = self.all_engines()
            if any(engine._play is not None for engine in engines):
                return False
            for engine in engines:
                engine._closed = True
            return True

    def abort_play(self, play: _Play, reason: str) -> None:
        """Abort ``play`` only if it is still the one playing on its console (a disconnected client); no other console is touched."""
        with self._lock:
            for engine in self.all_engines():
                if engine._play is play:
                    engine._abort_own(reason)

    def _finish(self, play: _Play, status: str, reason: str = "") -> None:
        if play.status is not None:  # a terminal status is never overwritten
            return
        play.status = status
        play.reason = reason
        self._play = None
        play.finished.set()

    def close(self) -> None:
        """Mark the guard closing WITHOUT taking the lock (safe in a signal handler).

        From here on ``tick`` sends no play packet; the next tick sends the shutdown
        neutrals itself if nobody else has. Every console's engine closes.
        """
        for engine in list(self.members.values()) if self._shared is None else [self]:
            engine._closed = True

    def neutral_burst(self) -> None:
        """Abort any script and send neutral three times back to back to every console; stay open."""
        with self._lock:
            for engine in self.all_engines():
                engine._burst_own()

    def _burst_own(self) -> None:
        with self._lock:
            play = self._play
            if play is not None:
                self._finish(play, "aborted", "neutral burst")
            self._tail_left = 0
            for _ in range(SHUTDOWN_NEUTRALS):
                self._send(neutral_packet())
            self._note("neutral (burst)")

    def shutdown_neutral(self) -> None:
        """Close the guard, abort and send neutral three times to every console (exit, q, signals).

        After this ``tick`` is silent and no script can start. Safe to call repeatedly.
        """
        self.close()
        try:
            self.neutral_burst()
        finally:
            self.root.answer_all_confirms("guard shutting down")
            for engine in self.all_engines():
                engine._closed_neutral_sent = True
        self.neutral_step()

    def neutral_step(self) -> None:
        """The neutral step of PLAN 4.3 before an input stop the Mac causes: three neutral packets 20 ms apart, then a wait
        of 50 ms so the console's input thread has taken the last one. The guard's exits run it after the burst of
        ``shutdown_neutral``; it holds the lock, so no play packet can slip in between. Every console gets it."""
        with self._lock:
            for engine in self.all_engines():
                engine._note("neutral (step before input stops)")
                send_neutral_sequence(engine._send, sleep=self._sleep)

    def try_shutdown_neutral(self) -> bool:
        """Signal-handler form: close, and send the neutrals only if the lock is free.

        Returns True when the neutrals were sent here. When another thread holds the lock
        (it is mid-tick), the flag alone is set and that thread's next tick sends them.
        """
        self.close()
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self.shutdown_neutral()
        finally:
            self._lock.release()
        return True

    # -- the tick ----------------------------------------------------------------
    def tick(self) -> None:
        """Advance one 60 Hz tick for every console (one loop serves all engines): one packet each while playing, else the tail,
        else silence."""
        with self._lock:
            for engine in self.all_engines():
                engine._tick_own()

    def _tick_own(self) -> None:
        with self._lock:
            if self._closed:
                if not self._closed_neutral_sent:
                    self.shutdown_neutral()
                return
            now = self._clock()
            play = self._play
            if play is not None:
                if play.next_tick == 0:
                    play.anchor_wall = self._wall()
                    play.anchor_mono = now
                if play.next_tick in play.step_starts:
                    play.sent_ms.append(now * 1000.0)
                if self._closed or self._play is not play:  # a handler ran in the meantime
                    return
                sent = self._send(play.packets[play.next_tick])
                play.next_tick += 1
                if self._play is play and self._not_sent(play, sent, now):
                    self._end_unsent()
                    return
                if play.next_tick >= len(play.packets):
                    self._finish(play, "done")
                    self._start_tail()  # neutral on the next tick, then every 250 ms
                return
            if self._tail_left > 0 and now + _EPS >= self._tail_next_at:
                first = self._tail_left == TAIL_PACKETS
                self._send(neutral_packet())
                self._tail_left -= 1
                if first:
                    self._tail_next_at = now + TAIL_INTERVAL_S
                else:  # keep the cadence, but never burst to catch up after a stall
                    self._tail_next_at = max(self._tail_next_at + TAIL_INTERVAL_S, now)

    @staticmethod
    def _not_sent(play: _Play, sent: bool, now: float) -> bool:
        """Whether the console may not have seen the script, after the send of packet ``next_tick - 1``: a step got no packet
        out, the sends have failed for ``STALL_S``, or the script's last packet failed. One lost packet inside a step is not
        that: the same state goes out again."""
        if sent:
            play.step_left, play.failing_since = True, None
        elif play.failing_since is None:
            play.failing_since = now
        last = play.next_tick >= len(play.packets)
        step_over = last or play.next_tick in play.step_starts
        lost = step_over and not play.step_left
        if step_over:
            play.step_left = False
        return not sent and (lost or last or now - play.failing_since >= STALL_S - _EPS)

    def _end_unsent(self) -> None:
        """Abort this console's play; with no person at the keeper it is latched too, as after a sleep in a play."""
        if self.root.rules is None:
            self._abort_own(NOT_SENT_REASON)
        else:
            self._abort_latch_own(NOT_SENT_REASON)

    # -- status ------------------------------------------------------------------
    def status(self, peer: int | None = None) -> dict[str, Any]:
        """Return the guard state as a JSON-ready dict; ``bound`` is true only for the bound pid.

        Protocol 3 (R2-N4): no host anywhere. ``ids`` holds each console's host digest (for the server's check, B1), latch, play and
        send errors; the top-level latch fields read latched when ANY console is, so an older reader fails closed.

        In keeper mode it adds ``mode``, ``policy`` and, per console, ``refused`` and ``park``; ``bound`` is then true for a pid with
        an open, admitted hello. The rules are asked before the lock is taken: they read files.
        """
        rules = self.root.rules
        if rules is not None:
            judged = {engine.console_id: rules.console_status(engine.console_id, engine.host) for engine in self.all_engines()}
            policy = rules.policy_status()
        with self._lock:
            engines = self.all_engines()
            ids: dict[str, dict[str, Any]] = {}
            for engine in engines:
                engine.load_latch()
                ids[engine.console_id] = {
                    "digest": engine.digest_of(),
                    "latched": engine._latched,
                    "latch_reason": engine._latch_reason,
                    "playing": engine._play is not None,
                    "tail": engine._tail_left > 0,
                    "send_errors": engine.send_errors,
                }
            lease = self.lease_remaining()
            latched = [engine for engine in engines if engine._latched]
            reply = {
                "ok": True,
                "protocol": PROTOCOL,
                "features": list(FEATURES),
                "bound": self.is_bound_pid(peer),
                "latched": bool(latched),
                "latch_reason": latched[0]._latch_reason if latched else "",
                "latches": {engine.console_id: engine._latch_reason for engine in latched},
                "ids": ids,
                "lease_s": lease,
                "person_stops": self.root.person_stops,
                "playing": any(entry["playing"] for entry in ids.values()),
                "tail": any(entry["tail"] for entry in ids.values()),
                "send_errors": sum(entry["send_errors"] for entry in ids.values()),
                "last_actions": [f"{engine.console_id}: {a}" if len(engines) > 1 else a
                                 for engine in engines for a in engine.actions][-10:],
            }
            if self.root.front == words.APP:
                reply["front"] = words.APP
            if rules is not None:
                hello = self.root._hello.values()
                reply["mode"], reply["policy"] = "unattended", policy
                reply["bound"] = any(client.pid == peer for client in hello) and self._pid_alive(peer)
                for console_id, entry in ids.items():
                    entry.update(judged.get(console_id, {}))
            return reply


ANSWER_KEYS = ("y", "Y", "\r", "\n")
MAX_CHOICES = 9  # one digit picks a client: the nine newest are numbered


@dataclass
class KeyAsk:
    """A bind or clear-latch question: like a confirm, its y counts only after it was on screen."""

    drawn_at: float | None = None


class KeyHandler:
    """Maps keys to engine calls: g/b/c prompts, y/n on a confirm, and e/n/q, abort first.

    One prompt at a time: the grant (``g``), bind (``b``) and clear-latch (``c``) prompts are
    "key prompts" (``mode``); a confirm from the bound client is asked only while none is open.
    """

    def __init__(self, engine: GuardEngine, clock: Callable[[], float] | None = None) -> None:
        self.engine = engine
        self._clock = clock or engine.now
        self.quit = False
        self.prompting = False  # a key prompt (grant, bind or clear) is open
        self.mode = ""  # "" | "choose" | "grant" | "bind" | "clear" | "clear_id"
        self.prompt_text = ""
        self.message = ""
        self.notice = ""  # a "wait" text shown after an open key prompt's question; it never replaces the question
        self.discarded = 0  # keys dropped because a confirm had not been on screen for 300 ms
        self._bell_at: float | None = None  # handler clock when the window last rang (the reflex guard)
        self._key_ask: KeyAsk | None = None  # the open key prompt's drawn mark (a grant's is renewed by every digit)
        self._target: Client | None = None  # the client a grant or bind prompt names
        self._candidates: list[Client] = []  # the clients a chooser numbered (newest first)
        self._after_choice = ""  # the prompt a chosen client goes to: "grant" | "bind"
        self._choices: list[GuardEngine] = []  # the latched consoles a clear-id prompt numbered
        self._clear_target: GuardEngine | None = None  # the console a clear prompt names (``c``)
        self._shown: tuple[str | None, list[Entry]] = (None, [])  # the reasons that console's clear prompt showed: only these are cleared
        self.fit_check: Callable[[], bool] | None = None  # set by the window painter: does the prompt fit now

    # -- what the window shows -----------------------------------------------------
    def active_confirm(self) -> ConfirmRequest | None:
        """Return the confirm being asked now (None while a key prompt is open)."""
        return None if self.prompting else self.engine.active_confirm()

    def asked(self) -> ConfirmRequest | KeyAsk | None:
        """Return what the window asks a y of now: the asked confirm, or the open key prompt."""
        return self._key_ask if self.prompting else self.engine.active_confirm()

    def mark_drawn(self, request: ConfirmRequest | KeyAsk | None = None) -> None:
        """Called when the window was drawn: the asked question is now wholly on screen.

        ``request`` is what was asked when the frame was composed (see ``asked``); it is marked only
        if it is still the asked one (None: whichever is asked now; the window painter never passes None).
        """
        current = self.asked()
        if request is None:
            request = current
        if request is not None and request is current and request.drawn_at is None:
            request.drawn_at = self._clock()

    def note_bell(self) -> None:
        """The window just rang: y and Enter in a key prompt are discarded for ``BELL_REFLEX_S``."""
        self._bell_at = self._clock()

    def confirm_arrived(self) -> None:
        """A confirm was queued: an open key prompt is renewed, so it is drawn again and waits 300 ms again (M3)."""
        if self.prompting:
            self._key_ask = KeyAsk()

    def _may_answer(self, ask: ConfirmRequest | KeyAsk | None, key: str = "") -> bool:
        """The one check every y passes (grant confirm, bind, clear): on screen, for 300 ms, whole."""
        if ask is not None and self.fit_check is not None and not self.fit_check():
            ask.drawn_at = None  # the window shrank since the last draw: the question is not wholly on screen
        drawn = None if ask is None else ask.drawn_at
        hold = PROMPT_GRACE_S if not isinstance(ask, ConfirmRequest) else max(PROMPT_GRACE_S, ask.hold_s)
        if drawn is None or self._clock() < drawn + hold:
            self.discarded += 1  # typed before the question was on screen: never an answer
            if key in ANSWER_KEYS or (self.mode == "choose" and key.isascii() and key.isdigit()):
                self._say_wait("wait: the question is not on screen yet")
            return False
        return True

    def _prompt_may_answer(self, key: str) -> bool:
        """``_may_answer`` for a key prompt's y or Enter, plus the reflex guard: nothing counts just after a bell."""
        if self._bell_at is not None and self._clock() < self._bell_at + BELL_REFLEX_S:
            self.discarded += 1
            self._say_wait("wait: the window just rang, press again in a second")
            return False
        return self._may_answer(self._key_ask, key)

    def _say_wait(self, text: str) -> None:
        """Say why a key was dropped: in the notice while a key prompt is open (its question stays), else in the message."""
        if self.prompting:
            self.notice = text
        else:
            self.message = text

    def prompt_line(self, with_notice: bool = True) -> str:
        """Return the prompt text for the window (key prompt, else the asked confirm).

        A key prompt's line is its question, then the notice of a dropped key (left out with ``with_notice``
        False: the painter does that when question plus notice do not fit, so the notice gives way, never the question).
        """
        if self.prompting:
            waits = " [a CONFIRM waits: Esc]" if self.engine.pending_confirms() else ""
            notice = f" {self.notice}" if with_notice and self.notice else ""
            return self.message + (self.prompt_text if self.mode in ("grant", "clear_id") else "") + notice + waits
        request = self.active_confirm()
        if request is None:
            return self.message
        queued = self.engine.pending_confirms() - 1
        more = f" (+{queued} waiting)" if queued else ""
        return (f"CONFIRM from {request.client.label()}, tool {request.tool}: {request.question}"
                f"  [y yes / n no]{more}")  # fmt: skip

    # -- keys ------------------------------------------------------------------------
    def handle(self, key: str) -> None:
        """Handle one key press. e, n and q abort BEFORE anything else happens."""
        if key in ("e", "n", "q"):
            request = self.active_confirm()
            self._close_prompt()
            self.engine.note_person_stop()  # counted first: a play that ends by the abort already sees it
            self.engine.abort(f"key {key}")  # abort-first
            if request is not None:
                self.engine.answer_confirm(request, False, f"key {key}")
            if key == "e":
                self.engine.end_lease()
            elif key == "q":
                self.engine.answer_all_confirms("guard quit")
                self.quit = True
            return
        if self.prompting:
            self._prompt_key(key)
            return
        request = self.engine.active_confirm()
        if request is not None:
            self._confirm_key(request, key)
        elif key in ANSWER_KEYS:
            self.message = self._nothing_asked_text()
        elif key == "g":
            self._start_pick("grant", self.engine.hello_clients())
        elif key == "b":
            self._start_pick("bind", self.engine.hello_clients(unbound_only=True))
        elif key == "l":
            self.message = consoles_line(self.engine)
        elif key == "c":
            latched = [engine for engine in self.engine.all_engines() if engine.latch_state()[0]]  # re-reads both records
            if not latched:
                self.message = "no latch to clear"
            elif len(self.engine.all_engines()) == 1:
                self._ask_clear(latched[0])
            else:  # several consoles: ask for one id; there is no "clear all" (S3)
                self._open("clear_id")  # picked by number: e, n and q are abort keys at every moment, so an id like n2 cannot be typed
                self._choices = latched
                self.message = "latched: " + "; ".join(f"{i}) {e.console_id} ({reasons_text(e.latch_snapshot())})"
                                                       for i, e in enumerate(latched, 1)) + ". number to clear? "  # fmt: skip

    def _nothing_asked_text(self) -> str:
        """Say why a y with nothing asked did nothing (it never binds or grants by itself)."""
        text = "nothing is asked now: b binds a waiting client, g grants a lease"
        at = self.engine.last_refusal_at
        if at is not None:
            text += f" (pid {self.engine.last_refusal_pid} was refused {max(0, int(self.engine.now() - at))} s ago)"
        return text

    def _start_pick(self, action: str, candidates: list[Client]) -> None:
        """Open the prompt for ``action``: with 2+ candidates a numbered chooser first, never a guess (HF-G1)."""
        if len(candidates) >= 2:
            self._open("choose")
            self._candidates = candidates[:MAX_CHOICES]
            self._after_choice = action
            left_out = len(candidates) - len(self._candidates)
            older = f" (+{left_out} older not listed)" if left_out else ""  # J-5: never hide that clients were left out
            now = self.engine.now()
            rows = "; ".join(f"{i}) {c.label()}, hello {max(0, int(now - c.hello_at))}s ago"
                             for i, c in enumerate(self._candidates, 1))  # fmt: skip
            self.message = f"{action} which client? {rows} [{self.engine.hello_count()} hello'd clients connected]{older}. number picks, Esc cancels "
            return
        self._enter_prompt(action, candidates[0] if candidates else None)

    def _enter_prompt(self, action: str, target: Client | None) -> None:
        """Open the grant-minutes or bind prompt for ``target`` (the usual prompts, which name the client)."""
        if action == "grant":
            self._open("grant")
            self._target = target
            who = f" to {target.label()}" if target else ", binds no client"
            count = self.engine.hello_count()
            seen = f" [{count} hello'd client{'s' if count != 1 else ''} connected]"
            self.message = f"lease minutes ({LEASE_MIN_MINUTES}-{LEASE_MAX_MINUTES}){who}{seen}: "
        elif target is None:
            self.message = "nothing to bind: no client said hello"
        else:
            self._open("bind")
            self._target = target
            self.message = f"bind {target.label()}? (y/Esc) "

    def _choose_key(self, key: str) -> None:
        if key == "\x1b":
            self.message = "cancelled"
            self._close_prompt()
        elif key.isascii() and key.isdigit() and 0 < int(key) <= len(self._candidates):
            if not self._may_answer(self._key_ask, key):  # a digit counts only once the chooser was on screen for 300 ms (J-4)
                return
            target, action = self._candidates[int(key) - 1], self._after_choice
            self._close_prompt()
            self._enter_prompt(action, target)  # a client gone since the list was drawn is caught by the bind/grant itself

    def _ask_clear(self, target: GuardEngine) -> None:
        """Show ``target``'s full list of reasons and ask for a y; the list shown is the only thing a y will clear."""
        self._open("clear")
        self._clear_target = target
        self._shown = target.latch_snapshot()
        which = f"{target.console_id}: " if len(self.engine.all_engines()) > 1 else ""
        self.message = f"clear the latch ({which}{reasons_text(self._shown)})? (y/Esc) "

    def _clear_id_key(self, key: str) -> None:
        if key.isdigit() and key.isascii() and len(self.prompt_text) < 2:
            self.prompt_text += key
            self._key_ask = KeyAsk()
        elif key in ("\x7f", "\b"):
            self.prompt_text = self.prompt_text[:-1]
            self._key_ask = KeyAsk()
        elif key == "\x1b":
            self.message = "cancelled"
            self._close_prompt()
        elif key in ("\r", "\n"):
            if not self._prompt_may_answer(key):
                return
            choices, number = self._choices, self.prompt_text
            self._close_prompt()
            target = choices[int(number) - 1] if number.isdigit() and 0 < int(number) <= len(choices) else None
            if target is None or not target.latch_state()[0]:
                self.message = "no such latched console"
            else:
                self._ask_clear(target)

    def _open(self, mode: str) -> None:
        self.notice = ""
        self.prompting = True
        self.mode = mode
        self.prompt_text = ""
        self._key_ask = KeyAsk()

    def _close_prompt(self) -> None:
        self.notice = ""
        self.prompting = False
        self.mode = ""
        self._target = None
        self._candidates = []
        self._after_choice = ""
        self._clear_target = None
        self._key_ask = None

    def _confirm_key(self, request: ConfirmRequest, key: str) -> None:
        if not self._may_answer(request, key):
            return
        if key in ("y", "Y"):
            self.engine.answer_confirm(request, True, "key y")
            if request.answer:
                self.message = f"confirmed: {request.question}"
            else:  # R-6: it ended (timeout, client gone) inside the fit check, so the y answered nothing
                self.message = f"{'timed out' if request.reason == 'timeout' else request.reason or 'not answered'}: {request.question}"

    def _prompt_key(self, key: str) -> None:
        self.notice = ""  # a new key: the old "wait" text is stale (a dropped key sets it again)
        if self.mode == "choose":
            self._choose_key(key)
        elif self.mode == "grant":
            self._grant_key(key)
        elif self.mode == "clear_id":
            self._clear_id_key(key)
        elif key == "\x1b":
            self.message = "cancelled"
            self._close_prompt()
        elif key in ("y", "Y"):
            if not self._prompt_may_answer(key):
                return
            if self.mode == "bind":
                target = self._target
                bound = target is not None and self.engine.is_connected(target) and self.engine.bind(target)
                self.message = f"bound {target.label()}" if bound and target else "client is gone: nothing bound"
            else:
                target = self._clear_target
                if target is None:
                    self._close_prompt()
                    return
                cleared, fresh = target.clear_if_unchanged(self._shown)  # re-read, compare and clear under latch.lock (m2-3)
                if fresh is not None:  # a reason arrived since the list was drawn: nothing was cleared
                    self._shown = fresh
                    self._key_ask = KeyAsk()  # the new list must be on screen before a y counts
                    self.message = f"MORE reasons arrived ({target.console_id}): {reasons_text(fresh)}. y clears these, Esc keeps them "
                    return
                self.message = "latch cleared" if cleared else "latch NOT cleared"
            self._close_prompt()

    def _grant_key(self, key: str) -> None:
        if key.isdigit() and len(self.prompt_text) < 3:
            self.prompt_text += key
            self._key_ask = KeyAsk()  # a number not yet drawn cannot be granted
        elif key in ("\x7f", "\b"):
            self.prompt_text = self.prompt_text[:-1]
            self._key_ask = KeyAsk()
        elif key == "\x1b":
            self.message = "grant cancelled"
            self._close_prompt()
        elif key in ("\r", "\n"):
            if not self._prompt_may_answer(key):
                return
            target, text = self._target, self.prompt_text
            self._close_prompt()
            try:
                granted = self.engine.grant_and_bind(int(text), target)
            except ValueError as exc:
                self.message = f"not granted: {exc}"
                return
            if not granted and target is not None:
                self.message = f"NOT granted: {target.label()} is gone (it closed while you typed)"
                return
            self.message = f"lease granted: {text} min"
            if target is not None:
                self.message += f", bound to {target.label()}"


class KeySource(Protocol):
    """Anything that can wait for a key press."""

    def poll(self, timeout: float) -> str | None:
        """Return one key, or None after ``timeout`` seconds."""


class TtyKeys:
    """Single keypresses from a terminal (cbreak, no XON/XOFF); restores it on exit."""

    def __init__(self, stream: Any = None) -> None:
        self._stream = stream or sys.stdin
        self._saved: Any = None

    def _apply(self) -> None:
        import termios
        import tty

        fd = self._stream.fileno()
        tty.setcbreak(fd)
        attrs = termios.tcgetattr(fd)
        attrs[0] &= ~termios.IXON  # Ctrl-S must never pause our output (or anything else)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)

    def __enter__(self) -> TtyKeys:
        import termios

        self._saved = termios.tcgetattr(self._stream.fileno())
        self._apply()
        return self

    def reapply(self) -> None:
        """Set cbreak again (after the shell had the terminal during a suspension)."""
        self._apply()

    def __exit__(self, *exc: object) -> None:
        import termios

        if self._saved is not None:
            # TCSANOW: TCSADRAIN would wait for undrained output and could hang the exit.
            termios.tcsetattr(self._stream.fileno(), termios.TCSANOW, self._saved)

    def poll(self, timeout: float) -> str | None:
        fd = self._stream.fileno()
        poller = select.poll()  # not select.select: it raises for a descriptor past 1023
        poller.register(fd, select.POLLIN)
        if not poller.poll(max(0.0, timeout) * 1000):  # milliseconds
            return None
        try:
            data = os.read(fd, 1)
        except BlockingIOError:
            return None
        return data.decode("latin-1") if data else None


class NonBlockingOut:
    """Terminal output that can never block; the tail the terminal could not take waits for the next pass."""

    _pending = b""

    def __init__(self, fd: int) -> None:
        import fcntl

        self._fd = fd
        self._fcntl = fcntl
        self._flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, self._flags | os.O_NONBLOCK)
        self.dropped = 0
        self._pending = b""

    @property
    def fd(self) -> int:
        """The terminal descriptor."""
        return self._fd

    @property
    def pending(self) -> bool:
        """Whether part of an earlier frame is still waiting to go out."""
        return bool(self._pending)

    def flush(self) -> bool:
        """Push the waiting tail; return True when nothing is left. Never blocks."""
        while self._pending:
            try:
                sent = os.write(self._fd, self._pending)
            except (BlockingIOError, InterruptedError):
                return False
            except OSError:
                self._pending = b""  # the terminal went away; the signals will end us
                self.dropped += 1
                return False
            self._pending = self._pending[sent:]
        return True

    def write(self, text: str) -> bool:
        """Write ``text``; return True only when the whole frame is out.

        A tail still waiting from an earlier frame goes first. A frame the terminal takes only in part
        keeps its tail for the next call (False now), so a frame is never cut short for good.
        """
        if not self.flush():
            self.dropped += 1
            return False
        self._pending = text.encode("utf-8", "replace")
        if self.flush():
            return True
        self.dropped += 1
        return False

    def restore(self) -> None:
        """Put the descriptor's blocking mode back."""
        self._fcntl.fcntl(self._fd, self._fcntl.F_SETFL, self._flags)


class Ticker:
    """The 60 Hz tick source with a stall watchdog; runs on its own thread.

    A tick more than ``STALL_S`` late while a script is playing means the schedule
    (and so the held-button duration) can no longer be trusted: the script is aborted
    and neutral is sent, then ticking resumes without a catch-up burst.
    """

    def __init__(self, engine: GuardEngine, clock: Callable[[], float] = time.monotonic) -> None:
        self.engine = engine
        self._clock = clock
        self.next_tick = clock()
        self.error: BaseException | None = None

    def step(self, now: float) -> bool:
        """Run one tick if it is due at ``now``; return whether it ran."""
        if now < self.next_tick:
            return False
        if now - self.next_tick > STALL_S:
            self.engine.abort_if_playing(f"stall: tick {now - self.next_tick:.3f} s late")
            self.next_tick = now  # resync, never burst
        self.engine.tick()
        self.next_tick += TICK_S
        return True

    def run(self, stop: threading.Event) -> None:
        """Tick until ``stop``; any exception ends the guard safely (neutral, then stop)."""
        try:
            while not stop.is_set():
                self.step(self._clock())
                stop.wait(max(0.0, self.next_tick - self._clock()))
        except BaseException as exc:  # noqa: BLE001 - the thread boundary: fail safe, report
            self.error = exc
            self.engine.shutdown_neutral()
            stop.set()


def run_loop(
    engine: GuardEngine,
    handler: KeyHandler,
    keys: KeySource,
    stop: threading.Event,
    clock: Callable[[], float] = time.monotonic,
    draw: Callable[[], None] | None = None,
    max_polls: int | None = None,
) -> None:
    """Run the key handler and the screen until quit/stop (ticks run elsewhere).

    ``keys.poll`` doubles as the sleep. ``max_polls`` bounds the loop in tests.
    """
    next_draw = clock()
    polls = 0
    while not stop.is_set() and not handler.quit:
        now = clock()
        if draw is not None and now >= next_draw:
            draw()
            next_draw = now + 0.25
        key = keys.poll(0.02)
        if key is not None:
            handler.handle(key)
        polls += 1
        if max_polls is not None and polls >= max_polls:
            return


# --- the socket front ------------------------------------------------------------


class GuardServer:
    """Unix-socket front for the engine: JSON lines; ops status, play, abort, hello, confirm, latch."""

    def __init__(self, engine: GuardEngine, path: Path,
                 peer_pid_of: Callable[[socket.socket], int | None] = peer_pid,
                 peer_of: Callable[[socket.socket], Peer | None] | None = None,
                 question_s: float = CONFIRM_DEFAULT_S) -> None:  # fmt: skip
        """``peer_of`` is asked in keeper mode only; without it a keeper admits nobody. ``question_s`` is how long a question
        that names no time of its own waits for an answer (never more than ``CONFIRM_MAX_S``)."""
        self.engine = engine
        self._question_s = question_s
        self._peer_pid_of = peer_pid_of
        self._peer_of = peer_of
        self._clients: dict[socket.socket, Client] = {}
        self._conns: set[socket.socket] = set()  # every open connection, hello'd or not (closed by ``close``)
        self._conns_lock = threading.Lock()
        self.path = Path(path)
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._closing = threading.Event()

    def start(self) -> None:
        """Bind the socket (mode 0600) and serve in a background thread."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.exists():
            if stat.S_ISSOCK(self.path.stat().st_mode):
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.connect(str(self.path))
                except OSError:
                    self.path.unlink()  # stale socket of a dead guard
                else:
                    raise RuntimeError(f"another guard is already listening on {self.path}")
                finally:
                    probe.close()
            else:
                raise RuntimeError(f"{self.path} exists and is not a socket")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(self.path))
        finally:
            os.umask(old_umask)
        os.chmod(self.path, 0o600)
        sock.listen(8)
        sock.settimeout(0.2)
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, name="guard-socket", daemon=True)
        self._thread.start()

    def listening(self) -> bool:
        """True while the socket thread lives."""
        return self._thread is not None and self._thread.is_alive()

    def close(self) -> None:
        """Stop serving, close every open client connection (a client must not think it is still bound), and
        remove the socket file."""
        self._closing.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._sock is not None:
            self._sock.close()
        with self._conns_lock:
            conns = list(self._conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)  # wakes the handler thread, which closes the socket and unbinds
            except OSError:
                pass
        for conn in conns:
            client = self._clients.pop(conn, None)
            if client is not None:
                self.engine.drop_client(client)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._closing.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:  # out of descriptors, or the like: go on, or nobody could reach the guard again
                self._closing.wait(ACCEPT_RETRY_S)
                continue
            with self._conns_lock:
                self._conns.add(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            with conn:
                self._serve_connection(conn)
        finally:
            with self._conns_lock:
                self._conns.discard(conn)
            client = self._clients.pop(conn, None)
            if client is not None:
                self.engine.drop_client(client)  # the hello connection closed: unbind at once

    def _serve_connection(self, conn: socket.socket) -> None:
        buffer = b""
        while not self._closing.is_set():
            while b"\n" not in buffer:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                if len(buffer) > MAX_REQUEST_BYTES:
                    self._reply(conn, {"ok": False, "error": "request too large"})
                    return
            line, buffer = buffer.split(b"\n", 1)
            if not self._dispatch(conn, line):
                return

    @staticmethod
    def _reply(conn: socket.socket, payload: dict[str, Any]) -> bool:
        try:
            conn.sendall(json.dumps(payload).encode("utf-8") + b"\n")
            return True
        except OSError:
            return False

    @staticmethod
    def _too_deep(line: bytes) -> bool:
        """True when the brackets nest deeper than any legal request (cheap, conservative)."""
        depth = deepest = 0
        for byte in line:
            if byte in b"[{":
                depth += 1
                deepest = max(deepest, depth)
            elif byte in b"]}":
                depth -= 1
        return deepest > MAX_JSON_DEPTH

    def _dispatch(self, conn: socket.socket, line: bytes) -> bool:
        """Answer one request line. The boundary of untrusted input: nothing escapes it."""
        if self._too_deep(line):
            return self._reply(conn, {"ok": False, "error": "request nested too deeply"})
        try:
            return self._dispatch_checked(conn, line)
        except Exception as exc:  # noqa: BLE001 - untrusted-request boundary: reply, log, go on
            self.engine.actions.append(f"internal error in a request: {type(exc).__name__}")
            return self._reply(conn, {"ok": False, "error": f"internal error: {type(exc).__name__}"})

    def _dispatch_checked(self, conn: socket.socket, line: bytes) -> bool:
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            return self._reply(conn, {"ok": False, "error": "bad json"})
        op = request.get("op") if isinstance(request, dict) else None
        if op == "status":
            return self._reply(conn, self.engine.status(self._peer_pid_of(conn)))
        if op == "abort":  # no id: every console (only the stop fan-out sends that); an id: that console alone (R2-N1)
            ident = request.get("id")
            if ident is not None and not isinstance(ident, str):
                return self._reply(conn, {"ok": False, "error": "abort: id must be a string"})
            if not self.engine.abort("socket abort", ident):
                return self._reply(conn, {"ok": False, "error": "this guard does not serve that console"})
            return self._reply(conn, {"ok": True})
        if op == "play":
            return self._play(conn, request.get("script"), request.get("token"), request.get("id"), request.get("digest"))
        if op == "hello":
            return self._hello(conn, request)
        if op == "confirm":
            return self._confirm(conn, request)
        if op == "latch":  # a latch always names its console (R2-S1): none, or one this guard does not serve, is a malformed request
            ident = request.get("id")
            engine = self.engine.member(ident) if isinstance(ident, str) else None
            if engine is None:
                return self._reply(conn, {"ok": False, "error": "latch needs the id of a console this guard serves"})
            reason = request.get("reason")
            persisted = engine.set_latch(reason if isinstance(reason, str) else "", class_of(request.get("class")))
            return self._reply(conn, {"ok": True, "persisted": persisted})
        return self._reply(conn, {"ok": False, "error": f"unknown op {op!r}"})

    def _hello(self, conn: socket.socket, request: dict[str, Any]) -> bool:
        """Register this connection's client; the claimed pid must equal the peer pid."""
        pid, name, code = request.get("pid"), request.get("name"), request.get("code")
        peer = self._peer_pid_of(conn)
        problem = ""
        if conn in self._clients:
            problem = "already said hello on this connection"
        elif peer is None:
            problem = "peer pid unavailable"
        elif isinstance(pid, bool) or pid != peer:
            problem = "claimed pid is not the peer pid"
        elif not (isinstance(name, str) and 0 < len(name) <= MAX_NAME):
            problem = "bad name"
        elif not (isinstance(code, str) and 0 < len(code) <= MAX_CODE):
            problem = "bad code"
        if problem:
            self.engine.actions.append(f"REFUSED hello: {problem}")
            return self._reply(conn, {"ok": False, "error": problem})
        assert peer is not None and isinstance(name, str) and isinstance(code, str)
        rules, admitted = self.engine.root.rules, None
        if rules is not None:
            if self._peer_of is None:
                refusal = "wrong_user: the program cannot be identified"
            else:
                admitted = self._peer_of(conn)
                refusal = rules.admit(admitted, name)
            if refusal:
                self.engine.actions.append(f"REFUSED hello: {refusal}")
                return self._reply(conn, {"ok": False, "error": refusal})
        client = self.engine.register_hello(peer, name, code, admitted)
        self._clients[conn] = client
        mismatched = self._digest_mismatches(request.get("digests"))
        for ident in mismatched:  # the window says which id disagrees; the digest itself never leaves the socket
            self.engine.actions.append(f"hello: host digest of {ident} differs from the server's (plays on it are refused)")
        return self._reply(conn, {"ok": True, "protocol": PROTOCOL, "token": client.secret, "mismatch": mismatched})

    def _digest_mismatches(self, claimed: object) -> list[str]:
        """The ids whose digest the hello carried and differs from this guard's own (an id the hello left out is not named here:
        its plays are refused by their own digest)."""
        if not isinstance(claimed, dict):
            return []
        return [ident for ident, engine in self.engine.members.items()
                if ident in claimed and not digests_equal(claimed[ident], engine.digest_of())]  # fmt: skip

    def _confirm(self, conn: socket.socket, request: dict[str, Any]) -> bool:
        """Ask the user a yes/no question for the bound client; no answer is no."""
        question, tool, timeout = request.get("question"), request.get("tool"), request.get("timeout_s")
        if not (isinstance(question, str) and isinstance(tool, str)):
            return self._reply(conn, {"ok": False, "error": "question and tool must be strings"})
        wait_s = min(self._question_s, CONFIRM_MAX_S)
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout >= 0:
            wait_s = min(float(timeout), CONFIRM_MAX_S)
        peer = self._peer_pid_of(conn)
        token = request.get("token")
        error = self.engine.check_confirm_caller(peer, token)
        pending = None
        if not error and isinstance(token, str):
            pending = self.engine.request_confirm(peer or -1, question, tool, wait_s, token)
        if pending is None:
            return self._reply(conn, {"ok": False, "error": error or "not the bound client"})
        end = time.monotonic() + wait_s
        while not pending.event.wait(0.05):
            if time.monotonic() >= end:
                self.engine.answer_confirm(pending, False, "timeout")
            elif self._client_gone(conn):
                self.engine.answer_confirm(pending, False, "client gone")
                return False
        return self._reply(conn, {"ok": True, "answer": pending.answer, "error": pending.reason if not pending.answer else ""})

    @staticmethod
    def _waiting_now(conn: socket.socket) -> bool:
        """True when ``conn`` has data, EOF or an error waiting now (it never blocks).

        poll(), not select(): select() raises ValueError for a descriptor at or above FD_SETSIZE (1024), which a
        long-lived guard can reach (tests/test_guard_high_fd.py).
        """
        poller = select.poll()
        poller.register(conn, select.POLLIN)
        return bool(poller.poll(0))

    @staticmethod
    def _client_gone(conn: socket.socket) -> bool:
        """True when the peer has closed (EOF is already waiting on the socket)."""
        if not GuardServer._waiting_now(conn):
            return False
        try:
            return not conn.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _play(self, conn: socket.socket, raw_script: object, token: object = None, ident: object = None,
              digest: object = None) -> bool:  # fmt: skip
        try:
            script = script_from_json(raw_script)
        except ScriptError as exc:
            return self._reply(conn, {"ok": False, "error": f"invalid script: {exc}", "started": False})
        if self._client_gone(conn):  # e.g. it timed out while we were stopped (Ctrl-Z)
            if self.engine.root.rules is None:  # a keeper's other clients go on; drop_client stops this one's own plays
                self.engine.abort("client gone before play", ident if isinstance(ident, str) else None)  # neutral, no input
            return False
        if ident is not None and not isinstance(ident, str):
            return self._reply(conn, {"ok": False, "error": "play: id must be a string", "started": False})
        # the caller check and the start are one critical section: no unbind can land between them
        play, error = self.engine.play_for(self._peer_pid_of(conn), token, script, ident, digest)
        if play is None:
            return self._reply(conn, {"ok": False, "error": error, "started": False})
        while not play.finished.wait(0.005):
            if self._waiting_now(conn):
                try:
                    data = conn.recv(4096, socket.MSG_PEEK)
                except OSError:
                    data = b""
                if not data:  # the client went away mid-script: abort (R2-N6)
                    self.engine.abort_play(play, "client disconnected")
                    return False
                conn.recv(len(data))  # discard anything extra sent mid-script
        outcome = self.engine.play_outcome(play)
        return self._reply(conn, {
            "ok": outcome.ok,
            "status": outcome.status,
            "error": outcome.error,
            "sent_ms": outcome.sent_ms,
            "anchor_wall": outcome.anchor_wall,
            "anchor_mono": outcome.anchor_mono,
        })  # fmt: skip


# --- wiring ----------------------------------------------------------------------


def is_neutral(packet: bytes) -> bool:
    """Whether ``packet`` holds no input. For a caller that only compares: it may not import the packet builder."""
    return packet == neutral_packet()


def make_udp_sender(host: str, port: int) -> tuple[Callable[[bytes], None], socket.socket]:
    """Return ``(send, socket)`` for datagrams to ``host:port``."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(packet: bytes) -> None:
        sock.sendto(packet, (host, port))

    return send, sock


def install_signal_handlers(
    engine: GuardEngine,
    stop: threading.Event,
    suspend: Callable[[], None] | None = None,
    on_resume: Callable[[], None] | None = None,
) -> Callable[[], None]:
    """Install the guard's signal handlers; return an uninstaller.

    SIGINT/SIGTERM/SIGHUP: close the engine (no play packet can follow), send neutral if
    the lock is free (else the tick thread does, within a tick), and stop. SIGTSTP
    (Ctrl-Z): neutral BEFORE the process stops, then really stop (``suspend``). SIGCONT:
    abort whatever was playing (a script never resumes after a suspension) and redraw.
    """
    previous: dict[int, Any] = {}
    suspend_now = suspend or (lambda: os.kill(os.getpid(), signal.SIGTSTP))

    def terminate(signum: int, _frame: object) -> None:
        engine.try_shutdown_neutral()
        stop.set()

    def tstp(signum: int, _frame: object) -> None:
        engine.abort("suspend (Ctrl-Z)")
        engine.end_lease()  # resuming needs a fresh grant keypress
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        try:
            suspend_now()
        finally:
            signal.signal(signal.SIGTSTP, tstp)
        resumed(signal.SIGCONT, None)

    def resumed(signum: int, _frame: object) -> None:
        engine.abort("resumed after a suspension")
        engine.end_lease()
        if on_resume is not None:
            on_resume()

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        previous[signum] = signal.signal(signum, terminate)
    previous[signal.SIGTSTP] = signal.signal(signal.SIGTSTP, tstp)
    previous[signal.SIGCONT] = signal.signal(signal.SIGCONT, resumed)

    def uninstall() -> None:
        for signum, old in previous.items():
            signal.signal(signum, old)

    return uninstall


def source_line() -> str:
    """Return this guard's version and the folder it runs from (two trees may share the socket)."""
    return f"v{__version__} from {Path(__file__).resolve().parent.parent}"


def _client_text(engine: GuardEngine) -> str:
    bound, loose = engine.bound_client(), engine.hello_clients(unbound_only=True)
    parts = [f"BOUND {bound.label()}" if bound else "bound: none"]
    if len(loose) == 1:
        parts.append(f"hello, not bound: {loose[0].label()} (b binds)")
    elif loose:
        parts.append("hello, not bound: " + ", ".join(c.label() for c in loose) + " (b chooses)")  # no numbers: the chooser numbers its own list (J-3)
    if engine.last_refusal:
        parts.append(f"last refusal: {engine.last_refusal} (x{engine.refusals})")
    return "; ".join(parts)


def reasons_text(snapshot: tuple[str | None, list[Entry]]) -> str:
    """Every reason of one console on one line (the guard's record, then each pending entry)."""
    parts = ([snapshot[0]] if snapshot[0] else []) + [entry.text for entry in snapshot[1]]
    return "; ".join(clean_text(part) for part in parts) or "latched"


def _latch_text(engine: GuardEngine) -> str:
    engines = engine.all_engines()
    rows = []
    for each in engines:
        latched, reason = each.latch_state()
        if latched:
            rows.append(reason if len(engines) == 1 else f"{each.console_id}: {reason}")
    return f"LATCHED: {'; '.join(rows)} (c clears)" if rows else "none"


def consoles_line(engine: GuardEngine) -> str:
    """The ``l`` key: every console with its id, whether it is enabled (a guard serves enabled consoles only), latched or not, and the
    one shared lease. Ids only; never a host."""
    lease = engine.lease_remaining()
    lease_text = "no lease" if lease is None else f"lease {int(lease // 60)} min {int(lease % 60)} s"
    rows = [f"{each.console_id} enabled {'LATCHED' if each.latch_state()[0] else 'clear'}"
            f"{' playing' if each._play is not None else ''}" for each in engine.all_engines()]  # fmt: skip
    return "; ".join(rows) + f"; {lease_text}"


def _waiting_confirm_rows(engine: GuardEngine, handler: KeyHandler) -> list[str]:
    """One status row when a confirm is queued behind an open key prompt (HF-GV: the hidden question is named)."""
    waiting = engine.waiting_confirms() if handler.prompting else []
    if not waiting:
        return []
    first = waiting[0]
    left = max(0.0, first.timeout_s - (engine.now() - first.asked_at))
    steps = int(-(-left // COUNTDOWN_STEP_S)) * COUNTDOWN_STEP_S  # whole steps, rounded up
    return [f"confirm : {len(waiting)} waiting from pid {first.client.pid}, ~{steps} s left: Esc to see it"]


PHASE0_LINE = "PHASE 0 MODE: any local process may play"
PHASE0_ENFORCED_LINE = "PHASE 0 MODE: a client said hello, so binding is enforced now"


KEYS_LINE = "keys: g grant lease | b bind client | c clear latch | l consoles | e end lease + neutral | n neutral | q quit"
FRAME_HOME = "\x1b[H"
ERASE_LINE = "\x1b[K"
ERASE_BELOW = "\x1b[J"


TOO_SMALL_LINE = "window too small: enlarge it to answer"
NO_SIZE_LINE = "terminal reports no size: nothing can be answered here"
REPAINT_S = 2.0  # an unchanged frame is written again this often (the screen may have been cleared)
MIN_PROMPT_COLS = 10


def _cells(char: str) -> int:
    """Return the terminal cells ``char`` takes: 1 for ASCII, 2 for any other code point.

    Terminals disagree on emoji presentation (VS16), ambiguous-width letters and combining marks, so every
    non-ASCII code point counts 2: an over-count only wastes room, an under-count scrolls the prompt off.
    """
    return 1 if ord(char) < 0x80 else 2


def _width(text: str) -> int:
    """Return the cells ``text`` takes on a terminal row."""
    return sum(_cells(char) for char in text)


def _wrap(text: str, width: int) -> list[str]:
    """Split ``text`` into rows of at most ``width`` terminal cells (an empty text is one empty row)."""
    rows: list[str] = []
    row, used = "", 0
    for char in text:
        cells = _cells(char)
        if used + cells > width and row:
            rows.append(row)
            row, used = "", 0
        row += char
        used += cells
    return [*rows, row] if row or not rows else rows


def _clip(text: str, width: int) -> str:
    """Return ``text`` cut to at most ``width`` terminal cells."""
    return _wrap(text, width)[0] if text else ""


def _fit_rows(
    banner: str,
    status: list[tuple[int, str]],
    actions: list[str],
    keys: str,
    prompt: str,
    size: tuple[int, int],
    asked: bool = True,
) -> tuple[list[str], bool]:
    """Fit the window into ``size`` (columns, rows); return the rows and whether the prompt fits whole.

    Always shown when it fits: the prompt (wrapped by cells, never cut), the keys line and the status lines
    (the least useful status lines go first when even they do not fit). Then, while rows are left: the
    newest last actions, the banner, and the blank separators. Every row but the prompt's is clipped to the
    width. A prompt that does not fit (prompt rows plus one keys row above the window's height, or fewer than
    ``MIN_PROMPT_COLS`` columns) is replaced by one "too small" row (plus the keys line if room): False.
    """
    if size[0] <= 0 or size[1] <= 0:
        return [NO_SIZE_LINE], False  # the terminal reports no size: say so whole, nothing can be answered
    width, height = max(1, size[0] - 1), max(1, size[1])
    prompt_rows = _wrap(prompt, width) if asked else [_clip(prompt, width)]
    if asked and (width < MIN_PROMPT_COLS or len(prompt_rows) + 1 > height):
        rows = [_clip(TOO_SMALL_LINE, width)]
        if height >= 2:
            rows.append(_clip(keys, width))
        return rows, False
    keys_rows = _wrap(keys, width)
    if len(prompt_rows) + len(keys_rows) >= height:
        keys_rows = [_clip(keys, width)]
    room = max(0, height - len(prompt_rows) - len(keys_rows))
    ranked = sorted(range(len(status)), key=lambda i: status[i][0])
    shown = sorted(ranked[:room])
    room -= len(shown)
    kept_actions: list[str] = []
    if room >= 2 and actions:
        kept_actions = [_clip(a, width) for a in actions[-(room - 1) :]]
        room -= 1 + len(kept_actions)
    banner_rows = [_clip(banner, width)] if room >= 1 else []
    room -= len(banner_rows)
    gaps = 0
    if banner_rows and kept_actions and len(kept_actions) == len(actions):
        gaps = min(room, 3)  # blank rows after the banner, before the actions, before the keys
    rows: list[str] = [*banner_rows]
    rows += [""] * (1 if gaps >= 1 and banner_rows else 0)
    rows += [_clip(status[i][1], width) for i in shown]
    if kept_actions:
        rows += [""] * (1 if gaps >= 2 else 0)
        rows += ["last actions:", *kept_actions]
    rows += [""] * (1 if gaps >= 3 else 0)
    return [*rows, *keys_rows, *prompt_rows], True


def compose_frame(
    engine: GuardEngine,
    handler: KeyHandler,
    size: tuple[int, int] | None = None,
) -> tuple[str, bool]:
    """Return the guard window text and whether the asked prompt is wholly in it (always True without ``size``).

    The text starts with cursor-home and ends every line with erase-to-end-of-line, then erases below,
    so a redraw overwrites in place and never scrolls. ``size`` is (columns, rows): the text is then
    fitted to it (see ``_fit_rows``); None leaves it whole.
    """
    status = engine.status()
    lease = status["lease_s"]
    lease_text = "none" if lease is None else f"{int(lease // 60)} min {int(lease % 60)} s left"
    phase0 = [(PHASE0_ENFORCED_LINE if engine.enforcing else PHASE0_LINE)] if engine.phase0 else []
    # (rank when rows run short: low numbers stay longest, text), in display order
    lines = [
        *[(0, text) for text in phase0],
        (7, f"guard   : {source_line()}, pid {os.getpid()}"),
        (5, f"consoles: {', '.join(status['ids'])}"),
        (1, f"lease   : {lease_text}"),
        *[(0, text) for text in _waiting_confirm_rows(engine, handler)],
        (2, f"client  : {_client_text(engine)}"),
        (3, f"latch   : {_latch_text(engine)}"),
        (4, f"playing : {'yes' if status['playing'] else 'no'}" + ("  (neutral tail)" if status["tail"] else "")),
        (6, f"send err: {status['send_errors']}"),
    ]  # fmt: skip
    actions = [f"  {a}" for a in status["last_actions"]]
    prompt = handler.prompt_line()
    fits = True
    if size is None:
        rows = [BANNER, "", *[t for _, t in lines], "", "last actions:", *actions, "", KEYS_LINE, prompt]
    else:
        asked = handler.asked() is not None or handler.prompting
        rows, fits = _fit_rows(BANNER, lines, actions, KEYS_LINE, prompt, size, asked)
        if not fits and handler.prompting and handler.notice:  # the notice gives way, never the question
            rows, fits = _fit_rows(BANNER, lines, actions, KEYS_LINE, handler.prompt_line(with_notice=False), size, asked)
    frame = FRAME_HOME + "".join(row + ERASE_LINE + "\r\n" for row in rows[:-1]) + rows[-1] + ERASE_LINE + ERASE_BELOW
    return frame, fits


def format_screen(
    engine: GuardEngine,
    handler: KeyHandler,
    mark: bool = True,
    size: tuple[int, int] | None = None,
) -> str:
    """Return the guard window text (host, lease, playing, last actions, keys), see ``compose_frame``.

    ``mark`` starts the asked prompt's 300 ms, but only when the prompt fits ``size`` whole; the real
    window passes False and calls ``handler.mark_drawn`` only after the frame was written.
    """
    asked = handler.asked()
    frame, fits = compose_frame(engine, handler, size)
    if mark and fits:
        handler.mark_drawn(asked)
    return frame


def terminal_size(fd: int) -> tuple[int, int]:
    """Return (columns, rows) of the terminal on ``fd``; (80, 24) from ``shutil`` only when ``fd`` has none.

    ``shutil`` reads the COLUMNS and LINES variables first, and they go stale when the window is resized.
    """
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        size = shutil.get_terminal_size((80, 24))
    return size.columns, size.lines





class ScreenPainter:
    """Draw the guard window: re-read the terminal size each frame, rewrite a changed frame, repaint every 2 s."""

    def __init__(
        self,
        out: NonBlockingOut,
        engine: GuardEngine,
        handler: KeyHandler,
        size: Callable[[], tuple[int, int]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._out = out
        self._engine = engine
        self._handler = handler
        self._size = size or (lambda: terminal_size(out.fd))
        handler.fit_check = self._fits_now
        self._clock = clock
        self._on_screen: str | None = None
        self._on_screen_size: tuple[int, int] | None = None
        self._written_at = 0.0
        self._in_flight: tuple[str, tuple[int, int], ConfirmRequest | KeyAsk | None, bool] | None = None
        self._seen: dict[int, ConfirmRequest] = {}  # confirms already met, by identity (kept so an id is never reused)
        self._belled_at: float | None = None
        self._owes_bell = False

    def _ring_for_new_confirms(self) -> None:
        """One BEL per new confirm (by identity, outside the frame, never for a repaint), at most one per 5 s (M3).

        An open key prompt is renewed for every new confirm; a bell also starts the reflex guard.
        """
        waiting = self._engine.waiting_confirms()
        self._seen = {key: each for key, each in self._seen.items() if not each.done}
        fresh = [each for each in waiting if id(each) not in self._seen]
        for each in fresh:
            self._seen[id(each)] = each
        if fresh:
            self._handler.confirm_arrived()
            self._owes_bell = True
        now = self._clock()
        if not self._owes_bell:
            return
        if self._belled_at is not None and now < self._belled_at + BELL_MIN_GAP_S:
            self._owes_bell = False  # a confirm inside the 5 s cap never rings later
            return
        if self._out.write(BELL):  # False while an earlier frame is still draining: ring on a later pass
            self._owes_bell = False
            self._belled_at = now
            self._handler.note_bell()

    def __call__(self) -> None:
        """Draw once.

        The asked prompt's 300 ms starts only after a whole frame that shows the whole prompt was written,
        in one pass or drained over several. A window that cannot show it resets the mark, so no key
        answers a prompt that is not on screen. An unchanged frame is skipped, except every ``REPAINT_S``
        and after a size change (cursor-home rewrite, no clear); that never restarts a running 300 ms.
        """
        size = self._size()
        self._ring_for_new_confirms()
        asked = self._handler.asked()
        frame, fits = compose_frame(self._engine, self._handler, size)
        if asked is not None and not fits:
            asked.drawn_at = None
        if not self._out.flush():
            self._unfit_in_flight(size)  # a pass at another size while it drains: that frame is never marked
            return
        now = self._clock()
        self._promote_in_flight(size, now)
        unchanged = frame == self._on_screen and size == self._on_screen_size and now - self._written_at < REPAINT_S
        if unchanged and (asked is None or not fits or asked.drawn_at is not None):
            return
        if self._out.write(frame):
            self._on_screen, self._on_screen_size, self._written_at = frame, size, now
            if fits and asked is not None:
                self._handler.mark_drawn(asked)
        elif self._out.pending:
            self._in_flight = (frame, size, asked, fits)

    def _unfit_in_flight(self, size: tuple[int, int]) -> None:
        """The window size differs from the one the draining frame was composed for: it must never be marked."""
        if self._in_flight is not None and self._in_flight[1] != size:
            frame, frame_size, asked, _ = self._in_flight
            self._in_flight = (frame, frame_size, asked, False)

    def _fits_now(self) -> bool:
        """Return whether the asked prompt fits the window as it is now (read for every answering key)."""
        return compose_frame(self._engine, self._handler, self._size())[1]

    def _promote_in_flight(self, size: tuple[int, int], now: float) -> None:
        """A frame whose tail has now left the terminal is on screen: record it and mark what it showed."""
        if self._in_flight is None:
            return
        frame, frame_size, asked, fits = self._in_flight
        self._in_flight = None
        self._on_screen, self._on_screen_size, self._written_at = frame, frame_size, now
        if fits and asked is not None and frame_size == size:
            self._handler.mark_drawn(asked)  # only if still the asked one: mark_drawn checks that


def _host_key(host: str) -> str:
    """One host's identity for the duplicate check (n2-4): case, surrounding spaces and a trailing dot are not a second host."""
    return host.strip().rstrip(".").casefold()


def listener_mode(sock_path: Path) -> str | None:
    """Who answers on the guard socket: None when nobody does, else the ``mode`` its ``status`` says ("" for a window,
    "unattended" for a keeper). It asks ``status`` and nothing else."""
    reply = guardclient.status(sock_path)
    return str(reply.get("mode", "")) if reply.get("reachable") else None


def current_front(sock_path: Path | None = None) -> str:
    """Which guard answers now (``words.front_of``), for the words that say what a person does there. It asks ``status`` and
    nothing else, and blocks for that read."""
    return words.front_of(guardclient.status(sock_path))


def run_guard(host: str, port: int, sock_path: Path, stream_in: Any = None, phase0: bool = False,
              consoles: Sequence[tuple[str, str, int, Path | None]] | None = None) -> int:  # fmt: skip
    """Run the guard in this terminal until ``q`` or a signal; return an exit code.

    Exit 2: no terminal, or two ids on one host (``CONSOLE_HOST_DUPLICATE``, nothing is sent). Exit 3: another guard already owns the
    socket (nothing is sent). A keeper that owns it is not "another guard": the window takes the window lock, the keeper steps
    aside, and the window holds the lock until its socket is closed. ``phase0`` lets any local process play until the first hello (the sittings' probes only).
    ``consoles`` (protocol 3) lists ``(id, host, port, latch folder)`` for every enabled console; None serves ``n1`` on ``host``.
    """
    stdin = stream_in or sys.stdin
    if not stdin.isatty():
        print("3ds-mcp guard needs a terminal: the lease is granted by a keypress here.",
              file=sys.stderr)  # fmt: skip
        return 2
    served = list(consoles) if consoles else [(ONE_CONSOLE_ID, host, port, None)]
    if len({_host_key(entry[1]) for entry in served}) != len(served):
        print("3ds-mcp guard: two consoles resolve to one host (console_host_duplicate). Nothing was sent.", file=sys.stderr)
        return 2
    udps: list[socket.socket] = []
    engine: GuardEngine | None = None
    for ident, entry_host, entry_port, folder in served:
        send, sock = make_udp_sender(entry_host, entry_port)
        udps.append(sock)
        if engine is None:
            engine = GuardEngine(send, host=entry_host, phase0=phase0, console_id=ident, state=folder)
        else:
            engine.add_console(ident, send, entry_host, folder or default_state_dir())
    assert engine is not None
    handler = KeyHandler(engine)
    stop = threading.Event()
    server = GuardServer(engine, sock_path)
    lock = windowlock.lock_path(sock_path)
    lock_fd: int | None = None
    try:
        try:
            server.start()  # claim the socket FIRST: a second guard must disturb nothing
        except RuntimeError:
            if listener_mode(sock_path) != "unattended":
                raise
            lock_fd = windowlock.take(lock)  # the keeper steps aside and removes its socket file
            deadline = time.monotonic() + TAKEOVER_S
            # Not start() at once: a keeper that is closing removes the file at the path as its last act, ours too.
            while sock_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            server.start()
            for member in engine.all_engines():
                member.load_latch()  # a latch the keeper wrote while these engines were made
        else:
            try:
                lock_fd = windowlock.take(lock)
            except OSError as exc:
                print(f"3ds-mcp guard: the window lock cannot be taken (error {exc.errno}); going on.", file=sys.stderr)
    except (RuntimeError, OSError) as exc:
        if lock_fd is not None:
            windowlock.release(lock_fd)
        for sock in udps:
            sock.close()
        print(f"3ds-mcp guard: {exc}. Is another guard running in this account? Nothing was sent.",
              file=sys.stderr)  # fmt: skip
        return EXIT_ALREADY_RUNNING
    ticker = Ticker(engine)
    tick_thread = threading.Thread(target=ticker.run, args=(stop,), name="guard-ticks")
    out: NonBlockingOut | None = None
    keys: TtyKeys | None = None
    uninstall = None
    try:
        atexit.register(engine.shutdown_neutral)
        engine.neutral_burst()  # neutral on start
        with TtyKeys(stdin) as keys:
            out = NonBlockingOut(sys.stdout.fileno())
            uninstall = install_signal_handlers(engine, stop, on_resume=keys.reapply)
            tick_thread.start()

            run_loop(engine, handler, keys, stop, draw=ScreenPainter(out, engine, handler))
    finally:
        stop.set()
        if tick_thread.is_alive():
            tick_thread.join(1)
        engine.shutdown_neutral()  # the last packets the guard ever sends are neutral
        server.close()
        if lock_fd is not None:
            windowlock.release(lock_fd)  # only now: the keeper claims the socket as soon as it is free
        if uninstall is not None:
            uninstall()
        if out is not None:
            out.restore()
        for sock in udps:
            sock.close()
    if ticker.error is not None:
        print(f"3ds-mcp guard: tick thread failed: {ticker.error!r}", file=sys.stderr)
        return 1
    return 0
