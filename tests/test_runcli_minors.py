"""B4 as-built review, the small findings m1 and m3 to m11 of the recipe runner (item mcp-345).

Fakes stand only for the guard and the console's network: the start, the slots, the ledger, the run-folder judge and the
command line are the real ones."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.e2e import calibration_toml
from tests.runcli_hw_support import FakeGuard, LoggedGuard, OrderLog, Script, fake_hardware_start, fake_selected
from tests.test_runcli_cli import Harness, Setup, parse
from tests.test_runcli_hwstart import DEAD_PID, World
from tests.test_runcli_reportmode import LOCAL_APP, ROWS, FakeLoader, _run, _sha
from threeds_mcp import config
from threeds_mcp.calibration import load_calibration
from threeds_mcp.runcli.batch import BatchIndex
from threeds_mcp.runcli.main import RunDeps, run_main
from threeds_mcp.server import slots as _slots  # noqa: F401 - binds the real AsyncGuard before a test swaps it
from threeds_mcp.server.calaccept import record_acceptance

pytestmark = pytest.mark.anyio
EARLIER = "20200101T000000Z-hardware"


@pytest.fixture(autouse=True)
def hardware_modules(monkeypatch: pytest.MonkeyPatch):
    """``World.start`` calls the name its own module's fixture binds; bind it here too. test_runcli_cli.py asserts that no other
    command ever loads ``hwstart`` and ``hardware``, so both are unloaded after each test."""
    from threeds_mcp.runcli import hwstart

    monkeypatch.setattr("tests.test_runcli_hwstart.start_hardware", hwstart.start_hardware)
    yield
    pkg = sys.modules.get("threeds_mcp.runcli")
    for name in ("hardware", "hwstart"):
        sys.modules.pop(f"threeds_mcp.runcli.{name}", None)
        if pkg is not None:
            vars(pkg).pop(name, None)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_console(console_id: str, host: str, key_byte: int) -> None:
    path = config.console_toml_path(console_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'host = "{host}"\n', encoding="utf-8")
    config.store_rosalina_key(bytes([key_byte]) * 32, console_id)
    if console_id != "n1":  # World wrote n1's calibration only
        where = config.console_state_dir(console_id)
        where.mkdir(parents=True, exist_ok=True)
        (where / "calibration.toml").write_text(calibration_toml(), encoding="utf-8")
        record_acceptance(load_calibration(where / "calibration.toml"), where)


def terminal_and_guard(monkeypatch: pytest.MonkeyPatch, guard: Any) -> None:
    """What the real ``_real_hardware`` needs from outside: no CLAUDECODE, a terminal, a guard."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setattr("os.isatty", lambda fd: True)
    monkeypatch.setattr("threeds_mcp.server.asyncguard.AsyncGuard", lambda: guard)


def console_runs(console_id: str) -> Path:
    root = config.console_state_dir(console_id) / "runs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def real_deps() -> RunDeps:
    return RunDeps(environ={}, loader=lambda: FakeLoader(ROWS))


# ---- m1 ------------------------------------------------------------------------------------------------------------
def test_m1_the_baseline_is_read_from_the_chosen_consoles_runs_folder(monkeypatch: pytest.MonkeyPatch,
                                                                      capsys: pytest.CaptureFixture[str]) -> None:
    World(monkeypatch)  # the accepted test-app manifest and ELF
    config.console_toml_path("n1").unlink()
    make_console("o3", "127.0.0.3", 3)  # the only console, and not n1: the runner picks it without --console
    BatchIndex(console_runs("o3")).write(EARLIER, "hardware", [], exit_code=0, recipe_sha={})
    guard = FakeGuard()
    guard.reachable = False  # the start refuses after the console is chosen; nothing is sent
    terminal_and_guard(monkeypatch, guard)
    deps = RunDeps(environ={})
    code = run_main(parse(["testapp/look", "--hardware", "--baseline", EARLIER]), deps)
    assert code == 4, capsys.readouterr().err
    assert f"baseline: {EARLIER}" in capsys.readouterr().out
    assert len(BatchIndex(console_runs("o3")).ids()) == 2  # this batch's index sits beside its baseline


def test_m1_a_baseline_that_the_chosen_console_lacks_is_exit_2_before_the_guard_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    World(monkeypatch)
    guard = FakeGuard()
    terminal_and_guard(monkeypatch, guard)
    assert run_main(parse(["testapp/look", "--hardware", "--baseline", EARLIER]), RunDeps(environ={})) == 2
    assert guard.ops == []


# ---- m4 (and m11 on the hardware side) ---------------------------------------------------------------------------------
def test_m4_a_raise_while_the_scrubber_is_rebuilt_closes_the_started_slot_and_still_reports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from threeds_mcp.runcli import main as main_module

    World(monkeypatch)
    guard = FakeGuard()
    guard.bound, guard.lease_s = True, 3600.0
    terminal_and_guard(monkeypatch, guard)
    build = main_module._build_scrub

    def raising(loader: Any, host: str, console_id: str = "", names: Any = ()) -> Any:
        if names:  # only the rebuild after the start has the manifest names
            raise RuntimeError("scrubber bug")
        return build(loader, host, console_id, names)

    monkeypatch.setattr(main_module, "_build_scrub", raising)
    junit = tmp_path / "j.xml"
    assert run_main(parse(["testapp/look", "--hardware", "--junit", str(junit)]), RunDeps(environ={})) == 6
    assert guard.closes == 1
    assert "NOT_RUN" in junit.read_text()
    assert [BatchIndex(console_runs("n1")).read(i)["exit_code"] for i in BatchIndex(console_runs("n1")).ids()] == [6]


# ---- m5 ------------------------------------------------------------------------------------------------------------
async def test_m5_two_local_recipes_are_numbered_by_their_place_in_the_batch(tmp_path: Path) -> None:
    from threeds_mcp.runcli import hardware

    names = (f"{LOCAL_APP}/secretname", f"{LOCAL_APP}/othername")
    loader = FakeLoader([(*n.split("/"), "state", "ok") for n in names])
    log = OrderLog()
    guard = LoggedGuard(log)
    guard.bind()
    guard.grant(60)
    start = fake_hardware_start(log, guard, {n: Script() for n in names})
    start.runs_root = tmp_path
    for name in names:
        _run(tmp_path, f"run-{name.replace('/', '-')}", sha=_sha(*name.split("/")))  # what the real judge reads
    out = await hardware.run_hardware(start, fake_selected(*names), {}, stop_on_fail=False, loader=loader, say=lambda s: None,
                                      outcomes=[])  # fmt: skip
    assert [o.run_public for o in out] == ["local-run-1", "local-run-2"]


# ---- m6 ------------------------------------------------------------------------------------------------------------
def test_m6_report_mode_reads_the_named_consoles_runs_folder(capsys: pytest.CaptureFixture[str]) -> None:
    make_console("o3", "127.0.0.3", 3)
    _run(console_runs("o3"), "20200101-look", sha=_sha("testapp", "look"))
    assert run_main(parse(["20200101-look", "--report", "--console", "o3"]), real_deps()) == 0, capsys.readouterr().err
    assert len(BatchIndex(console_runs("o3")).ids()) == 1
    assert run_main(parse(["20200101-look", "--report"]), real_deps()) == 2  # without it, n1's folder, as before


def test_m6_console_still_does_not_go_with_the_emulator(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(parse(["testapp/look", "--emulator", "--console", "o3"]), real_deps()) == 2
    assert "--console" in capsys.readouterr().err


# ---- m7 ------------------------------------------------------------------------------------------------------------
async def refused_start(world: World) -> Any:
    from threeds_mcp.runcli import hwstart

    world.guard.reachable = False
    with pytest.raises(hwstart.HwRefusal) as caught:
        await world.start()
    return caught.value


@pytest.mark.parametrize("only", ["o3", "n2"])
async def test_m7_one_configured_console_needs_no_console_flag_whatever_its_name(monkeypatch: pytest.MonkeyPatch, only: str) -> None:
    world = World(monkeypatch)
    config.console_toml_path("n1").unlink()
    make_console(only, "127.0.0.3", 3)
    got = await refused_start(world)
    assert (got.code, got.cause) == (4, "guard"), got.text  # past the console choice


@pytest.mark.parametrize("first", ["n1", "n2"])
async def test_m7_two_configured_consoles_still_need_the_flag(monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    world = World(monkeypatch)
    if first != "n1":
        config.console_toml_path("n1").unlink()
        make_console(first, "127.0.0.2", 2)
    make_console("o3", "127.0.0.3", 3)
    got = await refused_start(world)
    assert (got.code, got.cause) == (2, "console") and "several" in got.text


# ---- m8 ------------------------------------------------------------------------------------------------------------
async def test_m8_a_recipes_close_never_drops_a_dead_servers_entry_of_the_same_kind_and_title(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(monkeypatch)
    world.guard.bound, world.guard.lease_s = True, 3600.0
    path = config.state_dir() / "effects-live-n1.json"
    path.write_text(json.dumps({"server_pid": DEAD_PID, "run": "r", "entries": [{"kind": "mem_write", "title": "T"}]}))
    for _ in range(2):  # a second start keeps the first owner's pid too
        got = await world.start()
        ledger = got.slot.wiring.effects
        ledger.open_entry("n1", "mem_write", "T")
        ledger.close_entry("n1", "mem_write", "T")
        await got.close()
        left = json.loads(path.read_text())["entries"]
        assert left == [{"kind": "mem_write", "title": "T", "pid": DEAD_PID}]
        data = json.loads(path.read_text())
        data["server_pid"] = DEAD_PID - 1  # this runner is gone
        path.write_text(json.dumps(data))


# ---- m9 ------------------------------------------------------------------------------------------------------------
PICTURE_RECIPE = """format = 1
name = "pic"
revision = 1
title = "Show a picture"
app = "testapp"
title_id = "000400000F3DE700"

[build]
expect = "any"

[[step]]
do = "picture"
qr_text = "hello"
seconds = 5
"""


async def test_m9_a_recipe_with_a_stimulus_step_is_refused_at_plan_time_with_what_to_do(monkeypatch: pytest.MonkeyPatch) -> None:
    from threeds_mcp.runcli import hwstart

    world = World(monkeypatch)
    folder = config.state_dir() / "recipes" / "testapp"
    folder.mkdir(parents=True, mode=0o700)
    (folder / "pic.toml").write_text(PICTURE_RECIPE, encoding="utf-8")
    (folder / "pic.toml").chmod(0o600)
    with pytest.raises(hwstart.HwRefusal) as caught:
        await world.start("testapp/pic")
    got = caught.value
    assert (got.code, got.cause) == (2, "plan") and "picture or sound step" in got.text and "n3ds_recipe_start" in got.text
    assert world.guard.hellos == [] and "testapp/pic" not in got.text  # a local recipe keeps its public label only


# ---- m11 -----------------------------------------------------------------------------------------------------------
def test_m11_a_runner_error_still_writes_the_index_and_the_reports_of_what_it_has(tmp_path: Path) -> None:
    made: list[str] = []

    def factory(host: str, recipe: str, args: object) -> Harness:
        made.append(recipe)
        if len(made) > 1:
            raise RuntimeError("a bug in the factory")
        return Harness()

    world = Setup(tmp_path, factory=factory)
    junit, md = tmp_path / "j.xml", tmp_path / "m.md"
    assert world.go(["testapp/look", "testapp/fail", "--emulator", "--junit", str(junit), "--md", str(md)]) == 6
    index = BatchIndex(world.root)
    doc = index.read(index.ids()[0])
    assert doc["exit_code"] == 6 and [r["key"] for r in doc["recipes"]] == ["testapp/look", "testapp/fail"]
    assert doc["recipes"][1]["verdict"] == "NOT_RUN"
    assert junit.read_text().count("<testcase") == 2 and "exit code: 6" in md.read_text()
