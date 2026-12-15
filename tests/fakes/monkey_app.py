"""A fake test app for the B2 explore tests: a state machine fed by played inputs (X3a).

``MonkeyApp`` imitates the test app's kit commands (``testapp/core/kitcmd.c``): ZL and ZR held, L and R not both held, and exactly
one chord key newly pressed fires a trigger. Everything else is noise and changes nothing but the frame counter.

Triggers (``DEFAULT_TRIGGERS``; the first three are the real chords, the last two exist only here):

* ZL+ZR+A      a data abort in ``kit_crash_here`` (stop ``T0b``); the process stays listed, halted
* ZL+ZR+B      the probe hang: the frame counter freezes, two threads deadlock in ``kit_deadlock_a`` / ``kit_deadlock_b``
* ZL+ZR+Right  a user break in ``kit_break_here`` (svcBreak, r0 2)
* ZL+ZR+Start  a panic in ``kit_panic_here`` (svcBreak, r0 0; fake only)
* ZL+ZR+Select the process exits (``W00``; fake only)

Two switches: ``close_fails`` (a hung app does not close, as a deadlocked main thread may not, B1) and ``left`` (the app has been
left to HOME: link shots show ``HOME_PIXELS``). The fake binds to the socket stub with ``announce`` and to the input path with
``MonkeyGuard``. It imports nothing from ``threeds_mcp/explore/``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from tests.fakes.gdb import FakeRspStub, StubProcess
from tests.fakes.guard import FakeGuard
from threeds_mcp.script import Step
from threeds_mcp.screens.image import Pixels, decode_png, encode_png
from threeds_mcp.server.facade import PlayOutcome

FRAME_ADDRESS = 0x100000  # g_frame in the seeded test-app memory (tests/fakes/gdb.py)
FRAMES_PER_S = 60
SCREEN_W, SCREEN_H = 400, 240

# name -> (start, size): where each function the stops name lives (the fake's own table; the explore lanes symbolize against it).
FUNCTIONS: dict[str, tuple[int, int]] = {
    "kit_crash_here": (0x00117C00, 0x20),
    "kit_deadlock_a": (0x00117C40, 0x20),
    "kit_deadlock_b": (0x00117C80, 0x20),
    "kit_break_here": (0x00117D00, 0x10),
    "kit_panic_here": (0x00117D40, 0x10),
    "threadJoin": (0x00117E00, 0x40),
}
CRASH_PC = FUNCTIONS["kit_crash_here"][0] + 8
CHORD_KEYS = frozenset({"A", "B", "X", "Y", "UP", "DOWN", "LEFT", "RIGHT", "START", "SELECT"})
DEFAULT_TRIGGERS: Mapping[str, str] = {
    "A": "fault", "B": "hang", "RIGHT": "user_break", "START": "panic", "SELECT": "exit",
}  # fmt: skip

HOME_PIXELS = Pixels(
    SCREEN_W, SCREEN_H, bytes(v for y in range(SCREEN_H) for x in range(SCREEN_W) for v in (30, 60, 200 if (x // 20) % 2 else 160))
)  # what the HOME menu's top screen looks like to the template match: flat and unlike any app frame


def pixels_of_png(png: bytes) -> Pixels:
    """Decode a link shot."""
    return decode_png(png)


def chord_steps(chord: Sequence[str], *, ms: int = 100) -> list[Step]:
    """The steps that fire a chord: its ZL+ZR base, then the chord with its key added (the key is newly pressed)."""
    base = tuple(k for k in chord if k in ("ZL", "ZR"))
    return [Step(base, ms), Step(tuple(chord), ms)]


@dataclass(frozen=True)
class AppStop:
    """The stop a trigger leaves: ``kind`` is fault, panic or user_break; ``r0`` is the svcBreak reason (None for a fault)."""

    kind: str
    signal: int
    pc: int
    r0: int | None
    function: str


def _word(value: int) -> str:
    return value.to_bytes(4, "little").hex()  # the fakes' convention (``FakeRspStub.push_fault``)


class MonkeyApp:
    """The fake app. ``state`` is running, fault, panic, user_break, hung, exited or closed."""

    def __init__(self, *, triggers: Mapping[str, str] | None = None, name: str = "0MCPTEST", pid: int = 77) -> None:
        self.triggers = dict(DEFAULT_TRIGGERS if triggers is None else triggers)
        self.name = name
        self.pid = pid
        self.state = "running"
        self.stop: AppStop | None = None
        self.close_fails = False
        self.left = False
        self.inputs_seen = 0
        self.inputs_after_stop = 0
        self._held: frozenset[str] = frozenset()
        self._frames = 0
        self._ms = 0  # running time only: a hung app's counter stops with it
        self._announced = False

    # ---- time and input --------------------------------------------------------------------------
    @property
    def frame(self) -> int:
        """The frame counter; frozen once the app hangs or stops."""
        return self._frames

    def tick(self, ms: int) -> None:
        """Let ``ms`` of console time pass: a running app counts frames, any other state does not."""
        if self.state != "running":
            return
        self._ms += ms
        self._frames = self._ms * FRAMES_PER_S // 1000

    def feed(self, step: Step) -> None:
        """Play one step: it counts as input; its time passes; a chord fires its trigger."""
        self.inputs_seen += 1
        if self.state != "running":
            self.inputs_after_stop += 1
            return
        held = frozenset(step.buttons)
        down = held - self._held
        self._held = held
        self.tick(step.ms)
        if not {"ZL", "ZR"} <= held or {"L", "R"} <= held:
            return
        keys = down & CHORD_KEYS
        if len(keys) != 1:  # none, or two at once: ambiguous, nothing
            return
        trigger = self.triggers.get(next(iter(keys)))
        if trigger is not None:
            self._fire(trigger)

    def _fire(self, trigger: str) -> None:
        if trigger == "fault":
            self.state, self.stop = "fault", AppStop("fault", 0x0B, CRASH_PC, None, "kit_crash_here")
        elif trigger in ("panic", "user_break"):
            function = "kit_panic_here" if trigger == "panic" else "kit_break_here"
            self.state = trigger
            self.stop = AppStop(trigger, 0x02, FUNCTIONS[function][0] + 4, 0 if trigger == "panic" else 2, function)
        elif trigger == "hang":
            self.state = "hung"
        elif trigger == "exit":
            self.state = "exited"
        else:
            raise ValueError(f"unknown trigger {trigger!r}")

    # ---- what the console side sees --------------------------------------------------------------
    def processes(self) -> list[StubProcess]:
        """The process list: the app is listed until it exits or is closed (a fault or a hang leaves it listed)."""
        return [] if self.state in ("exited", "closed") else [StubProcess(self.pid, self.name)]

    def close(self) -> bool:
        """APP_CLOSE: True when the app is gone after it. A hung app refuses while ``close_fails`` is set."""
        if self.state == "hung" and self.close_fails:
            return False
        if self.state != "exited":
            self.state = "closed"
        return True

    def frame_word(self) -> bytes:
        """The frame counter as the probe reads it (``g_frame``, little endian)."""
        return self._frames.to_bytes(4, "little")

    def thread_rows(self) -> list[tuple[str, int]]:
        """A hung app's threads as (function, pc): the two deadlocked ones and the main thread waiting in ``threadJoin``."""
        if self.state != "hung":
            return []
        return [(name, FUNCTIONS[name][0] + 4) for name in ("kit_deadlock_a", "kit_deadlock_b", "threadJoin")]

    def stop_reply(self, pid: int | None = None) -> bytes:
        """The RSP stop reply Luma pushes for the app's stop: ``T`` with registers for a fault or svcBreak, ``W00`` for an exit."""
        pid = self.pid if pid is None else pid
        if self.state == "exited":
            return b"W00"
        if self.stop is None:
            raise ValueError(f"the app has no stop (state {self.state})")
        stop = self.stop
        regs = f"0:{_word(stop.r0 or 0)};" + "".join(f"{i:x}:{_word(0)};" for i in range(1, 13))
        regs += f"d:{_word(0x200000)};e:{_word(0)};f:{_word(stop.pc)};19:{_word(0x60000010)};"
        return f"T{stop.signal:02x}thread:p{pid:x}.{pid:x};core:0;{regs}".encode()

    def link_pixels(self) -> Pixels:
        """A link shot of the top screen: HOME when the app was left, else a picture that changes with every frame."""
        if self.left:
            return HOME_PIXELS
        f = self._frames
        data = bytes(v for y in range(SCREEN_H) for x in range(SCREEN_W) for v in ((x + f * 3) % 256, (y * 2 + f) % 256, (f * 7) % 256))
        return Pixels(SCREEN_W, SCREEN_H, data)

    def link_shot_png(self) -> bytes:
        """``link_pixels`` as the PNG a link shot returns."""
        return encode_png(self.link_pixels())

    # ---- the socket stub -------------------------------------------------------------------------
    async def announce(self, stub: FakeRspStub) -> None:
        """Make the stub tell what the app does now: the frame word, the process list, a hang's threads, and (once) the stop push."""
        stub.memory[FRAME_ADDRESS] = self.frame_word()
        stub.processes[:] = [p for p in stub.processes if p.pid != self.pid or self.processes()]
        if self.state == "hung":
            stub.set_threads(self.pid, [pc for _, pc in self.thread_rows()])
        if self.state in ("fault", "panic", "user_break", "exited") and not self._announced:
            self._announced = True
            await stub.push_stop(self.stop_reply())


class MonkeyGuard(FakeGuard):
    """The fake input sink: a ``FakeGuard`` whose accepted plays are fed to the app step by step. A refused play never reaches it."""

    def __init__(self, app: MonkeyApp, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.app = app

    async def play(self, script: Sequence[Step]) -> PlayOutcome:
        outcome = await super().play(script)
        if outcome.ok:
            for step in script:
                self.app.feed(step)
        return outcome
