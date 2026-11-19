"""Fake screens: scripted ``ShotResult``s, implementing ``ScreensFacade``."""

from __future__ import annotations

from collections import deque

from threeds_mcp.server.facade import ShotResult, Which

PNG_STUB = b"\x89PNG\r\n\x1a\nfake"


class FakeScreens:
    """Queue ``results`` to script outcomes; the default is an OK shot of the requested screens."""

    def __init__(self) -> None:
        self.results: deque[ShotResult] = deque()
        self.calls: list[tuple[Which, bool]] = []

    async def shot(self, session: object, which: Which, *, right_eye: bool = False) -> ShotResult:
        self.calls.append((which, right_eye))
        if self.results:
            return self.results.popleft()
        names = ("top", "bottom") if which == "both" else (which,)
        return ShotResult("ok", {name: PNG_STUB for name in names})


# ======================================================================================================
# Lane V: a Rosalina menu model on the virtual clock (imitates tests/probe/probe_fakes.FakeConsole), the
# guard/gdb/files fakes that feed it, and a rig that wires the real ``Screens`` into the real gate.
# ======================================================================================================
import hashlib  # noqa: E402
import math  # noqa: E402
import struct  # noqa: E402
from dataclasses import dataclass, field, replace  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import TYPE_CHECKING  # noqa: E402

import anyio  # noqa: E402

from tests.fakes.calibration import loaded  # noqa: E402
from tests.fakes.clock import FakeClock  # noqa: E402
from tests.fakes.files import SHOT_DIR, FakeFiles  # noqa: E402
from tests.fakes.gdb import FakeGdb  # noqa: E402
from tests.fakes.guard import FakeGuard  # noqa: E402
from threeds_mcp.screens import Screens, build_screen_specs  # noqa: E402
from threeds_mcp.screens.image import make_test_bmp  # noqa: E402
from threeds_mcp.screens.timing import EPOCH_1900_TO_1970_S, shot_name_stem  # noqa: E402
from threeds_mcp.server.app import assemble  # noqa: E402
from threeds_mcp.server.facade import ConsoleTime, PlayOutcome  # noqa: E402
from threeds_mcp.server.gate import ServerIdentity  # noqa: E402

if TYPE_CHECKING:  # tests.fakes.console imports this module: import it lazily at run time
    from tests.fakes.console import Rig

TICK_S = 1.0 / 60.0
CLEARED = 'cleared = "RESULTS.md 2026-10-25"'


@dataclass
class Interval:
    start: float
    end: float
    buttons: frozenset


class ModelClock(FakeClock):
    """A FakeClock whose console estimate follows virtual time (``offset_s`` = the console's time-zone + skew)."""

    def __init__(self, offset_s: float) -> None:
        super().__init__()
        self.offset_s = offset_s

    def console_time(self) -> ConsoleTime | None:
        if self.console_estimate is not None and self.console_estimate.source == "none":
            return None
        return ConsoleTime(self.wall() + self.offset_s, 0.0, "test")


class MenuConsole:
    """Rosalina's menu state machine, the test app's frame counter (frozen while the menu is open) and the shot files."""

    COMBO_POLL_S = 0.100

    def __init__(self, clock: FakeClock, *, combo=("L", "Y"), tz_offset_ms: int = 7_200_000, skew_ms: int = 137,
                 slider_up: bool = False, top_s: float = 0.30, bot_s: float = 0.10, write_s: float = 0.60) -> None:  # fmt: skip
        self.clock, self.combo = clock, frozenset(combo)
        self.offset_ms = tz_offset_ms + skew_ms
        self.top_s, self.bot_s, self.write_s = top_s, bot_s, write_s
        self.slider_up = slider_up
        self.state = "closed"
        self.b_closes = True
        self.app_in_front = True
        self.pauses: list[list[float | None]] = []
        self.shot_files: dict[str, tuple[float, bytes]] = {}
        self.pending: list[tuple[float, str]] = []
        self.write_end = 0.0
        self.menu_log: list[str] = []
        self.opened = 0
        self.top_img = make_test_bmp(40, 24, lambda x, y: (x * 6 % 256, y * 10 % 256, 90))
        self.bot_img = make_test_bmp(32, 24, lambda x, y: (200, x * 7 % 256, y))
        self.right_img = make_test_bmp(40, 24, lambda x, y: (255 - x * 6 % 256, 255 - y * 10 % 256, 20))  # not the left eye's picture

    def console_ms(self, mono: float) -> int:
        return int((self.clock.wall_at(mono) + EPOCH_1900_TO_1970_S) * 1000) + self.offset_ms

    def paused_total(self, until: float) -> float:
        return sum(min(end if end is not None else until, until) - start for start, end in self.pauses if start < until)

    def g_frame(self, at: float) -> int:
        if not self.app_in_front:
            return 0
        return int(60 * (at - self.paused_total(at))) & 0xFFFFFFFF

    def last_shot(self, at: float) -> tuple[int, str]:
        done = [stem for write_end, stem in self.pending if write_end + 0.6 <= at and self.state == "closed"]
        return len(done), (done[-1] + "_top.bmp") if done else ""

    def input(self, buttons, start: float, end: float) -> None:
        buttons = frozenset(buttons)
        if self.state == "closed":
            if self.combo <= buttons and end - start >= self.COMBO_POLL_S:
                self.state = "main"
                self.opened += 1
                self.pauses.append([start + self.COMBO_POLL_S, None])
                self.menu_log.append("open")
            return
        if self.state == "shooting":
            if end <= self.write_end:
                return
            start = max(start, self.write_end)
            self.state = "result"
        if self.state == "result":
            if "B" in buttons:
                self.state = "main"
            return
        if self.state == "main":
            if "A" in buttons and end - start >= 0.05:
                self._begin_shot(start + 0.025)
            elif "B" in buttons and self.b_closes:
                self.state = "closed"
                self.pauses[-1][1] = end + 0.05
                self.menu_log.append("closed")

    def _begin_shot(self, t_a: float) -> None:
        top = t_a + self.top_s
        bot = top + self.bot_s
        self.write_end = bot + self.write_s
        stem = shot_name_stem(self.console_ms(top))
        self.shot_files[f"{SHOT_DIR}/{stem}_top.bmp"] = (top, self.top_img)
        self.shot_files[f"{SHOT_DIR}/{stem}_bot.bmp"] = (bot, self.bot_img)
        if self.slider_up:
            self.shot_files[f"{SHOT_DIR}/{stem}_top_right.bmp"] = (bot, self.right_img)
        self.pending.append((self.write_end, stem))
        self.state = "shooting"
        self.menu_log.append("shot")

    def visible(self, path: str) -> bytes | None:
        entry = self.shot_files.get(path)
        return entry[1] if entry and entry[0] <= self.clock.mono() else None


class MenuGuard(FakeGuard):
    """FakeGuard that also plays the script into the menu model on the virtual clock."""

    def __init__(self, world: MenuConsole, clock: FakeClock, **kw) -> None:
        super().__init__(**kw)
        self.world, self.clock = world, clock
        self.abort_after_steps: int | None = None  # the guard aborts after this many steps (state left as it is)

    async def play(self, script):
        outcome = await super().play(script)
        if not outcome.ok:
            return outcome
        wall0, mono0 = self.clock.wall(), self.clock.mono()
        t, sent = mono0 + 0.004, []
        limit = len(script) if self.abort_after_steps is None else self.abort_after_steps
        for index, step in enumerate(script):
            if index >= limit:
                break
            duration = max(1, math.ceil(step.ms / (1000.0 / 60.0))) * TICK_S
            sent.append(t * 1000.0)
            self.world.input(step.buttons, t, t + duration)
            t += duration
        self.clock.advance(t - mono0)
        if limit < len(script):
            self.abort_after_steps = None
            return PlayOutcome(False, "aborted by the guard", sent, wall0, mono0)
        return PlayOutcome(True, "", sent, wall0, mono0)


class MenuGdb(FakeGdb):
    """``g_frame`` / ``g_shot`` come from the menu model; ``fail_reads`` makes every read fail."""

    def __init__(self, world: MenuConsole, clock: FakeClock) -> None:
        super().__init__(clock.mono())
        self.world, self.clock = world, clock
        self.fail_reads = False

    async def read(self, target: str, where, length: int) -> bytes:
        self.reads.append((target, where, length))
        if self.fail_reads:
            raise OSError("gdb link down")
        now = self.clock.mono()
        if where == "g_frame":
            return struct.pack("<I", self.world.g_frame(now))[:length]
        if where == "g_shot":
            count, name = self.world.last_shot(now)
            return (struct.pack("<I", 2 * count) + name.encode().ljust(40, b"\0"))[:length]
        return await super().read(target, where, length)


class ShotFiles(FakeFiles):
    """An SD card whose screenshot folder follows the menu model; adds the optional F methods the macro uses."""

    def __init__(self, world: MenuConsole) -> None:
        super().__init__()
        self.world = world
        self.range_reads: list[tuple[str, int, int]] = []
        self.claimed: list[str] = []
        self.get_calls: list[str] = []

    def _has(self, path: str) -> bool:
        return path in self.files or self.world.visible(path) is not None

    async def exists(self, path: str) -> bool:
        return self._has(path)

    async def exists_many(self, paths):
        return [self._has(p) for p in paths]

    async def get(self, path: str) -> bytes:
        self.get_calls.append(path)
        data = self.world.visible(path)
        return data if data is not None else await super().get(path)

    async def read_range(self, path: str, offset: int, count: int) -> bytes:
        self.range_reads.append((path, offset, count))
        return (await self.get(path))[offset : offset + count]

    def note_own_shot(self, stem: str) -> None:
        self.claimed.append(stem)
        self.own_shots.add(stem)

    async def delete_own_shot(self, stem: str) -> bool:
        if stem not in self.own_shots:
            return False
        self.own_shots.discard(stem)
        self.deleted.append(stem)
        for suffix in ("_top.bmp", "_bot.bmp", "_top_right.bmp"):
            self.world.shot_files.pop(f"{SHOT_DIR}/{stem}{suffix}", None)
        return True


def flags_toml(*names: str) -> str:
    """Calibration TOML that clears the named flags."""
    return "".join(f"[flags.{n}]\non = true\n{CLEARED}\n\n" for n in names)


@dataclass
class ScreenRig:
    """The real Screens + gate + registry over the menu model."""

    rig: Rig
    world: MenuConsole
    guard: MenuGuard
    gdb: MenuGdb
    files: ShotFiles
    clock: ModelClock
    screens: Screens
    harness: object = field(default=None)

    async def call(self, tool: str, **arguments):
        return await self.harness.call(tool, **arguments)  # type: ignore[attr-defined]

    async def text(self, tool: str, **arguments) -> str:
        return await self.harness.text(tool, **arguments)  # type: ignore[attr-defined]


def make_screen_rig(directory: Path, *, flags: tuple[str, ...] = ("gdb_attach",), calibration_extra: str = "",
                    screens_kw: dict | None = None, extra_specs: list | None = None, world_cls: type | None = None, spec_kw: dict | None = None, **world_kw) -> ScreenRig:  # fmt: skip
    """Wire the real Screens/ContextTracker into the real gate over a MenuConsole. Imports the server harness lazily."""
    from tests.fakes.console import make_rig  # noqa: PLC0415
    from tests.server_helpers import Harness  # noqa: PLC0415

    body = flags_toml(*flags) + calibration_extra
    base = make_rig(loaded(directory, body))
    world_offset_ms = 7_200_000 + world_kw.get("skew_ms", 137)
    clock = ModelClock(world_offset_ms / 1000.0)
    world = (world_cls or MenuConsole)(clock, **world_kw)
    guard = MenuGuard(world, clock)
    gdb = MenuGdb(world, clock)
    files = ShotFiles(world)

    async def vsleep(seconds: float) -> None:
        clock.advance(seconds)
        await anyio.sleep(0)

    screens = Screens(sleep=vsleep, combo=lambda: ("L", "Y"), **{"menu_initial": "closed", **(screens_kw or {})})
    console = base.console
    console.guard, console.gdb, console.files, console.clock = guard, gdb, files, clock
    console.screens, console.context = screens, screens.context
    screens.bind(console)
    rig = replace(base, console=console, guard=guard, gdb=gdb, files=files, clock=clock,  # type: ignore[arg-type]
                  screens=screens, context=screens.context)  # type: ignore[arg-type]
    specs = build_screen_specs(screens, console, **(spec_kw or {})) + list(extra_specs or [])
    registry, gate = assemble(console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs, directory=directory)
    harness = Harness(rig, registry, gate, registry.build_mcp())
    return ScreenRig(rig, world, guard, gdb, files, clock, screens, harness)


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()  # noqa: S324
