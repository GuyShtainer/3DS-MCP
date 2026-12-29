"""``3ds-mcp screens [start|stop] [--console ID]``: the Mac window that shows both screens of every console, live (mcp-358).

The program is built from the packaged ``Screens.swift`` into ``<state>/screens-window/`` (again only when the source
changed) and started on its own, so it outlives the terminal. It reads the pictures ``link/livefiles.py`` writes and
sends nothing to a console. Beside it ``start`` runs one feed process per console (``screenswindow/feed.py``) that keeps
the console's stream on while the window is open: every enabled console, or only the one that is named. ``stop`` ends every copy of both.
"""

from __future__ import annotations

import hashlib
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from threeds_mcp import consoles
from threeds_mcp.config import ONE_CONSOLE_ID, state_dir

XCRUN, PS = "/usr/bin/xcrun", "/bin/ps"
COMPILE_TIMEOUT_S = 180.0
NOT_MACOS = "the screens window is for macOS only"
NO_BUILD = "the screens window could not be built (xcode-select --install gives the Swift compiler)"
OPEN_ALREADY = "the screens window is already open"
OPENED = "the screens window is open (close it, or: 3ds-mcp screens stop)"
LIVE = "live view of {id} is on: it reconnects by itself and steps aside while a tool needs the console"
NO_LIVE = "no live view of {id}: it is not set up and enabled (see 3ds-mcp doctor); the window only shows other streams"
CLOSED = "the screens window is closed"
NOT_OPEN = "the screens window was not open"


def source_file() -> Path:
    """The packaged Swift source."""
    return Path(__file__).with_name("Screens.swift")


def app_exe() -> Path:
    """The built program."""
    return state_dir() / "screens-window" / "3ds-mcp-screens"


@dataclass(frozen=True)
class Parts:
    """Every effect of the command; the defaults are the real ones."""

    run: Callable[..., subprocess.CompletedProcess] = field(default_factory=lambda: subprocess.run)
    popen: Callable[..., object] = field(default_factory=lambda: subprocess.Popen)
    kill: Callable[[int, int], None] = field(default_factory=lambda: os.kill)
    system: str = field(default_factory=lambda: sys.platform)
    out: TextIO = field(default_factory=lambda: sys.stdout)


def running(parts: Parts) -> list[int]:
    """The process numbers of the copies whose program path is exactly the built one. Raises ``OSError`` or
    ``subprocess.SubprocessError`` when ``ps`` fails."""
    table = parts.run([PS, "-axo", "pid=,comm="], capture_output=True, check=True, timeout=30.0,
                      env={**os.environ, "LC_ALL": "en_US.UTF-8"}).stdout.decode("utf-8", "replace")  # fmt: skip
    wanted = os.path.realpath(app_exe())
    found = []
    for line in table.splitlines():
        fields = line.split(maxsplit=1)  # the path may hold spaces
        if len(fields) == 2 and fields[0].isdigit() and os.path.isabs(fields[1]) and os.path.realpath(fields[1].rstrip()) == wanted:
            found.append(int(fields[0]))
    return found


def feeds(parts: Parts) -> dict[int, str]:
    """The feed processes that run, as process number -> console id. Raises like ``running``."""
    table = parts.run([PS, "-axo", "pid=,command="], capture_output=True, check=True, timeout=30.0,
                      env={**os.environ, "LC_ALL": "en_US.UTF-8"}).stdout.decode("utf-8", "replace")  # fmt: skip
    found = {}
    for line in table.splitlines():
        match = re.fullmatch(r"\s*(\d+) .* -m threeds_mcp screens feed --console (\S+)\s*", line)
        if match and int(match[1]) != os.getpid():
            found[int(match[1])] = match[2]
    return found


def start_feed(parts: Parts, console_id: str) -> None:
    """Start the feed of ``console_id`` on its own; its few lines (words and codes, never an address) go to a log beside
    the program. Raises ``OSError``."""
    folder = app_exe().parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / f"feed-{console_id}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        parts.popen([sys.executable, "-m", "threeds_mcp", "screens", "feed", "--console", console_id], cwd=str(state_dir()),
                    stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, start_new_session=True)  # fmt: skip
    finally:
        os.close(fd)


def build(parts: Parts) -> None:
    """Compile the program unless the built one is of this source. Raises ``OSError`` or ``subprocess.SubprocessError``."""
    exe = app_exe()
    stamp = exe.with_name("source.sha")
    sha = hashlib.sha256(source_file().read_bytes()).hexdigest()
    if exe.is_file() and stamp.is_file() and stamp.read_text(encoding="ascii") == sha:
        return
    exe.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = exe.with_name(exe.name + ".part")
    print("building the screens window", file=parts.out, flush=True)
    parts.run([XCRUN, "swiftc", "-swift-version", "6", "-warnings-as-errors", "-O", "-o", str(part), str(source_file())],
              check=True, timeout=COMPILE_TIMEOUT_S)  # fmt: skip
    os.replace(part, exe)
    stamp.write_text(sha, encoding="ascii")


def main(command: str = "start", parts: Parts | None = None, console_id: str | None = None) -> int:
    """``start``, ``stop`` or ``feed``; ``console_id`` None is every enabled console (for ``feed`` the first one). 0: done;
    1: not, and the printed line says why."""
    parts = Parts() if parts is None else parts

    def say(line: str) -> None:
        print(line, file=parts.out, flush=True)

    if parts.system != "darwin":
        say(NOT_MACOS)
        return 1
    if command == "feed":
        console_id = console_id or ONE_CONSOLE_ID
        if console_id not in consoles.audit().slots:  # a disabled or doubled console is never contacted
            say(NO_LIVE.format(id=console_id))
            return 1
        from threeds_mcp.screenswindow import feed  # late: the window commands need no link code

        return feed.run(console_id, lambda: bool(running(parts)))
    try:
        pids = running(parts)
        if command == "stop":
            for pid in [*pids, *feeds(parts)]:
                parts.kill(pid, signal.SIGTERM)
            say(CLOSED if pids else NOT_OPEN)
            return 0
        if pids:
            say(OPEN_ALREADY)
        else:
            build(parts)
            parts.popen([str(app_exe()), str(state_dir())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, start_new_session=True)  # fmt: skip
            say(OPENED)
        enabled = consoles.audit().slots
        fed = set(feeds(parts).values())
        for ident in [console_id] if console_id else list(enabled) or [ONE_CONSOLE_ID]:
            if ident not in enabled:  # a disabled or doubled console is never contacted
                say(NO_LIVE.format(id=ident))
                continue
            if ident not in fed:
                start_feed(parts, ident)
            say(LIVE.format(id=ident))
    except ProcessLookupError:
        say(CLOSED)  # it ended by itself between the look and the signal
    except (OSError, subprocess.SubprocessError) as exc:
        say(NO_BUILD if isinstance(exc, subprocess.SubprocessError) else f"the screens window failed (error {exc.errno})")
        return 1
    return 0
