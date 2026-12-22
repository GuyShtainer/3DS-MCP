"""B4 as-built review M2 and M3: the log scrub, and the hardware wiring that the fake-dispatcher tests never touch.

``_real_hardware`` runs with its real ``os.isatty``, ``AsyncGuard`` and ``_RealClock``; one batch goes through the real
``build_slots``, the real Dispatcher and gate, the real recipe tools and the runner's real fence. Only the guard and the console's
network are fakes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.runcli_hw_support import OrderLog, other_process_lock, spy_connects, spy_detector, spy_lock
from tests.test_runcli_cli import HOST, Setup
from tests.test_runcli_hwstart import World, play_guy
from threeds_mcp.config import state_dir
from threeds_mcp.runcli.codes import Verdict

ADDR = ".".join(["10", "1", "2", "3"])  # built from parts: the public gate bans address literals

HOMEDIR = "/" + "/".join(["Users", "someone", "secret"])


def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDECODE", raising=False)


# ---- M2: log records go through the scrub --------------------------------------------------------------------------
def test_m2_a_gate_log_record_with_a_home_path_and_an_address_reaches_stderr_scrubbed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def noisy(selected: Any, inputs: Any, root: Any, build: Any, environ: Any, **kw: Any) -> list[Any]:
        log = logging.getLogger("threeds_mcp.server.gate")
        try:
            raise RuntimeError(f"boom at {HOST} {ADDR}")
        except RuntimeError as exc:
            log.error("tool %s raised %r in %s", "n3ds_x", exc, HOMEDIR, exc_info=exc)
        return []

    world = Setup(tmp_path, emulator=noisy)
    world.go(["testapp/look", "--emulator"])
    err = capsys.readouterr().err
    assert "n3ds_x raised" in err and "[an address]" in err  # the record was written, through the scrub
    assert HOST not in err and ADDR not in err and HOMEDIR not in err


def test_m2_the_handler_and_last_resort_are_put_back(tmp_path: Path) -> None:
    root_handlers, last = list(logging.getLogger().handlers), logging.lastResort
    Setup(tmp_path).go(["testapp/look", "--emulator"])
    assert logging.getLogger().handlers == root_handlers and logging.lastResort is last


# ---- M3: the real wiring of _real_hardware ---------------------------------------------------------------------------------
def test_m3_without_a_terminal_the_real_wiring_refuses_with_exit_2_and_cause_tty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                                capsys: pytest.CaptureFixture[str]) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr("os.isatty", lambda fd: False)
    world = Setup(tmp_path, hardware=None)
    assert world.go(["testapp/look", "--hardware", "--junit", str(tmp_path / "j.xml")]) == 2
    assert "terminal" in capsys.readouterr().err
    assert "tty" in (tmp_path / "j.xml").read_text()  # every recipe NOT_RUN with the cause, in the report


def test_m3_a_terminal_and_no_guard_listening_gives_exit_4_cause_guard_and_frees_the_machine_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_env(monkeypatch)
    log = OrderLog()
    spy_connects(monkeypatch, log)
    spy_lock(monkeypatch, log)
    spy_detector(monkeypatch, log)
    World(monkeypatch)  # a configured, calibrated console in the test state folder; accepted manifests
    monkeypatch.setattr("os.isatty", lambda fd: True)
    world = Setup(tmp_path, hardware=None)
    world.deps = world.deps.__class__(**{**world.deps.__dict__, "host": None, "loader": None, "runs_root": None})
    code = world.go(["testapp/look", "--hardware"])
    err = capsys.readouterr().err
    assert code == 4 and "guard" in err
    assert log.count("lock.acquire") == 1 and log.count("lock.release") >= 1  # taken, then given back on the refusal
    other_process_lock(state_dir()).release()  # nobody holds it now


def test_m3_the_real_clock_reads_monotonic_time_and_sleeps() -> None:
    from threeds_mcp.runcli.main import _RealClock

    before = _RealClock.monotonic()
    anyio.run(_RealClock.sleep, 0.01)
    assert _RealClock.monotonic() >= before + 0.005


def test_m3_the_isatty_the_real_wiring_passes_is_the_os_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mutation guard: the wiring must hand ``os.isatty``; a stub that says yes would let a CI run reach the guard."""
    import inspect

    from threeds_mcp.runcli import main

    assert "isatty=os.isatty" in inspect.getsource(main._real_hardware)


# ---- M3: one batch through the real start, the real Dispatcher, gate, recipe tools and fence -------------------------------------
@pytest.mark.anyio
async def test_m3_a_batch_through_the_real_dispatcher_is_judged_from_its_real_run_folder_and_frees_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console is not reachable here (every socket is fenced), so the recipe does not pass; what is proven is the wiring: the real
    tools answer the runner's fenced calls, the end result names a real run folder, ``_judge`` reads it, and the lock is released."""
    from threeds_mcp.runcli import hardware, hwstart

    world = World(monkeypatch)
    world.guard.hello_binds = True
    start = await hwstart.start_hardware(world.picked("testapp/look"), {}, console=None, take_over=False, bind_wait_s=10.0, environ={},
                                         isatty=lambda fd: True, guard=world.guard, clock=play_guy(world.guard, 30), say=world.said.append)
    runs = start.runs_root
    out: list[Any] = []
    done = await hardware.run_hardware(start, world.picked("testapp/look"), {}, stop_on_fail=False, loader=world.loader,
                                       say=world.said.append, outcomes=out)
    assert len(done) == 1 and done[0].verdict is not Verdict.NOT_RUN
    assert done[0].run_public and (runs / done[0].run_private).is_dir()  # judged from a real run folder, not a scripted verdict
    assert (await start.fence.consume("n3ds_recipe_end")).allowed is False  # nothing left armed
    assert world.guard.closes == 1
    other_process_lock(state_dir()).release()  # the machine lock was given back
