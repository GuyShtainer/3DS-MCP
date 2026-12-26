"""``guardapp wait``: ends when the guard app's state changes in a way a chat waits for (GUARD-APP-PLAN 2).

The guard cannot start a talk with a chat. The host keeps a small state file; Claude runs this command in the background
after a refused call or a question that ran out, and its end wakes the chat. The file holds numbers and process numbers
only, no text and no title, and gives no right to anything: a forged one only wakes Claude.

The file, written by the host (mode 0600)::

    {"v": 1, "n": counter, "host": pid, "gone": bool,
     "time":     null | {"n": k, "pid": server, "until": wall},
     "again":    null | {"n": k, "pid": server, "after": wall},
     "not_now":  null | {"n": k, "pid": server, "at": wall},
     "unlocked": null | {"n": k}}

It prints one word: ``time``, ``again``, ``not-now``, ``unlocked`` or ``gone`` (no guard app: open it, then ask again).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from threeds_mcp.config import state_dir
from threeds_mcp.guard import pid_is_alive
from threeds_mcp.unattended import caller

STATE_NAME = "guardapp-state.json"
NOT_NOW_S = 600.0  # a "not now" is silent for this long (section 2)
POLL_S = 0.5
MAX_STATE_BYTES = 4096
WRAPPERS = ("uv", "uvx")  # programs that may stand between a chat and its server
WORDS = {"time": "time", "again": "again", "not_now": "not-now", "unlocked": "unlocked"}
GONE = "gone"


def state_file() -> Path:
    """The state file in the state folder."""
    return state_dir() / STATE_NAME


def read_state(path: Path) -> dict[str, Any] | None:
    """The state file's content; None when it is missing or cannot be used."""
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(MAX_STATE_BYTES))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def write_state(path: Path, state: dict[str, Any]) -> None:
    """Replace the state file whole, mode 0600. Raises ``OSError``."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)  # mkstemp makes it 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)  # left only when something above failed


def is_mine(server: object, me: int, table: Callable[[], str] = caller.process_table) -> bool | None:
    """Whether server process ``server`` was started by a program above process ``me`` (the same chat); None when the
    processes cannot be seen."""
    if not isinstance(server, int):
        return None
    try:
        processes = caller._parse(table())
    except (OSError, subprocess.SubprocessError):
        return None
    if server not in processes or me not in processes:
        return None
    above, pid = set(), me
    while pid in processes and processes[pid][0] not in above:
        pid = processes[pid][0]
        above.add(pid)
    parent = processes[server][0]
    if parent in processes and processes[parent][1].rsplit("/", 1)[-1] in WRAPPERS:
        parent = processes[parent][0]
    return parent > 1 and parent in above


def _ready(state: dict[str, Any], start: int, now: float, mine: Callable[[object], bool | None]) -> str | None:
    """The word for what ``state`` holds that ends a wait begun at counter ``start``, or None.

    Time given after the start wakes every chat (a wasted call at worst); time that was already given at the start counts
    only for this chat's own server, so that another chat's time cannot make this one call again and again.
    """
    entry = state.get("time")
    if isinstance(entry, dict) and entry.get("until", 0) > now and (entry.get("n", 0) > start or mine(entry.get("pid"))):
        return WORDS["time"]
    entry = state.get("again")
    if isinstance(entry, dict) and now >= entry.get("after", 0) and mine(entry.get("pid")) is not False:
        return WORDS["again"]
    entry = state.get("not_now")
    if isinstance(entry, dict) and now - entry.get("at", 0) < NOT_NOW_S and mine(entry.get("pid")) is not False:
        return WORDS["not_now"]
    entry = state.get("unlocked")
    if isinstance(entry, dict) and entry.get("n", 0) > start:
        return WORDS["unlocked"]
    return None


def wait(path: Path, *, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
         alive: Callable[[int], bool] = pid_is_alive, mine: Callable[[object], bool | None] | None = None) -> str:  # fmt: skip
    """Block until something changes and return its word."""
    if mine is None:
        me = os.getpid()

        def mine(server: object) -> bool | None:
            return is_mine(server, me)

    start: int | None = None
    while True:
        state = read_state(path)
        if state is None or state.get("gone") or not alive(state.get("host", 0)):
            return GONE
        try:
            if start is None:
                start = int(state.get("n", 0))
            word = _ready(state, start, clock(), mine)
        except (TypeError, ValueError):  # not the host's file
            return GONE
        if word is not None:
            return word
        sleep(POLL_S)


def main(out: TextIO | None = None) -> int:
    """``guardapp wait``: print the word and return 0; 130 when interrupted."""
    try:
        word = wait(state_file())
    except KeyboardInterrupt:
        return 130
    print(word, file=out or sys.stdout, flush=True)
    return 0
