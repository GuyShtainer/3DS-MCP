"""The keeper's commands: ``guard --unattended`` under its life lock, and what a person asks of the keeper
(UNATTENDED-PLAN 3.1, 3.2, 4.3).

What starts the keeper is behind ``StartWay``; there is none yet (``real_way``), so nothing here starts one.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol, TextIO

from threeds_mcp import consoles, guardclient
from threeds_mcp.config import console_state_dir, guard_socket_path
from threeds_mcp.guard import (
    EXIT_ALREADY_RUNNING,
    LATCH_FILE,
    PENDING_FILE,
    clean_text,
    peer_pid,
    pid_is_alive,
)
from threeds_mcp.server.latchfiles import read_entries
from threeds_mcp.unattended import keeper, windowlock
from threeds_mcp.unattended.park import read_park, status_summary
from threeds_mcp.unattended.policy import Policy, PolicyError, days_left
from threeds_mcp.unattended.refused import note_refusal, read_refusal

KEEPER_LOCK = "keeper.lock"  # beside the guard socket, held for the keeper's whole life
PS_TIMEOUT_S = 5.0
RETRY_SEEN_S = 11.0  # the keeper tries a failed send again every 10 s
NETWORK_HINT = (
    "macOS may be asking about the local network: answer Allow (System Settings, Privacy, Local Network), "
    "or the console is off"
)
LOG_LINE = "log: keeper.log in the state folder"


# --- what a command is made of ---------------------------------------------------


class StartError(Exception):
    """The keeper could not be started or unwanted; the text is a sentence for a person."""


class StartWay(Protocol):
    """What starts the keeper and keeps it running."""

    def wanted(self) -> bool:
        """True when the keeper is meant to run."""

    def start(self) -> None:
        """Want the keeper and start it. Raises ``StartError``."""

    def unwant(self) -> None:
        """Stop wanting it, so that it is not started again. Raises ``StartError``."""

    def job_note(self, pid: int) -> tuple[str, bool]:
        """A line to print about the job when the keeper is process ``pid`` (or ""), and whether all is well."""


def real_way() -> StartWay | None:
    """The way of this Mac; None until the network probe has decided which program starts the keeper."""
    return None


@dataclass(frozen=True)
class Answer:
    """What answers on the guard socket: its status reply, and the process number of that same connection."""

    reply: dict[str, Any]
    pid: int | None

    @property
    def is_keeper(self) -> bool:
        """True for a keeper; False for a guard window."""
        return self.reply.get("mode") == "unattended"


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
    if answer is not None:
        parts.say("a guard window is open")
    else:
        parts.say(f"the keeper does not run ({'wanted' if wanted else 'not wanted'})")
    parts.say(_policy_line_here(parts))
    ids = answer.reply.get("ids", {}) if answer is not None else dict.fromkeys(parts.consoles(), {})
    for ident, entry in ids.items():
        parts.say(_console_line(ident, {**_console_here(ident), **entry}))
    if answer is None:
        code = read_refusal() if wanted else None
        if code is not None:
            parts.say(_refusal_sentence(code))
        if windowlock.held(keeper_lock(sock)):
            parts.say("a keeper is starting or stopping")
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
    policy = answer.reply.get("policy") or {}
    parts.say(_policy_line(policy.get("code", ""), policy.get("days_left")))
    ids = answer.reply.get("ids", {})
    for ident, entry in ids.items():
        parts.say(_console_line(ident, entry))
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


def _console_here(ident: str) -> dict[str, Any]:
    """One console's entry as a keeper's status has it, read from its folder."""
    folder = console_state_dir(ident)
    reason = _latch_reason(folder)
    return {"latched": reason is not None, "latch_reason": reason or "", "park": status_summary(read_park(folder))}


def _console_line(ident: str, entry: dict[str, Any]) -> str:
    notes = []
    if entry.get("latched"):
        notes.append(f"latched: {clean_text(entry.get('latch_reason'))}")
    park = entry.get("park", {})
    if park is None:
        notes.append("park: not known")
    elif park.get("parked"):
        notes.append(f"parked: {park.get('hand_step')}")
    if entry.get("refused"):
        notes.append(f"refused: {clean_text(entry['refused'])}")
    return f"{clean_text(ident)}: {'; '.join(notes) if notes else 'not latched, not parked'}"


def _refusal_sentence(code: str) -> str:
    """What the kept code of the last refusal means to a person."""
    if code == "no_console":
        return "the last start was refused: no console to serve; pair one: 3ds-mcp pair <console-ip> <code>"
    if code == "already_running":
        return "the last start was refused: another keeper or guard held the socket"
    return f"the last start was refused by the policy ({code}); see: 3ds-mcp policy doctor"
