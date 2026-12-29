"""Who asks to use the unattended switch: the menu bar icon, a person at a terminal, or an agent
(UNATTENDED-SWITCH-PLAN 1.6).

It stops accidents, not a program that hides its variables and its parent.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from enum import Enum

from threeds_mcp import menubar

PS_TIMEOUT_S = 5.0
AGENT_VARIABLE = "CLAUDE_CODE_CHILD_SESSION"  # not CLAUDECODE: editors set that in a person's own terminal too
AGENT_PROGRAM = "claude"


class Caller(Enum):
    """Who asks."""

    MENU = "menu"
    TERMINAL = "terminal"
    AGENT = "agent"
    APP = "app"  # the guard app, calling the switch from its own process; `who` never answers it


class NotTheMenu(Exception):
    """``--by menu`` came from a process whose parent is not the menu bar icon."""


class CannotSee(Exception):
    """``--by menu`` was given and the processes above this one cannot be seen: it is not known who asks."""


def process_table() -> str:
    """One line ``pid ppid program`` per process, from ``ps``. Raises ``OSError`` or ``subprocess.SubprocessError``."""
    done = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,comm="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          env={**os.environ, **menubar.PS_LOCALE}, timeout=PS_TIMEOUT_S, check=True)  # fmt: skip
    return done.stdout.decode("utf-8", "replace")


def _parse(table: str) -> dict[int, tuple[int, str]]:
    processes = {}
    for line in table.splitlines():
        fields = line.split(maxsplit=2)  # the program's path may hold spaces
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            processes[int(fields[0])] = (int(fields[1]), fields[2].rstrip())
    return processes


def _ancestors(processes: dict[int, tuple[int, str]], pid: int) -> list[str]:
    """The programs above process ``pid``, the direct parent first; stops at a loop of parents."""
    programs, seen = [], {pid}
    parent = processes[pid][0]
    while parent in processes and parent not in seen:
        seen.add(parent)
        grandparent, program = processes[parent]
        programs.append(program)
        parent = grandparent
    return programs


def who(by_menu: bool, *, env: Mapping[str, str] | None = None, pid: int | None = None,
        table: str | None = None) -> Caller:  # fmt: skip
    """Who asks: process ``pid`` (this one) with variables ``env`` among the processes of ``table``.

    A process table that cannot be had, or that does not hold ``pid``, makes it an agent; with ``by_menu`` it raises
    ``CannotSee``, so the click is nobody's. Raises ``NotTheMenu`` when ``by_menu`` is given and the direct parent is not
    the installed menu bar app.
    """
    env = os.environ if env is None else env
    pid = os.getpid() if pid is None else pid
    try:
        processes = _parse(process_table() if table is None else table)
    except (OSError, subprocess.SubprocessError):
        processes = {}
    if pid not in processes:
        if by_menu:
            raise CannotSee
        return Caller.AGENT
    ancestors = _ancestors(processes, pid)
    if by_menu:
        if ancestors and menubar.is_app(ancestors[0]):
            return Caller.MENU
        raise NotTheMenu
    if env.get(AGENT_VARIABLE) or any(program.rsplit("/", 1)[-1] == AGENT_PROGRAM for program in ancestors):
        return Caller.AGENT
    return Caller.TERMINAL
