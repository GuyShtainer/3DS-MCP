"""The keeper's commands: ``guard --unattended`` under its life lock, and what a person asks of the keeper
(UNATTENDED-PLAN 3.1, 3.2, 4.3).

What starts the keeper is behind ``StartWay``; this Mac's is a launchd job (``launchd``, ``real_way``).
"""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import subprocess
import sys
import termios
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Protocol, TextIO

from threeds_mcp import consoles, guardclient
from threeds_mcp.config import console_state_dir, guard_socket_path, state_dir
from threeds_mcp.guard import (
    EXIT_ALREADY_RUNNING,
    LATCH_FILE,
    PENDING_FILE,
    clean_text,
    peer_pid,
    pid_is_alive,
)
from threeds_mcp.server.latchfiles import read_entries
from threeds_mcp.stress.fence import NoTty, require_tty
from threeds_mcp.unattended import keeper, windowlock
from threeds_mcp.unattended.park import HAND_STEPS, clear_park, read_park, status_summary
from threeds_mcp.unattended.policy import Policy, PolicyError, days_left
from threeds_mcp.unattended.refused import REFUSED_FILE, clear_refusal, note_refusal, read_refusal

KEEPER_LOCK = "keeper.lock"  # beside the guard socket, held for the keeper's whole life
PS_TIMEOUT_S = 5.0
RETRY_SEEN_S = 11.0  # the keeper tries a failed send again every 10 s
NETWORK_HINT = (
    "macOS may be asking about the local network: answer Allow (System Settings, Privacy, Local Network), "
    "or the console is off"
)
LOG_LINE = "log: keeper.log in the state folder"
ON_WAIT_S = 30.0  # from the start of `on` to the keeper's first answer
OFF_WAIT_S = 60.0
POLL_S = 0.5
ASK_AGAIN_S = 1.0  # `off` asks this often while no signal was sent
EXAMPLE = "docs/user/unattended-policy.example.toml"
NO_WAY = "nothing on this Mac can start the keeper yet: that waits for the network probe. Nothing was started."
FORBID_LINE = "delete the policy file to forbid it for good"
QUESTION = "have you done this? y/N "
LATCH_HINT = "unlock it in the guard app (click \"Take over\" first if it shows that), or open 3ds-mcp guard and press c"
NOT_ANSWERING = (
    "a keeper process is there but does not answer: it is starting, stopping, or waits for a console or a guard window"
)
NOT_UNDERSTOOD = "something answers on the guard's socket that is not understood"
CLOSE_THEN_OFF = "close the guard window, then run off again"
OFF_AGAIN = "run 3ds-mcp unattended off again"
CALLED_OFF = "switched off while it was starting; it is not started again"


# --- what a command is made of ---------------------------------------------------


class StartError(Exception):
    """The keeper could not be started or unwanted; the text is a sentence for a person."""


class StartWay(Protocol):
    """What starts the keeper and keeps it running.

    Each of ``wanted``, ``start`` and ``unwant`` needs a time limit of its own: the menu's reader asks ``wanted`` every
    second, ``n3ds_status`` asks it inside the event loop, and all three run while ``switch.lock`` is held.
    """

    def wanted(self) -> bool:
        """True when the keeper is meant to run."""

    def start(self) -> None:
        """Want the keeper and start it: ``wanted`` is True when this returns. Raises ``StartError``."""

    def unwant(self) -> None:
        """Stop wanting it, so that it is not started again. Raises ``StartError``."""

    def job_note(self, pid: int) -> tuple[str, bool]:
        """A line to print about the job when the keeper is process ``pid`` (or ""), and whether all is well."""


def real_way() -> StartWay | None:
    """The way of this Mac: a launchd job. ``Parts`` also takes None: nothing can start the keeper."""
    from threeds_mcp.unattended.launchd import LaunchdWay  # late: that module takes StartError from here

    return LaunchdWay()


@dataclass(frozen=True)
class Answer:
    """What answers on the guard socket: its status reply, and the process number of that same connection."""

    reply: dict[str, Any]
    pid: int | None

    @property
    def is_keeper(self) -> bool:
        """True for a keeper."""
        return self.reply.get("mode") == "unattended"

    @property
    def is_window(self) -> bool:
        """True for a guard window. A reply that is neither this nor a keeper's (an error, another version) says nothing."""
        return self.reply.get("ok") is True and "mode" not in self.reply


def ask(sock_path: Path) -> Answer | None:
    """One connection, one ``status``; None when nobody answers. ``guardclient`` does not hand out its socket."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(guardclient.CONNECT_TIMEOUT_S)
            sock.connect(str(sock_path))
            pid = peer_pid(sock)  # now: the other end may be gone after its reply
            sock.settimeout(guardclient.CONNECT_TIMEOUT_S * 3)
            sock.sendall(b'{"op": "status"}\n')
            buffer = b""
            while b"\n" not in buffer:
                chunk = sock.recv(65536)
                if not chunk:
                    return None
                buffer += chunk
        reply = json.loads(buffer.split(b"\n", 1)[0])
    except (OSError, ValueError):
        return None
    return Answer(reply, pid) if isinstance(reply, dict) else None


def _ps_start_time(pid: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"}, timeout=PS_TIMEOUT_S,
                          check=False)  # fmt: skip


def _drop_typed(fd: int) -> None:
    """Throw away what was typed on terminal ``fd`` and not read yet, so a key pressed early is not an answer."""
    if os.isatty(fd):
        termios.tcflush(fd, termios.TCIFLUSH)


@dataclass(frozen=True)
class Parts:
    """Every source and effect of the commands; the defaults are the real ones."""

    way: StartWay | None = field(default_factory=real_way)
    load: Callable[[], Policy] = field(default_factory=lambda: keeper.installed_policy)
    consoles: Callable[[], list[str]] = field(default_factory=lambda: consoles.configured_ids)
    ask: Callable[[Path], Answer | None] = field(default_factory=lambda: ask)
    ps: Callable[[int], subprocess.CompletedProcess[bytes]] = field(default_factory=lambda: _ps_start_time)
    kill: Callable[[int, int], None] = field(default_factory=lambda: os.kill)
    alive: Callable[[int], bool] = field(default_factory=lambda: pid_is_alive)
    clock: Callable[[], float] = field(default_factory=lambda: time.monotonic)
    sleep: Callable[[float], None] = field(default_factory=lambda: time.sleep)
    out: TextIO = field(default_factory=lambda: sys.stdout)
    root: Path = field(default_factory=lambda: Path(__file__).parents[2])  # the checkout this code runs from
    fds: tuple[int, int] = (0, 1)  # stdin and stdout, both of which must be a terminal for `unpark`
    isatty: Callable[[int], bool] = field(default_factory=lambda: os.isatty)
    read_line: Callable[[], str] = field(default_factory=lambda: sys.stdin.readline)
    drop_typed: Callable[[int], None] = field(default_factory=lambda: _drop_typed)
    # What the switch adds for one caller. ``called_off``: a person has switched off since this `on` began. ``may_start``:
    # a line why `on` must not start now, or "". ``may_stop``: a line why `off` must not stop a keeper that gave this
    # answer (None: none), or "".
    called_off: Callable[[], bool] = field(default_factory=lambda: lambda: False)
    may_start: Callable[[], str] = field(default_factory=lambda: lambda: "")
    may_stop: Callable[[Answer | None], str] = field(default_factory=lambda: lambda answer: "")

    def say(self, line: str) -> None:
        print(line, file=self.out, flush=True)

    def wanted(self) -> bool:
        return self.way is not None and self.way.wanted()


def keeper_lock(sock_path: Path) -> Path:
    """The keeper's lock file beside the guard socket at ``sock_path``."""
    return Path(sock_path).with_name(KEEPER_LOCK)


def run_unattended(sock_path: Path) -> int:
    """Run the keeper with ``keeper.lock`` held, so two starts at one instant cannot both claim a stale socket. Returns
    ``run_keeper``'s exit code; 3 when another keeper holds the lock; 1 when the lock cannot be made."""
    try:
        Path(sock_path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = windowlock.take(keeper_lock(sock_path))
    except BlockingIOError:
        note_refusal("already_running", "not started: another keeper holds keeper.lock. Nothing was sent.", log=keeper.log)
        return EXIT_ALREADY_RUNNING
    except OSError as exc:
        keeper.log(f"not started: keeper.lock cannot be taken (error {exc.errno}). Nothing was sent.")
        return keeper.EXIT_TICK_FAILED
    try:
        return keeper.run_keeper(sock_path)  # no parts: the keeper's own defaults are the whole set
    finally:
        windowlock.release(fd)


# --- status ----------------------------------------------------------------------


def status(parts: Parts) -> int:
    """Print what runs, under which policy and what each console waits for. 0: it runs, or it is not wanted; 1: it is wanted
    and does not run, or the start way says that something is wrong."""
    sock = Path(guard_socket_path())
    answer = parts.ask(sock)
    if answer is not None and answer.is_keeper:
        return _status_running(parts, sock, answer)
    wanted = parts.wanted()
    window = answer is not None and answer.is_window
    if answer is not None:
        parts.say("a guard window is open" if window else NOT_UNDERSTOOD)
    elif windowlock.held(keeper_lock(sock)):
        parts.say(NOT_ANSWERING)
    else:
        parts.say(f"the keeper does not run ({'wanted' if wanted else 'not wanted'})")
    parts.say(_policy_line_here(parts))
    ids = answer.reply.get("ids", {}) if window else dict.fromkeys(parts.consoles(), {})
    for ident, entry in ids.items():
        parts.say(console_line(ident, {**console_here(ident), **entry}))
    if answer is None:
        code = read_refusal() if wanted else None
        if code is not None:
            parts.say(refusal_sentence(code))
    parts.say(LOG_LINE)
    return 1 if wanted else 0


def _status_running(parts: Parts, sock: Path, answer: Answer) -> int:
    well = True
    parts.say("the keeper runs")
    if answer.pid is None:
        parts.say("keeper: process not known")
    else:
        parts.say(f"keeper: process {answer.pid}, started {_start_time(parts, answer.pid)}")
        if parts.way is not None:
            note, well = parts.way.job_note(answer.pid)
            if note:
                parts.say(note)
    policy = answer.reply.get("policy")
    if isinstance(policy, dict) and "code" in policy:
        parts.say(_policy_line(policy["code"], policy.get("days_left")))
    else:
        parts.say("policy: not known")
    ids = answer.reply.get("ids", {})
    for ident, entry in ids.items():
        parts.say(console_line(ident, entry))
    if _sends_grow(parts, sock, ids):
        parts.say(NETWORK_HINT)
    parts.say(LOG_LINE)
    return 0 if well else 1


def _start_time(parts: Parts, pid: int) -> str:
    try:
        done = parts.ps(pid)
    except (OSError, subprocess.TimeoutExpired):
        return "not known"
    text = done.stdout.decode("ascii", "replace").strip()
    return clean_text(text) if done.returncode == 0 and text else "not known"


def _sends_grow(parts: Parts, sock: Path, ids: dict[str, Any]) -> bool:
    """True when a console with failed sends has more of them ``RETRY_SEEN_S`` later."""
    before = {ident: entry.get("send_errors", 0) for ident, entry in ids.items() if entry.get("send_errors", 0) > 0}
    if not before:
        return False
    parts.sleep(RETRY_SEEN_S)
    later = parts.ask(sock)
    if later is None:
        return False
    after = later.reply.get("ids", {})
    return any(after.get(ident, {}).get("send_errors", 0) > count for ident, count in before.items())


def _policy_line(code: str, days: int | None) -> str:
    if code:
        return f"policy: {code}"
    return "policy: valid" if days is None else f"policy: valid, {days} days left"


def _policy_line_here(parts: Parts) -> str:
    try:
        policy = parts.load()
    except PolicyError as exc:
        return _policy_line(exc.code, None)
    return _policy_line("", days_left(policy, date.today()))


def _latch_reason(folder: Path) -> str | None:
    """Why the console of ``folder`` is latched, from its latch files; None when it is not."""
    for name in (LATCH_FILE, PENDING_FILE):
        entries = read_entries(folder / name)
        if entries:
            return entries[0].text
    return None


def console_here(ident: str) -> dict[str, Any]:
    """One console's entry as a keeper's status has it, read from its folder."""
    folder = console_state_dir(ident)
    reason = _latch_reason(folder)
    return {"latched": reason is not None, "latch_reason": reason or "", "park": status_summary(read_park(folder))}


def console_line(ident: str, entry: dict[str, Any]) -> str:
    notes = []
    if "latched" not in entry:
        notes.append("latch: not known")
    elif entry["latched"]:
        notes.append(f"latched: {clean_text(entry.get('latch_reason'))}")
    park = entry.get("park", {})
    if park is None:
        notes.append("park: not known")
    elif park.get("parked"):
        notes.append(f"parked: {park.get('hand_step')}")
    if entry.get("refused") and not str(entry["refused"]).startswith("parked:"):  # the park is told above
        notes.append(f"refused: {clean_text(entry['refused'])}")
    return f"{clean_text(ident)}: {'; '.join(notes) if notes else 'not latched, not parked'}"


def _refusal_time() -> str:
    """" at <local time>" of the last refusal, from its file's own time; "" when that cannot be read."""
    try:
        since = os.lstat(state_dir() / REFUSED_FILE).st_mtime
    except OSError:
        return ""
    return f" at {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))}"


def refusal_sentence(code: str) -> str:
    """What the kept code of the last refusal means to a person, and when it was: it may be an old one."""
    refused = f"the last start was refused{_refusal_time()}"
    if code == "no_console":
        return f"{refused}: no console to serve; pair one: 3ds-mcp pair <console-ip> <code>"
    if code == "already_running":
        return f"{refused}: another keeper or guard held the socket"
    return f"{refused} by the policy ({code}); see: 3ds-mcp policy doctor"


# --- on --------------------------------------------------------------------------


def on(parts: Parts) -> int:
    """Start the keeper and wait for its first answer. 0: it runs; 1: not (the printed sentence says why). The order of the
    refusals is the point: nothing is started before every one of them has passed."""
    began = parts.clock()
    was_wanted = parts.wanted()
    try:
        parts.load()
    except PolicyError as exc:
        parts.say(f"the policy file cannot be used ({exc.code}): {exc}")
        parts.say("write a draft, then: 3ds-mcp policy check <draft>")
        if (parts.root / EXAMPLE).is_file():
            parts.say(f"an example to copy: {EXAMPLE}")
        return 1
    if (parts.root / ".git").is_file():  # a worktree: it may be removed under a running keeper
        parts.say("run it from the main checkout")
        return 1
    sock = Path(guard_socket_path())
    answer = parts.ask(sock)
    if (answer is not None and answer.is_window) or windowlock.held(windowlock.lock_path(sock)):
        parts.say("close the guard window first")
        return 1
    if answer is not None:
        if not answer.is_keeper:
            parts.say(NOT_UNDERSTOOD)
            return 1
        if parts.wanted():
            parts.say("already runs")
            return 0
        parts.say("a keeper that was started by hand runs: 3ds-mcp unattended off first")
        return 1
    if windowlock.held(keeper_lock(sock)):
        parts.say(f"{NOT_ANSWERING}; try again")
        return 1
    if parts.way is None:
        parts.say(NO_WAY)
        return 1
    clear_refusal()  # so that what is read after the wait is of this start
    off_meanwhile = parts.called_off() or (was_wanted and not parts.wanted())
    why = CALLED_OFF if off_meanwhile else parts.may_start()
    if why:
        parts.say(why)
        return 1
    try:
        parts.way.start()
    except StartError as exc:
        parts.say(str(exc))
        return 1
    return _wait_for_start(parts, sock, began)


def _wait_for_start(parts: Parts, sock: Path, began: float) -> int:
    answer = parts.ask(sock)
    while answer is None or not answer.is_keeper:
        if _off_since_start(parts):
            return _give_up(parts)
        if parts.clock() - began >= ON_WAIT_S:
            code = read_refusal()
            why = refusal_sentence(code) if code else "no reason was kept"
            parts.say(f"the keeper did not answer in {ON_WAIT_S:.0f} s: {why}")
            parts.say(LOG_LINE)
            return 1
        parts.sleep(POLL_S)
        answer = parts.ask(sock)
    if _off_since_start(parts):
        return _give_up(parts)
    parts.say(f"running after {parts.clock() - began:.0f} s")
    failing = _still_failing(parts, sock, answer, began)
    if _off_since_start(parts):
        return _give_up(parts)
    if failing:
        parts.say(NETWORK_HINT)
    return 0


def _off_since_start(parts: Parts) -> bool:
    return parts.called_off() or not parts.wanted()


def _give_up(parts: Parts) -> int:
    """End a running `on` that was switched off; 1. A person's `off` that came just before ``start`` wanted it could not
    take that back, so it is run once more: a person's, which nothing holds back."""
    if parts.wanted() and off(replace(parts, may_stop=lambda answer: "")):
        return 1  # it said why it could not
    parts.say(CALLED_OFF)
    return 1


def _send_errors(answer: Answer) -> int:
    return sum(entry.get("send_errors", 0) for entry in answer.reply.get("ids", {}).values())


def _still_failing(parts: Parts, sock: Path, answer: Answer, began: float) -> bool:
    """Watch the failed sends until they are 0, have not grown for ``RETRY_SEEN_S`` or second ``ON_WAIT_S`` is reached;
    True when they were still growing then."""
    errors, grew_at = _send_errors(answer), None
    seen_at = parts.clock()
    while errors and parts.clock() - began < ON_WAIT_S and not _off_since_start(parts):
        if parts.clock() - (seen_at if grew_at is None else grew_at) >= RETRY_SEEN_S:
            break
        parts.sleep(POLL_S)
        later = parts.ask(sock)
        if later is None:
            break
        now = _send_errors(later)
        if now > errors:
            grew_at = parts.clock()
        errors = now
    return bool(errors) and grew_at is not None and parts.clock() - grew_at < RETRY_SEEN_S


# --- off -------------------------------------------------------------------------


class _MayNotStop(Exception):
    """The answer a signal would go out on says that it must not; the text is the sentence."""


def _want_again(parts: Parts) -> None:
    """Want the keeper again after an `off` that was refused only after ``unwant``: it plays on and keeps its stop
    signal. A person's `off` that came meanwhile wins, also one that comes during the start."""
    if parts.way is None or parts.called_off():
        return
    try:
        parts.way.start()
        if parts.called_off():
            parts.way.unwant()
    except StartError as exc:
        parts.say(str(exc))


def off(parts: Parts) -> int:
    """Stop wanting the keeper and stop the one that answers, also one that answers only during the wait. 0: none runs any
    more; 1: it could not be stopped (the printed sentence says why). At most one SIGTERM, only to the process that
    answered twice as the keeper with the same number; never SIGKILL."""
    sock = Path(guard_socket_path())
    first = parts.ask(sock)  # the number must be known before the socket goes
    why = parts.may_stop(first)  # before `unwant`, which may already end a keeper
    if why:
        parts.say(why)
        return 1
    wanted_before = parts.wanted()
    if parts.way is not None:
        try:
            parts.way.unwant()
        except StartError as exc:
            parts.say(str(exc))
            return 1
    pid = first.pid if first is not None and first.is_keeper else None
    window = (first is not None and first.is_window) or windowlock.held(windowlock.lock_path(sock))
    locked = windowlock.held(keeper_lock(sock))
    if pid is None:
        if first is not None and first.is_keeper:
            parts.say("the keeper answers but its process number cannot be read; it was not stopped")
            return 1
        if window and locked and not wanted_before:  # wanted: `unwant` has asked it to end, so wait for that
            parts.say(CLOSE_THEN_OFF)
            return 1
        if not locked:
            parts.say("the keeper does not run")
            parts.say(FORBID_LINE)
            return 0
    try:
        sent = pid is not None and _signal_if_same(parts, sock, pid)
        problem = _wait_for_end(parts, sock, pid, sent or (window and wanted_before))
    except _MayNotStop as held:
        problem = str(held)
        if wanted_before:
            _want_again(parts)
    if problem:
        parts.say(problem)
        return 1
    parts.say("the keeper has stopped")
    parts.say(FORBID_LINE)
    return 0


def _signal_if_same(parts: Parts, sock: Path, pid: int) -> bool:
    """One SIGTERM, only when the same process still answers as the keeper: an old number may be a stranger's by now.
    True when the signal was tried."""
    again = parts.ask(sock)
    if again is None or not again.is_keeper or again.pid != pid:
        return False
    why = parts.may_stop(again)
    if why:
        raise _MayNotStop(why)
    try:
        parts.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # it ended by itself; the wait sees that
    return True


def _wait_for_end(parts: Parts, sock: Path, pid: int | None, sent: bool) -> str:
    """Wait until process ``pid`` (if known) has ended and ``keeper.lock`` is free; "" then, else the sentence that says why
    not. While no signal was ``sent``, ask again every ``ASK_AGAIN_S``: a keeper that answers now is signalled after the
    same two answers, and a window that answers ends the wait."""
    began = asked = parts.clock()
    why = ""  # what the last question of this wait found, when it was not a keeper
    while (pid is not None and parts.alive(pid)) or windowlock.held(keeper_lock(sock)):
        if parts.clock() - began >= OFF_WAIT_S:
            return f"the keeper has not ended after {OFF_WAIT_S:.0f} s{why}; {OFF_AGAIN}"
        parts.sleep(POLL_S)
        if sent or parts.clock() - asked < ASK_AGAIN_S:
            continue
        asked = parts.clock()
        answer = parts.ask(sock)
        if answer is None:
            why = f": {NOT_ANSWERING}"
            continue
        if answer.is_window:
            return CLOSE_THEN_OFF
        if not answer.is_keeper:
            why = f": {NOT_UNDERSTOOD}"
            continue
        why = ""
        if answer.pid is not None and _signal_if_same(parts, sock, answer.pid):
            pid, sent = answer.pid, True
    return ""


# --- unpark ----------------------------------------------------------------------


def unpark(parts: Parts, ident: str) -> int:
    """Show the park of console ``ident`` and, on a person's ``y``, remove that one. It never clears a latch.
    0: removed, or there was none; 1: it stays; 2: no terminal."""
    try:
        require_tty(*parts.fds, isatty=parts.isatty)
    except NoTty:
        parts.say("unpark needs a terminal: a person answers it")
        return 2
    folder = console_state_dir(ident)
    record = read_park(folder)
    if record is None:
        parts.say(f"{ident} is not parked")
        return 0
    parts.say(f"{ident} is parked: {record.reason}")
    parts.say(HAND_STEPS[record.reason])
    if record.reason == "latched_wait":
        if _latch_reason(folder) is None:
            parts.say("there is no latch any more: the keeper removes this park itself when it runs")
        else:
            parts.say(f"this command never clears a latch and does not remove this park: {LATCH_HINT}")
        return 1
    if record.reason == "recover_cap":  # removing it only brings it back, with a new message
        parts.say("nothing to confirm")
        return 1
    parts.drop_typed(parts.fds[0])
    parts.out.write(QUESTION)
    parts.out.flush()
    if parts.read_line().strip().lower() != "y":
        parts.say(f"not cleared: the answer was not y; {ident} stays parked")
        return 1
    try:
        cleared = clear_park(folder, only=record)
    except OSError as exc:
        if exc.errno == errno.ETIMEDOUT:  # the park lock was not freed in time
            parts.say(f"not cleared: the folder of {ident} is held by another process; run it again")
        else:
            parts.say(f"not cleared: the park cannot be removed (error {exc.errno})")
        return 1
    if not cleared:
        parts.say(f"not cleared: the park of {ident} changed while you were reading; run it again")
        return 1
    parts.say(f"{ident} is no longer parked")
    if _latch_reason(folder) is not None:
        parts.say(f"{ident} is still latched: this command never clears a latch; {LATCH_HINT}")
    return 0
