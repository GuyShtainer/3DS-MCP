"""B5 N4b: the runner's end stops the network fixture and the put step gets the run's own address file (plan rows T27b, T28,
T28b, T28c). Fake executor and fake host; the real ``read_local`` and a real ``Gate``. ``net_stop`` here models N3b1's
``stop_async``: the blocking stop in a worker thread, then ``latch_from_task`` when it is not confirmed.

The ``emu_bind`` half of T28 is lane N3b2's: it owns ``end_recipe``, which passes ``net_stop``."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.recipe_runner_kw import bound
from tests.server_helpers import build
from tests.test_netfix_steps import _plan, _shipped
from tests.test_recipe_runner import FakeExec, FakeParent
from threeds_mcp.files.local import read_local
from threeds_mcp.netfix.api import StopOutcome
from threeds_mcp.recipes import runner as runner_module
from threeds_mcp.recipes.runner import Runner, RunnerRefused, TaintWatch
from threeds_mcp.server.results import Reason, failed

pytestmark = pytest.mark.anyio

NOT_READ = "the network fixture's stop not read"
BUSY_NOTE = "the network fixture was stopped by an end refused BUSY"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _runner(folder: Path, ex: FakeExec | None = None, **kw: Any) -> tuple[Runner, FakeExec]:
    """A run of net.toml's header and its ``net_fixture`` script step alone."""
    text = _shipped("net").split("[[step]]")[0] + '[[step]]\ndo = "net_fixture"\nscript = "basic"\n'
    plan = _plan(text)
    ex = ex or FakeExec()
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    return Runner(plan, run_id="run-1", executor=ex, taint=watch, folder=folder, **bound(plan, **kw)), ex


async def _drain(run: Runner) -> None:
    parent = FakeParent()
    while not (await run.next(parent)).done:
        pass


async def _end(run: Runner, ends: list[Any], net_stop: Any, **kw: Any) -> Any:
    kw.setdefault("in_flight", 0)
    return await run.end(end_run=lambda v, n: ends.append((v, n)), pass_refusal=lambda: None, net_stop=net_stop, **kw)


class FakeHost:
    """A blocking ``stop`` that can be held, as a slow join is."""

    def __init__(self, stopped: bool = True, *, held: bool = False) -> None:
        self.stopped, self.calls, self.finished = stopped, 0, 0
        self.entered, self.release = threading.Event(), threading.Event()
        if not held:
            self.release.set()

    def stop(self, reason: str) -> StopOutcome:
        self.calls += 1
        self.entered.set()
        assert self.release.wait(10), "the test never released the stop"
        self.finished += 1
        return StopOutcome(self.stopped, "" if self.stopped else "a thread did not join")


def _net_stop(host: FakeHost, gate: Any = None) -> Any:
    async def net_stop() -> StopOutcome:
        outcome = await anyio.to_thread.run_sync(host.stop, "recipe end")
        if not outcome.stopped and gate is not None:
            await gate.latch_from_task("n1", "net_stop_unconfirmed", outcome.detail)
        return outcome

    return net_stop


# ------------------------------------------------------------------ T27b: the put's local

async def test_t27b_the_put_gets_the_runs_own_address_file_and_read_local_reads_it(tmp_path: Path) -> None:
    folder = tmp_path / "run"
    (folder / "net").mkdir(parents=True)
    (folder / "net" / "address.txt").write_bytes(b"nonce=" + b"0" * 32 + b"\n")
    run, ex = _runner(folder)
    await _drain(run)
    (put,) = [args for tool, args, _tag in ex.calls if tool == "n3ds_put"]
    assert Path(put["local"]).is_absolute()
    assert read_local(put["local"], 4096, run_folder=folder) == (folder / "net" / "address.txt").read_bytes()


# ------------------------------------------------------------------ T28: last reader, before the verdict

def _ordered(folder: Path, ex: FakeExec) -> tuple[Runner, list[str]]:
    order: list[str] = []

    def left_on() -> tuple[str, ...]:
        order.append("left_on")
        return ()

    def overrides() -> tuple[str, ...]:
        order.append("overrides")
        return ()

    def ledger() -> tuple[str, ...]:
        order.append("ledger")
        return ()

    run, _ = _runner(folder, ex, left_on=left_on, overrides_left=overrides, ledger_tags=ledger)
    real = run.verdict

    def verdict() -> Any:
        order.append("verdict")
        return real()

    run.verdict = verdict  # type: ignore[method-assign]
    return run, order


@pytest.mark.parametrize("results, verdict", [({}, "PASS"), ({"n3ds_put": failed(Reason.INTERNAL)}, "FAIL")], ids=["ok", "failed"])
async def test_t28_the_stop_is_the_last_reader_and_runs_before_the_verdict(tmp_path: Path, results: dict[str, Any], verdict: str) -> None:
    run, order = _ordered(tmp_path, FakeExec(**results))
    await _drain(run)
    order.clear()

    async def net_stop() -> StopOutcome:
        order.append("stop")
        return StopOutcome(True, "")

    out = await _end(run, [], net_stop)
    assert order[:5] == ["left_on", "overrides", "ledger", "stop", "verdict"]
    assert out.verdict == verdict and NOT_READ not in out.reason


async def test_t28_a_stop_that_raises_is_not_read_and_the_run_is_unproven(tmp_path: Path) -> None:
    run, _ = _runner(tmp_path)
    await _drain(run)

    async def net_stop() -> StopOutcome:
        raise RuntimeError("stop broke")

    ends: list[Any] = []
    out = await _end(run, ends, net_stop)
    assert out.verdict == "UNPROVEN" and NOT_READ in out.reason and ends[0][0] == "UNPROVEN" and run.state == "ended"


# ------------------------------------------------------------------ T28b: an unconfirmed stop

async def test_t28b_an_unconfirmed_stop_latches_and_the_first_results_file_is_unproven(
    tmp_path: Path, isolated_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = build()
    written: list[str] = []
    real = runner_module.write_results

    def write(folder: Path, ctx: Any, verdict: str) -> Any:
        written.append(verdict)
        return real(folder, ctx, verdict)

    monkeypatch.setattr(runner_module, "write_results", write)
    run, _ = _runner(tmp_path)
    await _drain(run)
    ends: list[Any] = []
    out = await _end(run, ends, _net_stop(FakeHost(stopped=False), h.gate))
    assert out.verdict == "UNPROVEN" and NOT_READ in out.reason
    assert written == ["UNPROVEN"] and ends[0][0] == "UNPROVEN"
    assert h.rig.guard.latch_calls == ["net_stop_unconfirmed: a thread did not join"]


# ------------------------------------------------------------------ T28c: a call or a cancel during the stop

async def test_t28c_a_call_that_enters_during_the_stop_refuses_busy_and_the_next_end_names_the_fixture(tmp_path: Path) -> None:
    run, _ = _runner(tmp_path)
    await _drain(run)
    host, flying, ends, refusals = FakeHost(held=True), [0], [], []

    async def first_end() -> None:
        with pytest.raises(RunnerRefused) as exc:
            await _end(run, ends, _net_stop(host), in_flight=lambda: flying[0])
        refusals.append(exc.value.reason.value)

    async with anyio.create_task_group() as tg:
        tg.start_soon(first_end)
        assert await anyio.to_thread.run_sync(host.entered.wait, 10)
        flying[0] = 1  # a call enters the gate while the stop is still joining
        host.release.set()
    assert refusals == ["busy"] and ends == [] and run.state == "open"
    flying[0] = 0
    out = await _end(run, ends, _net_stop(host), in_flight=lambda: flying[0])
    assert out.verdict == "UNPROVEN" and out.reason == BUSY_NOTE and ends[0][0] == "UNPROVEN"


@pytest.mark.parametrize("when", ["before the stop starts", "mid-stop"])
async def test_t28c_a_cancel_still_stops_the_fixture_and_latches_an_unconfirmed_stop(tmp_path: Path, isolated_env: Any, when: str) -> None:
    h = build()
    host = FakeHost(stopped=False, held=when == "mid-stop")
    scope = anyio.CancelScope()

    def ledger() -> tuple[str, ...]:
        if when == "before the stop starts":
            scope.cancel()  # pending; delivered at the next await, which is the stop's
        return ()

    run, _ = _runner(tmp_path, ledger_tags=ledger)
    await _drain(run)
    ends: list[Any] = []

    async def end() -> None:
        with scope:
            await _end(run, ends, _net_stop(host, h.gate))

    async with anyio.create_task_group() as tg:
        tg.start_soon(end)
        if when == "mid-stop":
            assert await anyio.to_thread.run_sync(host.entered.wait, 10)
            scope.cancel()
            await anyio.sleep(0.05)  # the cancel is delivered while the stop is still joining
            host.release.set()
    assert host.finished == 1 and h.rig.guard.latch_calls == ["net_stop_unconfirmed: a thread did not join"]
    assert [v for v, _ in ends] == ["UNPROVEN"] and run.state == "ended"
