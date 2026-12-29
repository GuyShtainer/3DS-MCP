"""The bridge of one emulated console (EMU-PLAN section 4): one program in libazahar-py, paced to 60 frames a second.

Each tick it takes the waiting button packets from a loopback UDP port, runs one frame, writes both screens into the
shared picture file and raises the heartbeat. Run it with the Python of libazahar-py's environment::

    python tools/emu/bridge.py (--app FILE | --state FILE) --shared PATH --udp-port N --title HEX --alive-fd N

It prints ``READY`` after the first picture and ends when the pipe behind ``--alive-fd`` closes. The emulator's working
folder is ``<shared>.work``; whoever made the run folder removes it. It imports nothing of ``threeds_mcp``.
"""

from __future__ import annotations

import argparse
import json
import mmap
import os
import signal
import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # started as a file
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.emu import layout, packets

TICK_S = 1 / 60
SLOT_WAIT_S = 20  # EMU-PLAN 2: the longest wait for one of the Mac-wide emulator places
EXIT_GRACE_S = 2.5  # after the pipe closed: a hung boot or frame must not keep the place and the memory
CLOSE_TIMEOUT_S = 2.0
PENDING_MAX = 64


class SharedPicture:
    """The writer's side of the shared picture file. Single fields are written as one aligned store."""

    def __init__(self, path: Path, *, title: int, model: int = layout.MODEL_NEW) -> None:
        """Zero ``path`` and write the header of a console that has no picture yet. A file already there is kept and
        never cut short, because the reader maps it once."""
        with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as handle:
            handle.truncate(layout.FILE_BYTES)
            self._map = mmap.mmap(handle.fileno(), layout.FILE_BYTES)
        self._map[:] = bytes(layout.FILE_BYTES)
        self._bytes = memoryview(self._map)
        self._u32 = self._bytes.cast("I")
        self._u64 = self._bytes.cast("Q")
        self._barrier = threading.Lock()
        self._seq = 0
        self._bytes[layout.OFF_MAGIC : layout.OFF_MAGIC + 4] = layout.MAGIC
        self._u32[layout.OFF_VERSION // 4] = layout.VERSION
        self._u32[layout.OFF_MODEL // 4] = model
        self._u64[layout.OFF_TITLE // 8] = title

    def publish(self, top: Any, bottom: Any, *, frame: int) -> None:
        """Copy both screens (RGBA buffers, upright) into the buffer not shown, then show it."""
        seq = (self._seq + 1) & 0xFFFFFFFF
        start = layout.OFF_BUF1 if seq & 1 else layout.OFF_BUF0
        for offset, screen in ((layout.BUF_TOP, top), (layout.BUF_BOTTOM, bottom)):
            data = memoryview(screen).cast("B")
            self._bytes[start + offset : start + offset + len(data)] = data
        self._u64[layout.OFF_FRAME // 8] = frame
        with self._barrier:  # taken and released, so the picture is written before the number (EMU-PLAN 10)
            pass
        self._u32[layout.OFF_SEQ // 4] = self._seq = seq

    def beat(self) -> None:
        """Raise the heartbeat by one."""
        self._u32[layout.OFF_HEARTBEAT // 4] = (self._u32[layout.OFF_HEARTBEAT // 4] + 1) & 0xFFFFFFFF

    def set_state(self, state: int) -> None:
        self._u32[layout.OFF_STATE // 4] = state

    def set_title(self, title: int) -> None:
        self._u64[layout.OFF_TITLE // 8] = title

    def set_packets(self, count: int) -> None:
        self._u32[layout.OFF_PACKETS // 4] = count & 0xFFFFFFFF


def _edges(state: packets.Inputs) -> tuple[int, bool, bool, bool]:
    """What may not be lost between two frames: which buttons, whether touched, whether each stick is off centre."""
    return (state.buttons, state.touch is not None, state.circle != (0, 0), state.cstick != (0, 0))


class InputQueue:
    """The input states still to be played, one per frame, so a tap shorter than a frame does not vanish. States that
    differ only in where the stylus or a stick is collapse to the newest, so a swipe does not fall behind."""

    def __init__(self) -> None:
        self.packets = 0
        self.home_presses = 0  # counted and dropped until step 3
        self._home = False
        self._pending: deque[packets.Inputs] = deque(maxlen=PENDING_MAX)
        self._current = packets.Inputs()

    def take(self, packet: bytes) -> None:
        """Queue one datagram; anything not PACKET_SIZE long is ignored."""
        if len(packet) != packets.PACKET_SIZE:
            return
        self.packets += 1
        state = packets.decode(packet)
        self.home_presses += state.home and not self._home
        self._home = state.home
        state = replace(state, home=False)
        if self._pending and _edges(self._pending[-1]) == _edges(state):
            self._pending[-1] = state
        elif state != (self._pending[-1] if self._pending else self._current):
            self._pending.append(state)

    def next_frame(self) -> packets.Inputs | None:
        """The state to set before the next frame, or None to keep the one held (silence keeps the last input)."""
        if not self._pending:
            return None
        self._current = self._pending.popleft()
        return self._current


def set_input(emu: Any, state: packets.Inputs) -> None:
    """Hold ``state`` on a libazahar ``Emulator``."""
    from libazahar import Circle, CStick, Touch  # only libazahar's environment has it

    emu.set_input(
        buttons=state.buttons,
        touch=Touch.up if state.touch is None else Touch(*state.touch),
        circle=Circle(*state.circle),
        cstick=CStick(*state.cstick),
    )


class Bridge:
    """One console: an emulator, the input socket (non-blocking) and the shared picture."""

    def __init__(self, emu: Any, sock: socket.socket, shared: SharedPicture, *, apply=set_input) -> None:
        self.emu, self.sock, self.shared, self.apply = emu, sock, shared, apply
        self.inputs = InputQueue()
        self.frame = 0
        self.running = True

    def tick(self) -> None:
        """Take the waiting packets, run one frame with the next input state, hand the picture over, beat."""
        while True:
            try:
                self.inputs.take(self.sock.recv(2048))
            except BlockingIOError:
                break
        self.shared.set_packets(self.inputs.packets)
        if self.running:
            self._run_frame()
        self.shared.beat()

    def _run_frame(self) -> None:
        state = self.inputs.next_frame()
        if state is not None:
            self.apply(self.emu, state)
        result = self.emu.run(1, exact_inputs=True)
        if result.stopped_by == "guest_exited":  # the library closed the emulator; the console has no program now
            self.running = False
            self.shared.set_title(0)
            self.shared.set_state(layout.STATE_ENDED)
            return
        self.frame += result.frames
        self.shared.publish(*self.emu.screens(), frame=self.frame)


def run_paced(bridge: Bridge, stop: threading.Event) -> dict[str, float]:
    """Tick at 60 Hz until ``stop``; a late tick starts at once. Returns the run's frame rate and work per tick."""
    work: deque[float] = deque(maxlen=36000)  # the last ten minutes
    ticks = late = 0
    began = deadline = time.perf_counter()
    while not stop.is_set():
        start = time.perf_counter()
        bridge.tick()
        now = time.perf_counter()
        work.append((now - start) * 1000)
        ticks += 1
        deadline += TICK_S
        if now > deadline:
            late, deadline = late + 1, now
        else:
            time.sleep(deadline - now)
    ordered = sorted(work) or [0.0]
    return {
        "ticks": ticks,
        "late_ticks": late,
        "fps": round(ticks / max(time.perf_counter() - began, 1e-9), 2),
        "work_ms_median": round(ordered[len(ordered) // 2], 2),
        "work_ms_p95": round(ordered[int(len(ordered) * 0.95)], 2),
        "packets": bridge.inputs.packets,
        "home_presses": bridge.inputs.home_presses,
    }


def watch_pipe(fd: int, stop: threading.Event) -> None:
    """Set ``stop`` when the pipe ``fd`` closes, and end the process if it has not ended EXIT_GRACE_S later."""

    def wait() -> None:
        while os.read(fd, 4096):
            pass
        stop.set()
        time.sleep(EXIT_GRACE_S)
        os._exit(1)  # the emulator's worker ends with its bridge

    threading.Thread(target=wait, daemon=True).start()


def app_of_state(state: Path) -> Path:
    """The program a saved state was made with, from the ``app=`` line of its ``.meta`` file."""
    meta = Path(f"{state}.meta")
    for line in meta.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key == "app":
            return Path(value)
    raise ValueError(f"{meta} names no app; pass --app")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="One emulated console: screens out to a file, buttons in over UDP.")
    parser.add_argument("--app", type=Path, help="the program to boot")
    parser.add_argument("--state", type=Path, help="a saved state to start from (its .meta names the program)")
    parser.add_argument("--shared", type=Path, required=True, help="the shared picture file, made anew")
    parser.add_argument("--udp-port", type=int, required=True, help="loopback port for input packets")
    parser.add_argument("--title", type=lambda text: int(text, 16), required=True, help="running title id, hex")
    parser.add_argument("--alive-fd", type=int, required=True, help="reading end of a pipe; end when it closes")
    args = parser.parse_args(argv)
    if args.app is None and args.state is None:
        parser.error("one of --app or --state is needed")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    stop = threading.Event()
    watch_pipe(args.alive_fd, stop)
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", args.udp_port))
        sock.setblocking(False)
        shared = SharedPicture(args.shared, title=args.title)

        from libazahar import Emulator  # only libazahar's environment has it

        os.environ["LAZ_SLOT_TIMEOUT"] = str(SLOT_WAIT_S)  # LAZ_SLOT_DIR, when set, is the desk's
        app = args.app or app_of_state(args.state)
        emu = Emulator(app, Path(f"{args.shared}.work"), state=args.state)
        try:
            bridge = Bridge(emu, sock, shared)
            set_input(emu, packets.Inputs())  # a saved state may hold a button
            bridge.tick()
            shared.set_state(layout.STATE_RUNNING if bridge.running else layout.STATE_ENDED)
            print("READY", flush=True)
            stats = run_paced(bridge, stop)
            print(json.dumps(stats), file=sys.stderr, flush=True)  # before close: a slow one must not lose them
        finally:
            emu.timeout = CLOSE_TIMEOUT_S
            emu.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
