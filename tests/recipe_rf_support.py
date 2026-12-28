"""Shared pieces of the recipe tests: a smoke-shaped recipe, a test-app-shaped manifest, tool specs with the real
parameter names, and the SDK's own argument validator. No console, no socket."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver.tools.base import Tool

from tests.fakes.manifests import RECIPES
from threeds_mcp.manifests.schema import SymbolSpec, parse_manifest, to_facade
from threeds_mcp.server.deadlines import ToolBudget, input_budget, transfer_budget
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.groups import Group, ToolSelection
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.spec import Kind, ToolSpec

TESTAPP_TITLE_ID = "000400000F3DE700"
EDGES = "sdmc:/3ds-mcp/testapp/edges.csv"
LOGS = (
    "sdmc:/3ds-mcp/testapp/boot.txt",
    EDGES,
    "sdmc:/3ds-mcp/testapp/frames.csv",
    "sdmc:/3ds-mcp/testapp/fsmatrix.csv",
)

SMOKE = f"""
format = 1
name = "smoke"
revision = 1
title = "Warm up, install, launch, look, press, check, close"
app = "testapp"
title_id = "{TESTAPP_TITLE_ID}"

[build]
expect = "input"
input = "build_id"

[inputs.cia]
kind = "cia"
[inputs.build_id]
kind = "build_id"

[[step]]
do = "launch"
[[step]]
do = "clock"
[[step]]
do = "screenshot"
which = "both"
[[step]]
do = "close"

[[step]]
do = "mark"
log = "{EDGES}"
[[step]]
do = "install"
path = {{ input = "cia" }}

[[step]]
do = "launch"
[[step]]
do = "screenshot"
which = "both"
[[step]]
do = "expect_memory"
symbol = "g_frame"
check = {{ op = "advances", gap_ms = 500 }}
[[step]]
do = "press"
buttons = ["Y"]
[[step]]
do = "wait_change"
region = [0, 0, 400, 40]
settle = true
image = "region"
scale = 2
[[step]]
do = "build"
[[step]]
do = "close"
[[step]]
do = "expect_log"
log = "{EDGES}"
since = "mark"
check = {{ csv_count = {{ where = {{ input = "Y", edge = "down" }}, op = "==", value = 1 }} }}

[[finally]]
do = "close"
[[finally]]
do = "pull"
logs = "all"
"""

# A recipe small enough to read at a glance; most schema tests start from it and change one thing.
MINI = f"""
format = 1
name = "mini"
revision = 1
app = "testapp"
title_id = "{TESTAPP_TITLE_ID}"

[build]
expect = "none"

[[step]]
do = "launch"
[[step]]
do = "context"
name = "test_app"
[[step]]
do = "press"
buttons = ["Y"]
"""


def make_manifest(**changes: Any) -> Manifest:
    """The test app's manifest as the facade shows it (with ``g_build_id`` sized, lane TR's change)."""
    symbols = (
        SymbolSpec("g_frame", 0x121000, 4, "u32"),
        SymbolSpec("g_ms", 0x121004, 4, "u32"),
        SymbolSpec("g_shot", 0x122DB0, 44, "bytes"),
        SymbolSpec("g_build_id", 0x11F1A8, 64, "char[64]"),
        SymbolSpec("g_unsized", 0x130000, None, ""),
    )
    base: dict[str, Any] = {
        "name": "testapp", "title_id": TESTAPP_TITLE_ID, "process_name": "0MCPTEST", "logs": LOGS,
        "build_id_symbol": "g_build_id", "frame_symbol": "g_frame", "probe": True, "symbols": symbols,
        "break_names": ("mcp_break_target",),
    }  # fmt: skip
    base.update(changes)
    return Manifest(**base)


def shipped_manifest(root: Path = RECIPES) -> Manifest:
    """The Manifest facade of ``testapp/app.toml`` under ``root`` (the shipped ``recipes/`` by default; the registry keeps only the facade's own fields)."""
    text = (root / "testapp" / "app.toml").read_text()
    model = parse_manifest("testapp", text, may_claim_test_app=True)
    known = {f.name for f in dataclasses.fields(Manifest)}
    return Manifest(**{k: v for k, v in to_facade(model).items() if k in known})


# ---------------------------------------------------------------- tool specs with the real parameter names

async def n3ds_press(session: Any, buttons: list[str], hold_ms: int | None = None) -> None: ...
async def n3ds_sequence(session: Any, steps: list[dict[str, Any]]) -> None: ...
async def n3ds_touch(session: Any, x: int, y: int, hold_ms: int | None = None) -> None: ...
async def n3ds_swipe(session: Any, x0: int, y0: int, x1: int, y1: int, ms: int) -> None: ...
async def n3ds_home(session: Any) -> None: ...
async def n3ds_ir_health(session: Any) -> None: ...
async def n3ds_processes(session: Any) -> None: ...
async def n3ds_clock_refresh(session: Any) -> None: ...
async def n3ds_launch(session: Any, app: str = "testapp", catch: bool = False) -> None: ...
async def n3ds_kill(session: Any, target: str) -> None: ...
async def n3ds_title_install(session: Any, path: str, app: str, replace: str = "own", apps_closed: bool = False) -> None: ...
async def n3ds_catch_end(session: Any, kill_if_stopped: bool = False) -> None: ...
async def n3ds_catch_log(session: Any, kind: str = "all", tail: int = 200, since: int = 0) -> None: ...
async def n3ds_errf_check(session: Any) -> None: ...
async def n3ds_hang_check(session: Any, seconds: int = 10, source: str = "auto") -> None: ...
async def n3ds_break(session: Any, at: str, on: bool = True) -> None: ...
async def n3ds_watchpoint(session: Any, var: str, kind: str = "write", on: bool = True, size: int = 4) -> None: ...
async def n3ds_var(session: Any, name: str, offset: int = 0, length: int = 0) -> None: ...
async def n3ds_wait_for_global(session: Any, symbol: str, value: int, timeout_s: float = 30, op: str = "eq", poll_ms: int = 250) -> None: ...
async def n3ds_hold(session: Any, app: str, steps: list[dict[str, Any]], samples: list[dict[str, Any]] | None = None) -> None: ...
async def n3ds_wait_value(session: Any, app: str, name: str, op: str = "eq", value: int = 0, timeout_s: float = 10,
                          poll_ms: int = 1000) -> None: ...
async def n3ds_home_and_back(session: Any, app: str, away_s: float = 3) -> None: ...
async def n3ds_probe_override(session: Any, app: str, values: dict[str, Any]) -> None: ...
async def n3ds_probe_override_clear(session: Any, app: str) -> None: ...
async def n3ds_probe_script(session: Any, app: str, file: str) -> None: ...
async def n3ds_reset_to(session: Any, profile: str, app: str | None = None) -> None: ...
async def n3ds_3dsx_run(session: Any, local_file: str, args: list[str] | None = None, route: str = "hbldr", stdio: bool = False,
                        app: str | None = None) -> None: ...
async def n3ds_audio_capture(session: Any, seconds: float = 5.0, input: str = "cable") -> None: ...  # noqa: A002
async def n3ds_preflight(session: Any) -> None: ...
async def n3ds_soak_summary(run: str) -> None: ...  # a LOCAL tool: no session parameter
async def n3ds_quiet(session: Any, seconds: int = 60) -> None: ...
async def n3ds_context(session: Any, name: str) -> None: ...
async def n3ds_screenshot(session: Any, which: Literal["top", "bottom", "both"] = "top", right_eye: bool = False,
                          inline_all: bool = False, scale: Literal[1, 2, 4] = 1) -> None: ...  # fmt: skip
async def n3ds_wait_for(session: Any, template: str, timeout: float = 30.0) -> None: ...
async def n3ds_wait_for_change(session: Any, region: list[int], timeout: float = 30.0, screen: Literal["top", "bottom"] = "top",
                               threshold: float = 6.0, settle: bool = False, image: Literal["none", "region", "screen"] = "none",
                               scale: Literal[1, 2, 4] = 1) -> None: ...  # fmt: skip
async def n3ds_peek(session: Any, app: str, names: list[str]) -> None: ...
async def n3ds_exists(session: Any, path: str) -> None: ...
async def n3ds_get(session: Any, path: str) -> None: ...
async def n3ds_ls(session: Any, path: str) -> None: ...
async def n3ds_save_copy(session: Any, app: str) -> None: ...
async def n3ds_camera_frame(session: Any) -> None: ...
async def n3ds_probe_status(session: Any, app: str) -> None: ...
async def n3ds_probe_counters(session: Any, app: str, reset_max: bool = False) -> None: ...
async def n3ds_probe_log(session: Any, app: str, max_lines: int = 200) -> None: ...


def _audio_budget(args: Mapping[str, Any]) -> ToolBudget:
    """Like the real ``audio_budget``: the clip plus a fixed 15 s (this fake only has to depend on ``seconds``)."""
    return ToolBudget.of(float(args.get("seconds", 5.0)) + 15.0)


def _input_budget(args: Mapping[str, Any]) -> ToolBudget:
    return input_budget(500)


def _wait_budget(args: Mapping[str, Any]) -> ToolBudget:
    """The real tool's shape (gdb/inspect.py): the timeout plus 4 RSP timeouts (5 s each) plus the halt budget (2 s)."""
    return ToolBudget.of(float(args.get("timeout_s", 30)) + 4 * 5 + 2)


def make_specs(*, without: tuple[str, ...] = ()) -> dict[str, ToolSpec]:
    """Specs shaped like the real ones (names, parameters, kinds, GDB use, flags). ``without`` leaves tools out (not built)."""
    short = ToolBudget.of(4.0)
    fns: list[tuple[Any, Kind, ToolBudget | Any, dict[str, Any]]] = [
        (n3ds_press, Kind.CONSOLE, _input_budget, {}),
        (n3ds_sequence, Kind.CONSOLE, input_budget(5000), {}),
        (n3ds_touch, Kind.CONSOLE, _input_budget, {}),
        (n3ds_swipe, Kind.CONSOLE, input_budget(800), {}),
        (n3ds_home, Kind.CONSOLE, input_budget(300), {}),
        (n3ds_ir_health, Kind.CONSOLE, ToolBudget.of(20.0), {}),
        (n3ds_processes, Kind.CONSOLE, ToolBudget.of(5.0), {"needs_gdb": True}),
        (n3ds_clock_refresh, Kind.CONSOLE, ToolBudget.of(6.0), {"needs_gdb": True, "requires_flag": "gdb_attach"}),
        (n3ds_launch, Kind.CONSOLE, ToolBudget.of(20.0), {"needs_gdb": True}),
        (n3ds_kill, Kind.CONSOLE, ToolBudget.of(15.0), {"needs_gdb": True}),
        (n3ds_title_install, Kind.CONSOLE, ToolBudget.of(300.0), {}),
        (n3ds_catch_end, Kind.CONSOLE, ToolBudget.of(15.0), {"needs_gdb": True}),
        (n3ds_catch_log, Kind.CONSOLE, short, {}),
        (n3ds_errf_check, Kind.CONSOLE, ToolBudget.of(30.0), {}),
        (n3ds_hang_check, Kind.CONSOLE, ToolBudget.of(60.0), {"needs_gdb": True}),
        (n3ds_break, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True}),
        (n3ds_watchpoint, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True}),
        (n3ds_var, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True}),
        (n3ds_wait_for_global, Kind.CONSOLE, _wait_budget, {"needs_gdb": True}),
        (n3ds_hold, Kind.CONSOLE, input_budget(10000), {"needs_gdb": True, "requires_flag": "gdb_attach"}),
        (n3ds_wait_value, Kind.CONSOLE, _wait_budget, {"needs_gdb": True, "requires_flag": "gdb_attach"}),
        (n3ds_home_and_back, Kind.CONSOLE, ToolBudget.of(60.0), {"needs_gdb": True, "requires_flag": "gdb_attach"}),
        (n3ds_probe_override, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True}),
        (n3ds_probe_override_clear, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True}),
        (n3ds_probe_script, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True}),
        (n3ds_reset_to, Kind.CONSOLE, ToolBudget.of(120.0), {}),
        (n3ds_3dsx_run, Kind.CONSOLE, ToolBudget.of(90.0), {}),
        (n3ds_audio_capture, Kind.CONSOLE, _audio_budget, {}),
        (n3ds_preflight, Kind.CONSOLE, short, {}),
        (n3ds_soak_summary, Kind.LOCAL, ToolBudget.of(5.0), {}),
        (n3ds_quiet, Kind.CONSOLE, short, {}),
        (n3ds_context, Kind.CONSOLE, ToolBudget.of(15.0), {}),
        (n3ds_screenshot, Kind.CONSOLE, ToolBudget.of(15.0), {}),
        (n3ds_wait_for, Kind.CONSOLE, ToolBudget.of(30.0), {}),
        (n3ds_wait_for_change, Kind.CONSOLE, ToolBudget.of(60.0), {}),
        (n3ds_peek, Kind.CONSOLE, ToolBudget.of(8.0), {"needs_gdb": True, "requires_flag": "gdb_attach"}),
        (n3ds_exists, Kind.CONSOLE, short, {"needs_gdb": True}),
        (n3ds_get, Kind.CONSOLE, transfer_budget(), {"needs_gdb": True}),
        (n3ds_ls, Kind.CONSOLE, short, {"needs_gdb": True}),
        (n3ds_save_copy, Kind.CONSOLE, ToolBudget.of(60.0), {"needs_gdb": True}),
        (n3ds_camera_frame, Kind.SAFETY, ToolBudget(8.0, 0.0), {}),
        (n3ds_probe_status, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True, "requires_flag": "probe_files"}),
        (n3ds_probe_counters, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True, "requires_flag": "probe_files"}),
        (n3ds_probe_log, Kind.CONSOLE, ToolBudget.of(10.0), {"needs_gdb": True, "requires_flag": "probe_files"}),
    ]
    out: dict[str, ToolSpec] = {}
    for fn, kind, budget, extra in fns:
        name = fn.__name__
        if name in without:
            continue
        out[name] = ToolSpec(name, fn, kind, "", budget, **extra)
    return out


def sdk_validator() -> Any:
    """The SDK's own argument path, as ``Registry.validate_args`` takes it (PLAN 5.2 point 3): the wrapped callable,
    ``Tool.from_function``, ``fn_metadata.validate_arguments``. Unknown keys are dropped, as the SDK does."""
    registry = Registry(None, None, ToolSelection(Group.ALL, "default"))  # type: ignore[arg-type]

    def validate(spec: ToolSpec, args: Mapping[str, Any]) -> dict[str, Any]:
        tool = Tool.from_function(registry._callable(spec), name=spec.name)
        return dict(tool.fn_metadata.validate_arguments(dict(args)))

    return validate


def flags_of(*on: str) -> Any:
    return lambda name: name in on


ALL_FLAGS = ("gdb_attach", "probe_files", "vrun_titles", "gdb_kill")
