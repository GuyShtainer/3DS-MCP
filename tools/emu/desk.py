"""The desk: one resident process that holds the guard and the server for emulated consoles, and plays the person.

    python tools/emu/desk.py start [--consoles e1,e2] [--config <json>] [--bridge <command>] [--show]
    python tools/emu/desk.py status
    python tools/emu/desk.py press e1 X [Y ...]
    python tools/emu/desk.py call e1 <tool> ['<json arguments>']
    python tools/emu/desk.py snapshot <file.png>
    python tools/emu/desk.py stop

Every answer is one JSON line that carries ``"emulated": "EMULATED"``: nothing here counts as a hardware result.
Run it with the project's Python (``.venv``). ``--root`` moves the folder the runs live in (tests).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import fcntl
import io
import json
import os
import queue
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.emu import shim  # noqa: E402 - after the path, so that the worktree's own code is what runs

# The emulator, the test app and the states are git-ignored: from a lane worktree they are those of the main checkout.
_MAIN = REPO.parents[2] if REPO.parent.parts[-2:] == (".claude", "worktrees") else REPO
EMU_OUT = _MAIN / "rosalina-mcp" / "out" / "emu"
DEFAULT_ROOT = REPO / "rosalina-mcp" / "out" / "emu" / "desk"
CLONE_PYTHON = EMU_OUT / "libazahar-py-1.13.0" / ".venv" / "bin" / "python"
DEFAULT_APP = EMU_OUT / "testapp-3dsmcp" / "0MCPTEST.3dsx"
DEFAULT_STATE = EMU_OUT / "states" / "booted"
DEFAULT_TITLE = "000400000F3DE700"  # recipes/testapp/app.toml
BRIDGE = REPO / "tools" / "emu" / "bridge.py"

SHARED_SIZE = 2_621_440  # EMU-PLAN 10, the shared file
SHARED_HEADER = struct.Struct("<4sIIIIIQQII")  # magic, version, sequence, heartbeat, state, model, title, frame, packets, right
STATE_RUNNING = 1
HEARTBEAT_STALE_S = 1.0

LEASE_MINUTES = 6
LEASE_RENEW_BELOW_S = 150.0
CONFIRM_HOLD_S = 0.45  # the guard ignores a y to a question shown less than 0.3 s
IDLE_END_S = 3600.0
SLOT_TIMEOUT_S = 20
READY_TIMEOUT_S = 90.0
LINK_TIMEOUT_S = 15.0
NO_PICTURE = "no picture from the emulator"
BYTES_PER_GB = 1024**3
MEMORY_PER_COPY = int(2.2 * BYTES_PER_GB)
MEMORY_SPARE = int(2.9 * BYTES_PER_GB)
MEMORY_WINDOW_S = 60.0  # how far back the memory rule looks
LOW_FRACTION, LOW_FOR_S = 0.10, 30.0  # end a copy when free memory stays this low for this long,
SWAP_FRACTION, SWAP_BYTES = 0.15, BYTES_PER_GB  # or this much was swapped out in the window while free memory is this low
MEMORY_RULE = "memory rule: "  # starts the reason of every copy the rule ends

START_TIMEOUT_S = 600.0  # the whole start: the builds and every copy's own limit
KEEP_RUNS = 20  # older run folders are deleted at a start
REFUSED_TOOLS = {"n3ds_emu_vs_hw": "its 'hardware' half would be the emulated console"}

# What the emulated program may reach: the bridge process (and what it starts) takes packets on loopback and no more.
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
BRIDGE_PROFILE = ('(version 1)(allow default)(deny network*)'
                  '(allow network-bind (local ip "localhost:*"))(allow network-inbound (local ip "localhost:*"))')


class DeskError(RuntimeError):
    """The desk refuses, or cannot do, what was asked; the text is for the person."""


def reply(ok: bool, **fields: Any) -> dict[str, Any]:
    """One answer of the desk."""
    return {"emulated": "EMULATED", "ok": ok, **fields}


# -- pure judgements ---------------------------------------------------------------


@dataclass(frozen=True)
class Shared:
    """The header of one console's shared file."""

    heartbeat: int
    state: int
    title: int
    frame: int
    packets: int


def read_shared(path: Path) -> Shared | None:
    """The header of ``path``, or None while it is not a shared file of layout 1."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(SHARED_HEADER.size)
        magic, version, _seq, heartbeat, state, _model, title, frame, packets, _right = SHARED_HEADER.unpack(raw)
    except (OSError, struct.error):
        return None
    return Shared(heartbeat, state, title, frame, packets) if magic == b"EMU1" and version == 1 else None


def refusal_to_confirm(shared: Shared | None, beat_age_s: float | None, title: int) -> str:
    """Why the desk may not say yes for a console now; empty when it may."""
    if shared is None or beat_age_s is None:
        return f"{NO_PICTURE} yet"
    if beat_age_s > HEARTBEAT_STALE_S:
        return f"{NO_PICTURE}: its heartbeat is {beat_age_s:.1f} s old"
    if shared.state != STATE_RUNNING:
        return f"the emulated console's state is {shared.state}, not running"
    if shared.title != title:
        return "the running title is not the configured one"
    return ""


def to_end(records: Iterable[dict[str, Any]], table: dict[int, str]) -> list[int]:
    """The process ids to end: recorded ones whose id AND start time still match a running process."""
    return [r["pid"] for r in records if table.get(r["pid"]) == r["started"]]


def consoles_named(value: object) -> set[str]:
    """Every console id named anywhere in a tool's arguments (keys ``console`` and ``consoles``)."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("console", "consoles"):
                found.update(str(x) for x in (item if isinstance(item, list) else [item]) if x is not None)
            found |= consoles_named(item)
    elif isinstance(value, list):
        for item in value:
            found |= consoles_named(item)
    return found


def process_table() -> dict[int, str]:
    """Every process id with its start time, as ``ps`` words it."""
    out = subprocess.run(["/bin/ps", "-axo", "pid=,lstart="], capture_output=True, text=True, check=True, timeout=30,
                         env={"LC_ALL": "C"}).stdout  # fmt: skip
    rows = (line.split(maxsplit=1) for line in out.splitlines() if line.strip())
    return {int(row[0]): row[1].strip() for row in rows if len(row) == 2}


def free_bytes(memory_pressure_q: str) -> tuple[int, float]:
    """Free bytes and free fraction, from the text of ``memory_pressure -Q``."""
    total = re.search(r"system has (\d+)", memory_pressure_q)
    percent = re.search(r"free percentage:\s*(\d+)%", memory_pressure_q)
    if not total or not percent:
        raise DeskError("memory_pressure -Q gave no figures")
    fraction = int(percent[1]) / 100
    return int(int(total[1]) * fraction), fraction


def swapout_bytes(vm_stat: str) -> int:
    """Bytes swapped out since the Mac started, from the text of ``vm_stat``."""
    page = re.search(r"page size of (\d+) bytes", vm_stat)
    swaps = re.search(r"Swapouts:\s+(\d+)", vm_stat)
    if not page or not swaps:
        raise DeskError("vm_stat gave no figures")
    return int(page[1]) * int(swaps[1])


@dataclass(frozen=True)
class Reading:
    """One look at the Mac's memory."""

    at: float  # seconds, any steady clock
    free: float  # free fraction
    swapped: int  # bytes swapped out since the Mac started


def memory_why(readings: Sequence[Reading]) -> str:
    """Why a copy must be ended, given the readings oldest first; empty when none must."""
    if not readings:
        return ""
    last = readings[-1]
    low_since = None
    for reading in reversed(readings):
        if reading.free >= LOW_FRACTION:
            break
        low_since = reading.at
    if low_since is not None and last.at - low_since >= LOW_FOR_S:
        return f"{MEMORY_RULE}free memory under {LOW_FRACTION * 100:.0f} % for {LOW_FOR_S:.0f} s"
    first = next(r for r in readings if r.at >= last.at - MEMORY_WINDOW_S)
    if last.free < SWAP_FRACTION and last.swapped - first.swapped > SWAP_BYTES:
        return (f"{MEMORY_RULE}over 1 GB swapped out in the last {MEMORY_WINDOW_S:.0f} s "
                f"with free memory under {SWAP_FRACTION * 100:.0f} %")
    return ""


def confirm_refusal(question: str, known: Sequence[str], reasons: dict[str, str]) -> str:
    """Why the desk says no to a question; empty when it may say yes.

    ``reasons`` holds, per console of the running desk call, what ``refusal_to_confirm`` found (empty: no call runs).
    """
    if question not in known:
        return "the desk does not answer this question"
    if not reasons:
        return "no desk call is running"
    return next((f"{console_id}: {why}" for console_id, why in sorted(reasons.items()) if why), "")


def _command_text(command: Sequence[str]) -> str:
    return subprocess.run(list(command), capture_output=True, text=True, check=True, timeout=30).stdout


def memory_shortfall(copies_left: int, free: int) -> int:
    """Bytes missing before the next copy may start (0 when it may)."""
    return max(0, copies_left * MEMORY_PER_COPY + MEMORY_SPARE - free)


def load_consoles(config: Path | None, ids: Sequence[str]) -> dict[str, dict[str, str]]:
    """The consoles of a run: from ``--config`` or one plain entry per id. Checked before anything starts.

    Raises:
        shim.RunFileError: an id outside e1-e3, an unknown key, or a host that is not loopback.
    """
    if config is None:
        consoles: dict[str, Any] = {console_id: {} for console_id in ids}
    else:
        try:
            consoles = dict(json.loads(config.read_text(encoding="utf-8"))["consoles"])
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise shim.RunFileError(f"unreadable config: {type(exc).__name__}: {exc}") from exc
    if not consoles:
        raise shim.RunFileError("a run needs at least one console")
    checked = {}
    for console_id, entry in consoles.items():
        if console_id not in shim.CONSOLE_IDS:
            raise shim.RunFileError(f"console id {console_id!r} is not one of {shim.CONSOLE_IDS}")
        if not isinstance(entry, dict) or set(entry) - {"host", "app", "state", "title"}:
            raise shim.RunFileError(f"console {console_id}: unknown keys (host, app, state, title are read)")
        entry = {"host": "127.0.0.1", "title": DEFAULT_TITLE, **entry}
        if not shim.is_loopback(entry["host"]):
            raise shim.RunFileError(f"console {console_id}: its host is not on this Mac")
        int(entry["title"], 16)
        checked[console_id] = entry
    return checked


def write_json(path: Path, data: object) -> None:
    """Replace ``path`` with ``data`` as JSON, in one step."""
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    os.replace(part, path)


# -- the resident desk -------------------------------------------------------------


@dataclass
class Child:
    """A process the desk started, and the write end of the pipe whose closing ends it."""

    process: subprocess.Popen[str]
    pipe: int
    lines: queue.Queue[str | None] = field(default_factory=queue.Queue)

    def line(self, prefix: str, timeout_s: float) -> str:
        """The first output line that starts with ``prefix``."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                got = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise DeskError(f"no '{prefix}' within {timeout_s:.0f} s") from None
            if got is None:
                raise DeskError(f"it ended before '{prefix}' (exit code {self.process.wait()})")
            if got.startswith(prefix):
                return got


class Desk:
    """The resident process: guard, server, person and the emulated consoles' processes."""

    def __init__(self, run_dir: Path, root: Path) -> None:
        self.run_dir, self.root = run_dir, root
        self.data: dict[str, Any] = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.run = shim.load_run(run_dir / "run.json")
        self.consoles: dict[str, dict[str, str]] = self.data["desk"]["consoles"]
        self.ids = list(self.consoles)
        self.work = run_dir / "work"
        self.children: dict[str, Child] = {}
        self.beats: dict[str, tuple[int, float]] = {}  # console -> (heartbeat, when it last changed)
        self.in_flight: set[str] = set()
        self.answers: list[dict[str, str]] = []
        self.notes: list[str] = []
        self.ended: dict[str, str] = {}  # console -> the note that its bridge is gone
        self.ready_fd: int | None = None
        self.last_call = time.monotonic()
        self.calls = 0
        self.context_needed = True
        self.ending = asyncio.Event()
        self.call_lock = asyncio.Lock()
        self.person_lock = asyncio.Lock()
        self.engine: Any = None
        self.session: Any = None
        self.tools: dict[str, dict[str, Any]] = {}

    # -- processes ---------------------------------------------------------------
    def record(self, name: str, pid: int) -> None:
        """Note a started process (id and start time) in the run file, so that ``stop`` can end it."""
        started = process_table().get(pid)
        if started is not None:
            self.data.setdefault("processes", []).append({"name": name, "pid": pid, "started": started})
            write_json(self.run_dir / "run.json", self.data)

    def spawn(self, name: str, command: list[str], env: dict[str, str] | None = None, alive_option: bool = False) -> Child:
        """Start ``command`` with a pipe that closes when the desk ends; its output goes to ``<name>.log``.

        With ``alive_option`` the command watches the pipe itself (``--alive-fd``), else the shim's tether does.
        """
        read_end, write_end = os.pipe()
        full = [*command, "--alive-fd", str(read_end)] if alive_option else [
            sys.executable, str(REPO / "tools" / "emu" / "shim.py"), "tether", str(read_end), "--", *command]
        log = (self.run_dir / f"{name}.log").open("a", encoding="utf-8")
        process = subprocess.Popen(full, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, text=True,
                                   errors="replace", pass_fds=(read_end,), env=env, start_new_session=True)  # fmt: skip
        os.close(read_end)
        child = self.children[name] = Child(process, write_end)

        def drain() -> None:
            with log:
                for line in process.stdout or ():
                    log.write(line)
                    log.flush()
                    child.lines.put(line.rstrip("\n"))
            child.lines.put(None)

        threading.Thread(target=drain, daemon=True, name=f"drain-{name}").start()
        self.record(name, process.pid)
        if not alive_option:
            self.record(f"{name}-child", int(child.line("child ", 20).split()[1]))
        return child

    def log_tail(self, name: str) -> str:
        """The last lines of a child's log, for an error text."""
        try:
            return "\n".join((self.run_dir / f"{name}.log").read_text(encoding="utf-8", errors="replace").splitlines()[-6:])
        except OSError:
            return ""

    # -- the emulated consoles ---------------------------------------------------
    def build_fake(self) -> Path:
        """The fake console, built once under the desk's root (make does nothing when it is current)."""
        build = self.root / "build"
        subprocess.run(["make", "-C", str(REPO / "rosalina-mcp" / "host"), f"BUILD={build}", f"{build}/fakeconsole"],
                       check=True, capture_output=True, timeout=300)  # fmt: skip
        return build / "fakeconsole"

    def write_files(self, keys: dict[str, bytes]) -> None:
        """Each console's product files in the run's own config and state folders."""
        from threeds_mcp import config

        calibration = "# EMULATED console: every value at the product default, no flag cleared.\n"
        # The product always makes a slot "n1" and takes the tool list from it, so n1 gets files too. Its ports are
        # closed ones and the desk never names it.
        for console_id in ("n1", *self.ids):
            with config.using_console(console_id):
                config.write_console_config(config.ConsoleConfig("127.0.0.1", "L+Y"))
                folder = config.console_state_dir(console_id)
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                (folder / "calibration.toml").write_text(calibration, encoding="utf-8")
                if console_id != "n1":
                    config.store_rosalina_key(keys[console_id], console_id)

    def start_console(self, console_id: str, fake: Path, key: bytes, bridge: list[str]) -> None:
        """The fake console and the bridge (or its stand-in) of one console."""
        entry = self.consoles[console_id]
        shared = self.work / f"{console_id}.screen"
        with shared.open("wb") as handle:
            handle.truncate(SHARED_SIZE)
        command = [str(fake), "--port", "0", "--key-hex", key.hex(), "--idle-s", "1000000", "--arm", "--arm-hand", "1",
                   "--fmt", "2", "--stream", "--running-title", entry["title"]]  # fmt: skip
        if b"--screen-file" in fake.read_bytes():
            command += ["--screen-file", str(shared)]
        else:
            self.notes.append("this fakeconsole has no --screen-file: it shows its own test picture, not the bridge's")
        link = self.spawn(f"fake-{console_id}", command).line("port ", 20)
        self.data["consoles"][console_id]["ports"]["THREEDS_MCP_LINK_PORT"] = int(link.split()[1])
        self.run.ports[console_id]["THREEDS_MCP_LINK_PORT"] = int(link.split()[1])
        write_json(self.run_dir / "run.json", self.data)

        source = (["--state", entry["state"]] if "state" in entry else ["--app", entry["app"]] if "app" in entry else
                  ["--state", str(DEFAULT_STATE)] if DEFAULT_STATE.is_file() else ["--app", str(DEFAULT_APP)])
        other = ("LAZ_ROOT", "LAZ_HOST", "LAZ_CORE", "LAZ_MVK")  # they would swap the clone's own emulator for another
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("THREEDS_MCP_") and k not in other},
               "LAZ_SLOT_DIR": self.data["desk"]["slot_dir"], "LAZ_SLOT_TIMEOUT": str(SLOT_TIMEOUT_S),
               "TMPDIR": str(self.work), "PYTHONDONTWRITEBYTECODE": "1"}  # fmt: skip
        name = f"bridge-{console_id}"
        fence = [SANDBOX_EXEC, "-p", BRIDGE_PROFILE] if os.path.exists(SANDBOX_EXEC) else []
        if not fence and self.data["desk"]["memory_rule"]:  # the real bridge runs a program: never unfenced
            raise DeskError(f"no {SANDBOX_EXEC}: the emulated program's network cannot be closed")
        child = self.spawn(name, [*fence, *bridge, *source, "--shared", str(shared), "--udp-port",
                                  str(self.data["consoles"][console_id]["ports"]["THREEDS_MCP_IR_PORT"]),
                                  "--title", entry["title"]], env=env, alive_option=True)  # fmt: skip
        try:
            child.line("READY", READY_TIMEOUT_S)
        except DeskError as exc:
            raise DeskError(f"the bridge of {console_id}: {exc}\n{self.log_tail(name)}") from None
        self.wait_for_link(console_id, int(link.split()[1]), key)

    def wait_for_link(self, console_id: str, port: int, key: bytes) -> None:
        """Wait until the fake console holds a session: it closes every one until it has seen the heartbeat move."""
        from threeds_mcp.link.client import LinkClient, LinkError

        deadline = time.monotonic() + LINK_TIMEOUT_S
        while True:
            try:
                with LinkClient("127.0.0.1", port, key, connect_timeout=2.0, io_timeout=2.0) as client:
                    client.status_info()
                return
            except (LinkError, OSError) as exc:
                if time.monotonic() > deadline:
                    raise DeskError(f"{NO_PICTURE}: the fake console of {console_id} held no session within "
                                    f"{LINK_TIMEOUT_S:.0f} s ({type(exc).__name__})") from None
            time.sleep(0.2)

    def check_memory(self, copies_left: int) -> None:
        """Refuse to start a copy when the Mac lacks the memory for the copies still to start."""
        free, _fraction = free_bytes(_command_text(["/usr/bin/memory_pressure", "-Q"]))
        short = memory_shortfall(copies_left, free)
        if short:
            raise DeskError(f"not enough free memory for {copies_left} emulator(s): {short / BYTES_PER_GB:.1f} GB missing")

    async def watch_memory(self) -> None:
        """End the newest emulator when ``memory_why`` says so; a reading that fails is no reading."""
        readings: list[Reading] = []
        while True:
            await asyncio.sleep(5)
            try:
                _free, fraction = free_bytes(_command_text(["/usr/bin/memory_pressure", "-Q"]))
                swapped = swapout_bytes(_command_text(["/usr/bin/vm_stat"]))
            except (DeskError, OSError, subprocess.SubprocessError) as exc:
                print(time.strftime("%H:%M:%S"), f"no memory reading: {type(exc).__name__}", file=sys.stderr, flush=True)
                continue
            now = time.monotonic()
            readings = [r for r in readings if r.at >= now - MEMORY_WINDOW_S] + [Reading(now, fraction, swapped)]
            why = memory_why(readings)
            running = [i for i in self.ids if (c := self.children.get(f"bridge-{i}")) and c.process.poll() is None]
            if why and running:
                process = self.children[f"bridge-{running[-1]}"].process
                process.kill()
                process.wait(5)
                self.note_end(running[-1], why)
                readings = []  # the next copy goes only on new evidence

    def note_end(self, console_id: str, why: str) -> None:
        """Note that a console's bridge is gone, in ``status``, in its answers and in the run's desk.log."""
        name = f"bridge-{console_id}"
        self.ended[console_id] = f"ended {name} (exit code {self.children[name].process.returncode}): {why}"
        self.notes.append(self.ended[console_id])
        print(time.strftime("%H:%M:%S"), self.notes[-1], file=sys.stderr, flush=True)

    def note_ended(self) -> None:
        """Note every bridge that ended though the desk did not end it."""
        for console_id in self.ids:
            child = self.children.get(f"bridge-{console_id}")
            if child and console_id not in self.ended and child.process.poll() is not None:
                self.note_end(console_id, "nobody asked it to end")

    async def watch_beats(self) -> None:
        """Time every console's heartbeat on the desk's own clock."""
        while True:
            for console_id in self.ids:
                shared = read_shared(self.work / f"{console_id}.screen")
                if shared and shared.heartbeat != self.beats.get(console_id, (0, 0.0))[0]:
                    self.beats[console_id] = (shared.heartbeat, time.monotonic())
            await asyncio.sleep(0.1)

    def beat_age(self, console_id: str) -> float | None:
        beat = self.beats.get(console_id)
        return None if beat is None else time.monotonic() - beat[1]

    # -- the person ----------------------------------------------------------------
    async def type_keys(self, keys: str, give_way: bool = False) -> None:
        """Type at the guard as a person does: each question is drawn and left on screen before the key.

        With ``give_way`` the typing stops when a tool's question is being asked: a key meant for something else
        must not answer it. (While the typed prompt is open the guard asks none.)
        """
        from threeds_mcp.guard import format_screen

        for key in keys:
            format_screen(self.engine, self.handler)
            await asyncio.sleep(CONFIRM_HOLD_S)
            if give_way and self.handler.active_confirm() is not None:
                return
            self.handler.handle(key)

    async def keep_lease(self) -> None:
        """Renew the lease while the desk runs (a latch is never cleared: only a person at a console may)."""
        while True:
            async with self.person_lock:
                left = self.engine.lease_remaining()
                if left is None or left < LEASE_RENEW_BELOW_S:
                    await self.type_keys(f"g{LEASE_MINUTES}\r", give_way=True)
            await asyncio.sleep(5)

    async def answer_confirms(self) -> None:
        """Answer the guard's two questions for the emulated consoles, after looking; anything else gets no."""
        from threeds_mcp.screens.closedcheck import CLOSED_QUESTION
        from threeds_mcp.screens.service import TEST_APP_QUESTION

        def why_not(question: str) -> str:
            reasons = {i: refusal_to_confirm(read_shared(self.work / f"{i}.screen"), self.beat_age(i),
                                             int(self.consoles[i]["title"], 16)) for i in self.in_flight}  # fmt: skip
            return confirm_refusal(question, (TEST_APP_QUESTION, CLOSED_QUESTION), reasons)

        while True:
            await asyncio.sleep(0.05)
            request = self.engine.active_confirm()
            if request is None:
                continue
            async with self.person_lock:
                from threeds_mcp.guard import format_screen

                if self.engine.active_confirm() is not request:
                    continue
                reason = why_not(request.question)
                if not reason:
                    format_screen(self.engine, self.handler)
                    await asyncio.sleep(CONFIRM_HOLD_S)
                    reason = why_not(request.question)  # look again: this is the moment of the answer
                if self.engine.active_confirm() is not request:
                    continue
                if reason:
                    self.engine.answer_confirm(request, False, f"EMULATED desk: {reason}")
                else:
                    self.handler.handle("y")
                self.answers.append({"question": request.question, "answer": "no" if reason else "yes", "why": reason})

    # -- calls ---------------------------------------------------------------------
    async def tool(self, console_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One tool call through the hook, the server and the guard, naming its console."""
        from threeds_mcp.fence import hook

        if console_id not in self.ids:
            raise DeskError(f"console {console_id!r} is not in this run ({', '.join(self.ids)})")
        if name not in self.tools:
            raise DeskError(f"the server has no tool {name!r}")
        if name in REFUSED_TOOLS:
            raise DeskError(f"the desk refuses {name}: {REFUSED_TOOLS[name]}")
        named = consoles_named(arguments)
        if named - set(self.ids) or ("console" in arguments and arguments["console"] != console_id):
            raise DeskError(f"the arguments name another console: {sorted(named)}")
        if "console" in self.tools[name]:
            arguments = {**arguments, "console": console_id}
        self.calls += 1
        use_id = f"emu-desk-{self.calls}-{secrets.token_hex(4)}"
        payload = {"session_id": "emu-desk", "hook_event_name": "PreToolUse", "tool_name": f"mcp__3ds-mcp__{name}",
                   "tool_input": {}, "tool_use_id": use_id}  # fmt: skip
        said = io.StringIO()
        if hook.run(io.BytesIO(json.dumps(payload).encode()), said) != 0:
            raise DeskError(f"the product's hook refused the call: {said.getvalue()[:300]}")
        self.answers = []
        self.in_flight = {console_id} | named
        try:
            result = await self.session.call_tool(name, arguments, meta={"claudecode/toolUseId": use_id})
        finally:
            self.in_flight = set()
        texts, pictures = [], []
        for number, block in enumerate(result.content):
            if block.type == "text":
                texts.append(block.text)
            elif block.type == "image":
                picture = self.run_dir / "pictures" / f"{self.calls:03d}-{number}-{console_id}.png"
                picture.parent.mkdir(exist_ok=True)
                picture.write_bytes(base64.b64decode(block.data))
                pictures.append(str(picture))
        answer = reply(not result.is_error, console=console_id, tool=name, text=texts, pictures=pictures,
                       confirms=self.answers)  # fmt: skip
        silent = refusal_to_confirm(read_shared(self.work / f"{console_id}.screen"), self.beat_age(console_id),
                                    int(self.consoles[console_id]["title"], 16))  # fmt: skip
        self.note_ended()
        if console_id in self.ended:
            answer["emulator"] = self.ended[console_id]  # whatever the answer says, nothing is behind it now
        elif result.is_error and silent.startswith(NO_PICTURE):
            answer["emulator"] = silent  # the console has not crashed: nothing is behind it
        # The record outlives the run's state folder: it names only what stays (the copies in pictures/).
        gone = re.compile(re.escape(str(self.run.state_dir)) + r"[^\s\"']*")
        kept = {**answer, "text": [gone.sub("<deleted with the run>", t) for t in texts]}
        with (self.run_dir / "record.jsonl").open("a", encoding="utf-8") as record:
            record.write(json.dumps({**kept, "arguments": arguments, "at": time.time()}) + "\n")
        return answer

    async def press(self, console_id: str, buttons: list[str]) -> dict[str, Any]:
        """``n3ds_press``, after telling the server which app is in front."""
        context = await self.tool(console_id, "n3ds_context", {"name": "test_app"})
        if not context["ok"]:
            return context
        answer = await self.tool(console_id, "n3ds_press", {"buttons": buttons})
        answer["confirms"] = context["confirms"] + answer["confirms"]
        return answer

    def status(self) -> dict[str, Any]:
        self.note_ended()
        table = process_table()
        consoles = {}
        for console_id in self.ids:
            shared = read_shared(self.work / f"{console_id}.screen")
            age = self.beat_age(console_id)
            consoles[console_id] = {} if shared is None else {
                "state": shared.state, "title": f"{shared.title:016X}", "frame": shared.frame,
                "packets": shared.packets, "beat_age_s": None if age is None else round(age, 2),
                "not_ready": refusal_to_confirm(shared, age, int(self.consoles[console_id]["title"], 16))}  # fmt: skip
        processes = [{**p, "alive": table.get(p["pid"]) == p["started"]} for p in self.data.get("processes", [])]
        left = self.engine.lease_remaining()
        return reply(True, run_dir=str(self.run_dir), pid=os.getpid(), consoles=consoles, processes=processes,
                     lease_s=None if left is None else round(left), notes=self.notes)  # fmt: skip

    # -- the window ------------------------------------------------------------------
    def window_program(self) -> Path:
        """Copy the screens window into this run's state folder; it is built once for all runs."""
        cache = self.root / "window"
        env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(cache)}
        subprocess.run([sys.executable, "-c", "from threeds_mcp.screenswindow import Parts, build; build(Parts())"],
                       cwd=REPO, env=env, check=True, capture_output=True, timeout=240)  # fmt: skip
        target = self.run.state_dir / "screens-window"
        target.mkdir(mode=0o700, exist_ok=True)
        for name in ("3ds-mcp-screens", "source.sha"):
            shutil.copy2(cache / "screens-window" / name, target / name)
        return target / "3ds-mcp-screens"

    def start_feeds(self) -> None:
        for console_id in self.ids:
            if f"feed-{console_id}" not in self.children:
                self.spawn(f"feed-{console_id}", [sys.executable, str(REPO / "tools" / "emu" / "shim.py"), "feed",
                                                  "--run", str(self.run_dir / "run.json"), "--console", console_id])  # fmt: skip

    async def snapshot(self, out: Path) -> dict[str, Any]:
        """One picture of the screens window, drawn to a file without showing it."""
        self.start_feeds()  # first: they need no compiler, the window does
        program = await asyncio.to_thread(self.window_program)
        pictures = [self.run.state_dir / "consoles" / i / "live" / f"{s}.jpg" for i in self.ids for s in ("top", "bottom")]
        deadline = time.monotonic() + 15
        while not all(p.is_file() and time.time() - p.stat().st_mtime < 2 for p in pictures):
            if time.monotonic() > deadline:
                raise DeskError(f"no live picture within 15 s\n{self.log_tail(f'feed-{self.ids[0]}')}")
            await asyncio.sleep(0.2)
        done = await asyncio.to_thread(subprocess.run, [str(program), str(self.run.state_dir), "--snapshot", str(out)],
                                       capture_output=True, text=True, timeout=60)  # fmt: skip
        return reply(done.returncode == 0, picture=str(out), lines=done.stdout.splitlines())

    # -- life ------------------------------------------------------------------------
    async def request(self, data: dict[str, Any]) -> dict[str, Any]:
        command = data.get("command")
        if command == "status":
            return self.status()
        if command == "stop":
            self.ending.set()
            return reply(True, stopping=True)
        async with self.call_lock:
            self.last_call = time.monotonic()
            try:
                if command == "press":
                    return await self.press(data["console"], data["buttons"])
                if command == "call":
                    return await self.tool(data["console"], data["tool"], data["arguments"])
                if command == "snapshot":
                    return await self.snapshot(Path(data["out"]))
                raise DeskError(f"unknown command {command!r}")
            finally:
                self.last_call = time.monotonic()

    async def client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            answer = await self.request(json.loads(await reader.readline()))
        except Exception as exc:  # noqa: BLE001 - the caller gets every failure as its one answer line
            answer = reply(False, error=f"{type(exc).__name__}: {exc}")
        with contextlib.suppress(OSError):
            writer.write(json.dumps(answer).encode() + b"\n")
            await writer.drain()
            writer.close()

    def tell(self, answer: dict[str, Any]) -> None:
        """Give the waiting ``start`` its one line, once; after that the number may belong to another file."""
        fd, self.ready_fd = self.ready_fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.write(fd, (json.dumps(answer) + "\n").encode())
                os.close(fd)

    async def serve(self, show: bool) -> None:
        """Start everything, say ready, answer until ``stop``, a signal or an hour without use."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        from threeds_mcp import config
        from threeds_mcp.guard import GuardEngine, GuardServer, KeyHandler, make_udp_sender

        self.work.mkdir(mode=0o700)
        keys = {console_id: secrets.token_bytes(32) for console_id in self.ids}
        self.write_files(keys)
        fake = self.build_fake()
        bridge = self.data["desk"]["bridge"]
        for number, console_id in enumerate(self.ids):
            if self.data["desk"]["memory_rule"]:
                self.check_memory(len(self.ids) - number)
            self.start_console(console_id, fake, keys[console_id], bridge)

        senders = {i: make_udp_sender(self.consoles[i]["host"], self.run.ports[i]["THREEDS_MCP_IR_PORT"]) for i in self.ids}
        first = self.ids[0]
        self.engine = GuardEngine(senders[first][0], host="127.0.0.1", console_id=first,
                                  state=config.console_state_dir(first))  # fmt: skip
        for console_id in self.ids[1:]:
            self.engine.add_console(console_id, senders[console_id][0], "127.0.0.1", config.console_state_dir(console_id))
        self.handler = KeyHandler(self.engine)
        guard_server = GuardServer(self.engine, self.run.guard_socket)
        guard_server.start()
        stop_ticking = threading.Event()

        def tick() -> None:
            while not stop_ticking.wait(1 / 60):
                self.engine.tick()

        ticker = threading.Thread(target=tick, daemon=True, name="guard-ticker")
        ticker.start()
        params = StdioServerParameters(command=sys.executable, env=dict(os.environ),
                                       args=[str(REPO / "tools" / "emu" / "shim.py"), "server", "--run",
                                             str(self.run_dir / "run.json")])  # fmt: skip
        tasks: list[asyncio.Task[None]] = []
        control = None
        try:
            with (self.run_dir / "server.log").open("w", encoding="utf-8") as server_log:
                async with stdio_client(params, errlog=server_log) as (read, write), ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), 60)
                    self.session = session
                    self.tools = {t.name: t.input_schema.get("properties", {}) for t in (await session.list_tools()).tools}
                    if "n3ds_press" not in self.tools:
                        raise DeskError(f"the server offers no n3ds_press\n{self.log_tail('server')}")
                    for _ in range(200):
                        if self.engine.latest_unbound():
                            break
                        await asyncio.sleep(0.05)
                    await self.type_keys(f"g{LEASE_MINUTES}\r")
                    bound = self.engine.bound_client()
                    if bound is None:
                        raise DeskError(f"the guard bound no server: {self.handler.message}")
                    self.record("server", bound.pid)
                    tasks = [asyncio.create_task(job) for job in
                             (self.watch_beats(), self.keep_lease(), self.answer_confirms())]  # fmt: skip
                    if self.data["desk"]["memory_rule"]:
                        tasks.append(asyncio.create_task(self.watch_memory()))
                    if show:
                        self.start_feeds()
                        program = await asyncio.to_thread(self.window_program)
                        self.spawn("window", [str(program), str(self.run.state_dir)])
                    control = await asyncio.start_unix_server(self.client, path=str(self.run.socket_dir / "desk.sock"))
                    self.tell(reply(True, pid=os.getpid(), run_dir=str(self.run_dir), consoles=self.ids, notes=self.notes))
                    while not self.ending.is_set():
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self.ending.wait(), 1)
                        self.note_ended()
                        for task in tasks:  # none of them ever finishes: one that did has failed
                            if task.done():
                                task.result()
                                raise DeskError(f"a background job of the desk stopped: {task.get_coro().__name__}")
                        window = self.children.get("window")
                        if (time.monotonic() - self.last_call > IDLE_END_S and not self.call_lock.locked()
                                and (window is None or window.process.poll() is not None)):  # fmt: skip
                            self.ending.set()
                    async with self.call_lock:
                        pass  # a running call finishes first
        finally:
            for task in tasks:
                task.cancel()
            if control is not None:
                control.close()
            stop_ticking.set()
            ticker.join(2)
            guard_server.close()
            for _send, udp in senders.values():
                udp.close()

    def end_children(self) -> None:
        """Close every child's pipe, then kill what is still there."""
        for child in self.children.values():
            with contextlib.suppress(OSError):
                os.close(child.pipe)
        deadline = time.monotonic() + 3
        for child in self.children.values():
            try:
                child.process.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.process.kill()
                child.process.wait(5)


def clean(run_dir: Path, socket_dir: Path, root: Path) -> None:
    """Delete what a run leaves that nobody needs: keys, state, emulator work folders and the socket folder."""
    for name in ("config", "state", "home", "work"):
        shutil.rmtree(run_dir / name, ignore_errors=True)
    if socket_dir.name.startswith("emu-"):
        shutil.rmtree(socket_dir, ignore_errors=True)
    pointer = root / "current.json"
    with contextlib.suppress(OSError, ValueError, KeyError):
        if json.loads(pointer.read_text(encoding="utf-8"))["run_dir"] == str(run_dir):
            pointer.unlink()


def resident(run_dir: Path, root: Path, ready_fd: int, show: bool) -> int:
    """The resident process: put itself on the run (its own folders and the fence), serve, clean up."""
    try:
        desk = Desk(run_dir, root)
        shim.enter(desk.run)
    except shim.RunFileError as exc:
        os.write(ready_fd, (json.dumps(reply(False, error=str(exc))) + "\n").encode())
        return shim.EXIT_RUN_FILE
    desk.ready_fd = ready_fd

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(number, desk.ending.set)
        await desk.serve(show)

    try:
        asyncio.run(main())
    except BaseException as exc:  # noqa: B036 - whatever ended it, the caller is told and the children end
        error = exc.exceptions[0] if isinstance(exc, BaseExceptionGroup) else exc
        desk.tell(reply(False, error=f"{type(error).__name__}: {error}"))
        raise
    finally:
        desk.end_children()
        clean(run_dir, desk.run.socket_dir, root)
    return 0


# -- the command line --------------------------------------------------------------


def _current(root: Path) -> dict[str, Any] | None:
    try:
        return json.loads((root / "current.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ask(root: Path, request: dict[str, Any], timeout_s: float = 300.0) -> dict[str, Any]:
    """Send one request to the resident desk and return its answer."""
    current = _current(root)
    if current is None:
        raise DeskError("no desk is running (desk.py start)")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        try:
            sock.connect(str(Path(current["socket_dir"]) / "desk.sock"))
            sock.sendall(json.dumps(request).encode() + b"\n")
            line = sock.makefile("rb").readline()
        except OSError as exc:
            raise DeskError(f"the desk does not answer ({type(exc).__name__}); desk.py stop cleans up") from None
    if not line:
        raise DeskError("the desk ended without an answer")
    return json.loads(line)


def start(root: Path, consoles: dict[str, dict[str, str]], bridge: str | None, show: bool) -> dict[str, Any]:
    """Make a run folder and its run file, start the resident desk and wait until it is ready."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / "start.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DeskError("a desk is already starting here") from None
        return _start_alone(root, consoles, bridge, show)


def prune_runs(root: Path) -> None:
    """Delete all but the newest run folders (their names start with the time)."""
    runs = sorted(p for p in root.iterdir() if p.is_dir() and re.match(r"\d{8}-\d{6}-", p.name))
    for old in runs[: -(KEEP_RUNS - 1)]:
        shutil.rmtree(old, ignore_errors=True)


def _start_alone(root: Path, consoles: dict[str, dict[str, str]], bridge: str | None, show: bool) -> dict[str, Any]:
    current = _current(root)
    if current is not None and to_end([current], process_table()):
        raise DeskError("a desk is already running (desk.py stop)")
    if current is not None:
        stop(root)
    prune_runs(root)
    run_dir = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=root))
    socket_dir = Path(tempfile.mkdtemp(prefix="emu-", dir="/tmp"))
    ports = {}
    holders = []
    for console_id in consoles:
        holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.bind(("127.0.0.1", 0))
        holders.append(holder)
        ports[console_id] = {"THREEDS_MCP_IR_PORT": holder.getsockname()[1]}
    for holder in holders:
        holder.close()
    # The real shared slot folder of libazahar-py, worked out before HOME is replaced (review M4).
    slot_dir = os.environ.get("LAZ_SLOT_DIR") or str(Path.home() / "Library" / "Caches" / "libazahar-py" / "slots")
    command = shlex.split(bridge) if bridge else [str(CLONE_PYTHON), str(BRIDGE)]
    write_json(run_dir / "run.json", {
        "emulated": "EMULATED", "run_dir": str(run_dir), "socket_dir": str(socket_dir),
        "consoles": {i: {"host": consoles[i]["host"], "ports": ports[i]} for i in consoles},
        "desk": {"consoles": consoles, "bridge": command, "slot_dir": slot_dir, "memory_rule": bridge is None},
    })  # fmt: skip
    try:
        shim.load_run(run_dir / "run.json")
    except shim.RunFileError:
        shutil.rmtree(socket_dir, ignore_errors=True)
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    for name in ("config", "state", "home"):
        (run_dir / name).mkdir(mode=0o700)
    read_end, write_end = os.pipe()
    with (run_dir / "desk.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--root", str(root), "resident", "--run-dir", str(run_dir),
             "--ready-fd", str(write_end), *(["--show"] if show else [])],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(write_end,), start_new_session=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})  # fmt: skip
    os.close(write_end)
    write_json(root / "current.json", {"run_dir": str(run_dir), "socket_dir": str(socket_dir), "pid": process.pid,
                                       "started": process_table().get(process.pid, "")})  # fmt: skip
    with os.fdopen(read_end, "r") as ready:
        said = bool(select.select([ready], [], [], START_TIMEOUT_S)[0])
        line = ready.readline() if said else ""
    if not said:
        answer = reply(False, error=f"the desk was not ready within {START_TIMEOUT_S:.0f} s")
    elif line:
        answer = json.loads(line)
        if answer["ok"]:
            return answer
    else:
        answer = reply(False, error="the desk ended while starting")
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(15 if said else 0)
    stop(root)
    return {**answer, "run_dir": str(run_dir), "log": str(run_dir / "desk.log")}


def stop(root: Path) -> dict[str, Any]:
    """Ask the desk to stop; then end what it recorded and still runs under the same id and start time."""
    current = _current(root)
    if current is None:
        return reply(True, ended=[], note="no desk is running")
    with contextlib.suppress(DeskError):
        if to_end([current], process_table()):
            ask(root, {"command": "stop"}, timeout_s=10)
            deadline = time.monotonic() + 20
            while to_end([current], process_table()) and time.monotonic() < deadline:
                time.sleep(0.1)
    run_dir = Path(current["run_dir"])
    records = [{"name": "desk", **current}]
    with contextlib.suppress(OSError, ValueError):
        records += json.loads((run_dir / "run.json").read_text(encoding="utf-8")).get("processes", [])
    ended = to_end(records, process_table())
    for pid in ended:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    clean(run_dir, Path(current["socket_dir"]), root)
    return reply(True, ended=ended)


def main(argv: Sequence[str] | None = None) -> int:
    """The command line; prints one JSON line."""
    parser = argparse.ArgumentParser(prog="desk", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    begin = commands.add_parser("start")
    begin.add_argument("--consoles", default="e1", help="comma separated, of e1,e2,e3")
    begin.add_argument("--config", type=Path, help='{"consoles": {"e1": {"app" or "state", "title"}}}')
    begin.add_argument("--bridge", help="command that takes the bridge's place (a stand-in)")
    begin.add_argument("--show", action="store_true", help="open the screens window")
    commands.add_parser("status")
    commands.add_parser("stop")
    press = commands.add_parser("press")
    press.add_argument("console")
    press.add_argument("buttons", nargs="+")
    call = commands.add_parser("call")
    call.add_argument("console")
    call.add_argument("tool")
    call.add_argument("arguments", nargs="?", default="{}")
    snap = commands.add_parser("snapshot")
    snap.add_argument("out", type=Path)
    inner = commands.add_parser("resident")
    inner.add_argument("--run-dir", type=Path, required=True)
    inner.add_argument("--ready-fd", type=int, required=True)
    inner.add_argument("--show", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "resident":
        return resident(args.run_dir, root, args.ready_fd, args.show)
    try:
        if args.command == "start":
            consoles = load_consoles(args.config, args.consoles.split(","))
            answer = start(root, consoles, args.bridge, args.show)
        elif args.command == "stop":
            answer = stop(root)
        elif args.command == "call":
            answer = ask(root, {"command": "call", "console": args.console, "tool": args.tool,
                                "arguments": json.loads(args.arguments)})  # fmt: skip
        elif args.command == "press":
            answer = ask(root, {"command": "press", "console": args.console, "buttons": args.buttons})
        elif args.command == "snapshot":
            answer = ask(root, {"command": "snapshot", "out": str(args.out.resolve())})
        else:
            answer = ask(root, {"command": "status"})
    except shim.RunFileError as exc:
        print(json.dumps(reply(False, error=str(exc))))
        return shim.EXIT_RUN_FILE
    except (DeskError, json.JSONDecodeError) as exc:
        print(json.dumps(reply(False, error=str(exc))))
        return 1
    print(json.dumps(answer))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
