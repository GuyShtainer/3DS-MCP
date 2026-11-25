"""A fake link, fake file ops and a rig for the K2 tools (``n3ds_errf_check``, ``n3ds_crash_get decode``).

The real gate, registry and ``LinkRunner`` run over a ``FakeLink`` that serves a top picture, a STATUS ``input_arm`` byte, a
few files and a REBOOT. Nothing here opens a socket."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.fakes.screens import make_screen_rig
from tests.link.test_routing import SCALE, det  # noqa: F401
from threeds_mcp.files.tools import LinkFiles, build_file_tools, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import CAP_GRANTS
from threeds_mcp.screens.image import Pixels, Region
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.server.facade import PlayOutcome, RunInfo
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

ERRDISP = "/luma/errdisp.txt"


def solid(rgb: tuple[int, int, int], width: int = 400, height: int = 240) -> Pixels:
    return Pixels(width, height, bytes(rgb) * (width * height))


NORMAL = solid((90, 90, 90))
ERROR_SCREEN = solid((0, 0, 200))


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def wall(self) -> float:
        return 1_700_000_000.0 + self.t


class World:
    """What the console holds: the screen, the input byte, files, and what a reboot or an A press does."""

    def __init__(self) -> None:
        self.screen = ERROR_SCREEN
        self.armed = 2
        self.files: dict[str, bytes] = {}
        self.reboot_result: link.Settled = link.Settled(link.ResultKind.OK, "ok", "boot_count+1")
        self.file_on_press: bytes | None = None  # errdisp.txt appears when A is pressed
        self.file_on_reboot: bytes | None = None
        self.presses: list[tuple[str, ...]] = []
        self.reboots: list[bool] = []
        self.shots = 0
        self.boot_count = 7
        self.press_reboots = False  # errdisp.c reboots the console by itself on the key
        self.ranges: list[tuple[int, int]] = []
        self.links = 0  # links the factory made (KP0: an image refusal makes none)
        self.fs_calls: list[str] = []  # every file op that reached the console (KP0: an image is refused with none)


class FakeClient:
    def __init__(self, world: World) -> None:
        self.world = world

    def status_info(self) -> Any:
        return SimpleNamespace(boot_count=self.world.boot_count)

    def shot_exact(self, screens: int, *, deadline_s: float = 20.0) -> Any:
        self.world.shots += 1
        return SimpleNamespace(pixels={"top": self.world.screen}, headers={}, authenticated=True, late_torn=False, notes=[])


class FakeLink:
    def __init__(self, world: World, clock: FakeClock) -> None:
        self.world, self.clock = world, clock

    def __enter__(self) -> FakeLink:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def set_limit(self, end: float) -> None:
        return None

    @property
    def last_status(self) -> Any:
        return SimpleNamespace(input_arm=self.world.armed, debugger_arm=0, low_memory=None)

    def read_only(self, role: int, call: Any) -> link.Settled:
        return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=call(FakeClient(self.world)))

    def reboot(self, force: bool = False, budget_s: float | None = None) -> link.Settled:
        self.world.reboots.append(force)
        self.world.boot_count += 1
        if self.world.reboot_result.kind is link.ResultKind.OK and self.world.file_on_reboot is not None:
            self.world.files[ERRDISP] = self.world.file_on_reboot
        return self.world.reboot_result


class FakeFsOps:
    def __init__(self, lk: FakeLink) -> None:
        self.world = lk.world

    def stat(self, path: str, budget_s: float | None = None) -> link.Settled:
        self.world.fs_calls.append(f"stat {path}")
        if path in self.world.files:
            return link.Settled(link.ResultKind.OK, "ok", "console_reply",
                                value=SimpleNamespace(size=len(self.world.files[path]), is_dir=False, mtime=0, name=path))
        return link._failed("not_found", "read_only", path)

    def hash(self, path: str, budget_s: float | None = None) -> link.Settled:
        self.world.fs_calls.append(f"hash {path}")
        if path in self.world.files:
            data = self.world.files[path]
            return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=(hashlib.sha256(data).hexdigest(), len(data)))
        return link._failed("not_found", "read_only", path)

    def list(self, path: str, budget_s: float | None = None) -> link.Settled:
        self.world.fs_calls.append(f"list {path}")
        return link._failed("not_found", "read_only", path)

    def get(self, path: str, cap: int, budget_s: float | None = None) -> link.Settled:
        self.world.fs_calls.append(f"get {path}")
        if path in self.world.files:
            if len(self.world.files[path]) > cap:  # as FsOps.get does
                return link._failed("too_big", "console_reply", f"{path} is {len(self.world.files[path])} bytes; one read is at most {cap}")
            return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=self.world.files[path])
        return link._failed("not_found", "read_only", path)

    def read_range(self, path: str, offset: int, length: int) -> link.Settled:
        self.world.fs_calls.append(f"range {path}")
        if path in self.world.files:
            self.world.ranges.append((offset, length))
            return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=self.world.files[path][offset : offset + length])
        return link._failed("not_found", "read_only", path)


class Rig:
    def __init__(self, monkeypatch: Any, directory: Path, *, crash_symbols: Any = None, with_template: bool = True,
                 run_folder: Path | None = None, with_file_tools: bool = False) -> None:
        self.world, self.clock = World(), FakeClock()
        self.templates = directory / "templates"
        if with_template:
            TemplateStore(self.templates).save("errdisp-top", "top", Region(0, 0, 40, 30), ERROR_SCREEN.crop(Region(0, 0, 40, 30)))
        monkeypatch.setattr("threeds_mcp.files.tools.FsOps", FakeFsOps)
        table = RouteTable(lambda: det(caps=0x1FFF & ~(1 << CAP_GRANTS)), lambda: 0.0)
        table.refresh()
        target = link.LinkTarget("127.0.0.1", b"k" * 32, 1)
        self.runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=self._make_link)
        self.run_folder = run_folder
        info = RunInfo(str(run_folder), "t", "2026-11-24T00:00:00Z") if run_folder else None
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: info, record=lambda event: None), clock=self.clock)
        self.link_files = LinkFiles(self.runner)
        specs = build_link_file_tools(self.link_files, stub, crash_symbols=crash_symbols, cache_dir=lambda: directory / "symcache",
                                      templates_dir=lambda: self.templates)
        self.console = stub  # a test may set .gdb on it (a live catch)
        if with_file_tools:  # n3ds_get, n3ds_exists, n3ds_ls: the link route never touches the stock SdFiles
            specs = specs + build_file_tools(stub, SimpleNamespace(), link_files=self.link_files)  # type: ignore[arg-type]
        self.rig = make_screen_rig(directory, extra_specs=specs)

        async def play(script: Any) -> Any:
            self.world.presses.extend(tuple(step.buttons) for step in script if step.buttons)
            if self.world.press_reboots:
                self.world.boot_count += 1
            if self.world.file_on_press is not None:
                self.world.files[ERRDISP] = self.world.file_on_press
            return PlayOutcome(ok=True)

        monkeypatch.setattr(self.rig.guard, "play", play)

    def _make_link(self, target: Any) -> FakeLink:
        self.world.links += 1
        return FakeLink(self.world, self.clock)

    async def text(self, tool: str, **kw: Any) -> str:
        return await self.rig.text(tool, **kw)

