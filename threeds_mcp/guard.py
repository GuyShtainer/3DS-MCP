"""The guard: ``3ds-mcp guard``, the foreground program that executes all input.

Three layers, so the safety logic is testable without a terminal:

* ``GuardEngine`` is a pure, tick-driven state machine. It owns the lease (in memory
  only), the playing script and the neutral tail. The clock and the packet sender are
  injected; ``tick()`` is called 60 times a second by the loop.
* ``GuardServer`` is the Unix-socket front (mode 0600, JSON lines, ops ``status``,
  ``play`` and ``abort`` only: there is NO grant operation).
* ``KeyHandler`` + ``run_loop`` + ``run_guard`` are the thin TTY layer (termios/select).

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

Honest limit of the lease: it is granted by "a keypress on a TTY". The guard refuses to
run without a terminal, but a program that allocates a pty (``script``, expect, pexpect)
can type that key too; this is a convention that the assistant is not given a terminal,
not a boundary that a hostile local process cannot cross.
"""

from __future__ import annotations

import atexit
import json
import os
import select
import signal
import socket
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp import __version__
from threeds_mcp.ir import neutral_packet
from threeds_mcp.script import (
    ScriptError,
    Step,
    script_from_json,
    ticks_for,
    total_ms,
    validate_script,
)

TICK_S = 1 / 60
TAIL_INTERVAL_S = 0.25
TAIL_DURATION_S = 2.0
TAIL_PACKETS = int(TAIL_DURATION_S / TAIL_INTERVAL_S) + 1  # next tick, then 8 more
SHUTDOWN_NEUTRALS = 3
STALL_S = 0.1  # a tick this late while playing aborts the script
MAX_JSON_DEPTH = 8
EXIT_ALREADY_RUNNING = 3
LEASE_MIN_MINUTES = 1
LEASE_MAX_MINUTES = 120
MAX_REQUEST_BYTES = 1 << 20
_EPS = 1e-9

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


@dataclass(frozen=True)
class PlayOutcome:
    """The engine's answer to a finished play (also what the socket replies with)."""

    ok: bool
    status: str
    error: str
    sent_ms: list[float]
    anchor_wall: float
    anchor_mono: float


class GuardEngine:
    """The tick-driven guard state machine (no sockets, no terminal)."""

    def __init__(
        self,
        send: Callable[[bytes], None],
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        host: str = "",
    ) -> None:
        self._send_raw = send
        self._clock = clock
        self._wall = wall
        self.host = host
        self._lock = threading.RLock()
        self._lease_until: float | None = None
        self._play: _Play | None = None
        self._tail_left = 0
        self._tail_next_at = 0.0
        self.actions: deque[str] = deque(maxlen=10)
        self.send_errors = 0
        self.packets_sent = 0
        self._closed = False  # set by close()/shutdown_neutral(): no play packet may follow
        self._closed_neutral_sent = False

    # -- helpers -----------------------------------------------------------------
    def _note(self, text: str) -> None:
        self.actions.append(text)

    def _send(self, packet: bytes) -> None:
        try:
            self._send_raw(packet)
            self.packets_sent += 1
        except OSError as exc:  # never silent: shown in status and in the action log
            self.send_errors += 1
            self._note(f"SEND ERROR: {exc}")

    def _start_tail(self) -> None:
        self._tail_left = TAIL_PACKETS
        self._tail_next_at = 0.0  # due now: the first tail packet goes on the very next tick

    # -- lease -------------------------------------------------------------------
    def grant(self, minutes: int) -> None:
        """Grant a lease of ``minutes`` (1-120). Only the TTY layer calls this."""
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise ValueError("minutes must be an integer")
        if not LEASE_MIN_MINUTES <= minutes <= LEASE_MAX_MINUTES:
            raise ValueError(f"minutes must be {LEASE_MIN_MINUTES}-{LEASE_MAX_MINUTES}")
        with self._lock:
            self._lease_until = self._clock() + minutes * 60
            self._note(f"lease granted: {minutes} min")

    def lease_remaining(self) -> float | None:
        """Return the seconds left on the lease, or None when there is none."""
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

    # -- playing -----------------------------------------------------------------
    def start_play(self, steps: object) -> tuple[_Play | None, str]:
        """Validate and start a script; return ``(play, "")`` or ``(None, error)``.

        Refused whole when the script is invalid, there is no lease, or one is playing.
        A new play cuts the neutral tail short. The lease is checked here, once.
        """
        try:
            script = validate_script(steps)  # type: ignore[arg-type]
        except ScriptError as exc:
            return None, f"invalid script: {exc}"
        with self._lock:
            if self._closed:
                return None, "guard is shutting down"
            if self.lease_remaining() is None:
                return None, "no lease"
            if self._play is not None:
                return None, "busy: a script is already playing"
            packets: list[bytes] = []
            starts: dict[int, int] = {}
            for index, step in enumerate(script):
                starts[len(packets)] = index
                packets.extend([step.packet()] * ticks_for(step.ms))
            play = _Play(script, packets, starts)
            self._play = play
            self._tail_left = 0  # cut the tail short
            self._note(f"play: {len(script)} steps, {total_ms(script)} ms")
            return play, ""

    def play_outcome(self, play: _Play) -> PlayOutcome:
        """Return the outcome of a finished ``play``."""
        ok = play.status == "done"
        error = "" if ok else (play.reason or play.status or "unfinished")
        return PlayOutcome(ok, play.status or "", error, list(play.sent_ms),
                           play.anchor_wall, play.anchor_mono)  # fmt: skip

    def abort(self, reason: str = "abort") -> None:
        """Abort any script and send neutral NOW (not on the next tick), then the tail."""
        with self._lock:
            play = self._play
            if play is not None:
                self._finish(play, "aborted", reason)
            self._send(neutral_packet())
            self._start_tail()
            self._note(f"neutral ({reason})")

    def abort_if_playing(self, reason: str) -> bool:
        """Abort and send neutral only when a script is playing; return whether it was."""
        with self._lock:
            if self._play is None:
                return False
            self.abort(reason)
            return True

    def abort_play(self, play: _Play, reason: str) -> None:
        """Abort ``play`` only if it is still the one playing (a disconnected client)."""
        with self._lock:
            if self._play is play:
                self.abort(reason)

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
        neutrals itself if nobody else has.
        """
        self._closed = True

    def neutral_burst(self) -> None:
        """Abort any script and send neutral three times back to back; stay open."""
        with self._lock:
            play = self._play
            if play is not None:
                self._finish(play, "aborted", "neutral burst")
            self._tail_left = 0
            for _ in range(SHUTDOWN_NEUTRALS):
                self._send(neutral_packet())
            self._note("neutral (burst)")

    def shutdown_neutral(self) -> None:
        """Close the guard, abort and send neutral three times (exit, q, signals).

        After this ``tick`` is silent and no script can start. Safe to call repeatedly.
        """
        self._closed = True
        self.neutral_burst()
        self._closed_neutral_sent = True

    def try_shutdown_neutral(self) -> bool:
        """Signal-handler form: close, and send the neutrals only if the lock is free.

        Returns True when the neutrals were sent here. When another thread holds the lock
        (it is mid-tick), the flag alone is set and that thread's next tick sends them.
        """
        self._closed = True
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self.shutdown_neutral()
        finally:
            self._lock.release()
        return True

    # -- the tick ----------------------------------------------------------------
    def tick(self) -> None:
        """Advance one 60 Hz tick: one packet while playing, else the tail, else silence."""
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
                self._send(play.packets[play.next_tick])
                play.next_tick += 1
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

    # -- status ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Return the guard state as a JSON-ready dict."""
        with self._lock:
            lease = self.lease_remaining()
            return {
                "ok": True,
                "host": self.host,
                "lease_s": lease,
                "playing": self._play is not None,
                "tail": self._tail_left > 0,
                "send_errors": self.send_errors,
                "last_actions": list(self.actions),
            }


class KeyHandler:
    """Maps keys to engine calls: g/e/n/q, abort first."""

    def __init__(self, engine: GuardEngine) -> None:
        self.engine = engine
        self.quit = False
        self.prompting = False
        self.prompt_text = ""
        self.message = ""

    def handle(self, key: str) -> None:
        """Handle one key press. e, n and q abort BEFORE anything else happens."""
        if key in ("e", "n", "q"):
            self.prompting = False
            self.engine.abort(f"key {key}")  # abort-first
            if key == "e":
                self.engine.end_lease()
            elif key == "q":
                self.quit = True
            return
        if self.prompting:
            self._prompt_key(key)
        elif key == "g":
            self.prompting = True
            self.prompt_text = ""
            self.message = f"lease minutes ({LEASE_MIN_MINUTES}-{LEASE_MAX_MINUTES}): "

    def _prompt_key(self, key: str) -> None:
        if key.isdigit() and len(self.prompt_text) < 3:
            self.prompt_text += key
        elif key in ("\x7f", "\b"):
            self.prompt_text = self.prompt_text[:-1]
        elif key == "\x1b":
            self.prompting = False
            self.message = "grant cancelled"
        elif key in ("\r", "\n"):
            self.prompting = False
            try:
                self.engine.grant(int(self.prompt_text))
                self.message = f"lease granted: {self.prompt_text} min"
            except ValueError as exc:
                self.message = f"not granted: {exc}"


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
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout))
        if not ready:
            return None
        try:
            data = os.read(fd, 1)
        except BlockingIOError:
            return None
        return data.decode("latin-1") if data else None


class NonBlockingOut:
    """Terminal output that can never block: a frame the terminal cannot take is dropped."""

    def __init__(self, fd: int) -> None:
        import fcntl

        self._fd = fd
        self._fcntl = fcntl
        self._flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, self._flags | os.O_NONBLOCK)
        self.dropped = 0

    def write(self, text: str) -> None:
        """Write ``text`` if the terminal takes it now; count a dropped frame otherwise."""
        try:
            os.write(self._fd, text.encode("utf-8", "replace"))
        except (BlockingIOError, InterruptedError):
            self.dropped += 1
        except OSError:
            self.dropped += 1  # the terminal went away; the signals will end us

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
    """Unix-socket front for the engine: JSON lines, ops status/play/abort only."""

    def __init__(self, engine: GuardEngine, path: Path) -> None:
        self.engine = engine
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

    def close(self) -> None:
        """Stop serving and remove the socket file."""
        self._closing.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._sock is not None:
            self._sock.close()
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
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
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
            return self._reply(conn, self.engine.status())
        if op == "abort":
            self.engine.abort("socket abort")
            return self._reply(conn, {"ok": True})
        if op == "play":
            return self._play(conn, request.get("script"))
        return self._reply(conn, {"ok": False, "error": f"unknown op {op!r}"})

    @staticmethod
    def _client_gone(conn: socket.socket) -> bool:
        """True when the peer has closed (EOF is already waiting on the socket)."""
        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            return False
        try:
            return not conn.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _play(self, conn: socket.socket, raw_script: object) -> bool:
        try:
            script = script_from_json(raw_script)
        except ScriptError as exc:
            return self._reply(conn, {"ok": False, "error": f"invalid script: {exc}"})
        if self._client_gone(conn):  # e.g. it timed out while we were stopped (Ctrl-Z)
            self.engine.abort("client gone before play")  # neutral, no input
            return False
        play, error = self.engine.start_play(script)
        if play is None:
            return self._reply(conn, {"ok": False, "error": error})
        while not play.finished.wait(0.005):
            readable, _, _ = select.select([conn], [], [], 0)
            if readable:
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


def format_screen(engine: GuardEngine, handler: KeyHandler) -> str:
    """Return the guard window text (host, lease, playing, last actions, keys)."""
    status = engine.status()
    lease = status["lease_s"]
    lease_text = "none" if lease is None else f"{int(lease // 60)} min {int(lease % 60)} s left"
    lines = [
        BANNER,
        "",
        f"guard   : {source_line()}, pid {os.getpid()}",
        f"console : {status['host']}",
        f"lease   : {lease_text}",
        f"playing : {'yes' if status['playing'] else 'no'}"
        + ("  (neutral tail)" if status["tail"] else ""),
        f"send err: {status['send_errors']}",
        "",
        "last actions:",
        *[f"  {a}" for a in status["last_actions"]],
        "",
        "keys: g grant lease | e end lease + neutral | n neutral | q quit",
        handler.message + (handler.prompt_text if handler.prompting else ""),
    ]
    return "\x1b[2J\x1b[H" + "\r\n".join(lines)


def run_guard(host: str, port: int, sock_path: Path, stream_in: Any = None) -> int:
    """Run the guard in this terminal until ``q`` or a signal; return an exit code.

    Exit 2: no terminal. Exit 3: another guard already owns the socket (nothing is sent).
    """
    stdin = stream_in or sys.stdin
    if not stdin.isatty():
        print("3ds-mcp guard needs a terminal: the lease is granted by a keypress here.",
              file=sys.stderr)  # fmt: skip
        return 2
    send, udp = make_udp_sender(host, port)
    engine = GuardEngine(send, host=host)
    handler = KeyHandler(engine)
    stop = threading.Event()
    server = GuardServer(engine, sock_path)
    try:
        server.start()  # claim the socket FIRST: a second guard must disturb nothing
    except (RuntimeError, OSError) as exc:
        udp.close()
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

            def draw() -> None:
                assert out is not None
                out.write(format_screen(engine, handler))

            run_loop(engine, handler, keys, stop, draw=draw)
    finally:
        stop.set()
        if tick_thread.is_alive():
            tick_thread.join(1)
        engine.shutdown_neutral()  # the last packets the guard ever sends are neutral
        server.close()
        if uninstall is not None:
            uninstall()
        if out is not None:
            out.restore()
        udp.close()
    if ticker.error is not None:
        print(f"3ds-mcp guard: tick thread failed: {ticker.error!r}", file=sys.stderr)
        return 1
    return 0
