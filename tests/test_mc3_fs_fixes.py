"""MC-3 fix lane F3S: the as-built review's findings M3-1, M3-2, M3-3, m3-5, m3-6, m3-7, n3-2, n3-3, n3-4 for the stress runner.

Fakes only: no console, no real guard. Each test names its finding; each fails on the code before the fix.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.server.results import Reason, failed, ok, refused
from threeds_mcp.stress import fence as fence_mod
from threeds_mcp.stress import stoprules
from threeds_mcp.stress.entry import PUTS_NAME, STRESS_FOLDER, Server, StressOptions, put_files, run_stress
from threeds_mcp.stress.puts import PutJournal
from threeds_mcp.stress.runner import Schedule, StepRunner, StressEnv, SummaryWriter, run_ramp
from threeds_mcp.stress.stoprules import Readings
import dataclasses

from tests.test_mc3_stress_run import GOOD, FakeServer, go

def _sched(**kw: Any) -> Schedule:
    """A ``Schedule`` from tiny seconds (a field the code does not have yet is left out)."""
    names = {f.name for f in dataclasses.fields(Schedule)}
    return Schedule(**{k: v for k, v in kw.items() if k in names})


QUICK = _sched(step_s=0.15, status_s=0.02, raw_s=0.05, jpeg_s=0.07, get_s=0.5, stream_last_s=0.0, check_s=0.02, burst_s=0.1, drain_s=1.0)


def _env(call, **kw) -> StressEnv:
    async def bound() -> bool:
        return True

    return StressEnv(call=call, guard_bound=bound, sample=lambda: GOOD, **kw)


def _step(env: StressEnv, sched: Schedule = QUICK, ids=("n1",)):
    runner = StepRunner(env, stoprules.StopRules(GOOD.pressure, GOOD.swap_used_mb), sched, started_streams=set(), files={})
    return anyio.run(runner.run, "S1", list(ids))


# ---- M3-1: the link watch --------------------------------------------------------------------------------------------------------
def test_m3_1_a_console_with_no_good_status_for_over_the_limit_stops_the_step(monkeypatch):
    monkeypatch.setattr(stoprules, "LINK_DOWN_MAX_S", 0.05)

    async def call(cid, tool, args):
        return failed(Reason.INTERNAL, "link gone") if tool == "n3ds_status" else ok("fine")

    result = _step(_env(call), _sched(step_s=1.0, status_s=0.02, check_s=0.02, drain_s=1.0))
    assert result.stopped_by and "link of n1 was down" in result.stopped_by


def test_m3_1_the_servers_own_link_reading_stops_the_step_too():
    async def call(cid, tool, args):
        return ok("fine")

    result = _step(_env(call, link_down=lambda: {"n1": 31.0}))
    assert result.stopped_by and "n1" in result.stopped_by and "30 s" in result.stopped_by


def test_m3_1_the_summary_carries_the_link_gap_and_the_shot_time():
    async def call(cid, tool, args):
        return ok("fine", size=1)

    per = _step(_env(call)).summary["per_console"]["n1"]
    assert per["link_gap_max_s"] >= 0.0 and per["shot_p50_ms"] is not None and per["shot_p95_ms"] is not None


# ---- M3-2: no input through the runner's lease ---------------------------------------------------------------------------------
def test_m3_2_the_runners_screenshots_say_route_link():
    seen: list[dict[str, Any]] = []

    async def call(cid, tool, args):
        if tool == "n3ds_screenshot":
            seen.append(dict(args))
        return ok("fine")

    _step(_env(call))
    assert seen and all(args.get("route") == "link" for args in seen)


def test_m3_2_the_fence_refuses_a_screenshot_without_route_link():
    verdicts: list[bool] = []

    async def probe():
        fence = fence_mod.RunnerFence("mcstress-")
        for args in ({}, {"route": "auto"}, {"route": "stock"}, {"which": "both", "route": "link"}):
            fence.arm("n3ds_screenshot", args)
            verdicts.append((await fence.consume("n3ds_screenshot")).allowed)

    anyio.run(probe)
    assert verdicts == [False, False, False, True]


# ---- M3-3: a step ends by letting the calls in flight finish ----------------------------------------------------------------------
def test_m3_3_a_call_in_flight_at_the_step_end_is_not_cancelled():
    log: list[str] = []

    async def call(cid, tool, args):
        if tool != "n3ds_get":
            return ok("fine")
        log.append("start")
        try:
            await anyio.sleep(0.25)  # outlasts the 0.1 s step
        except BaseException:
            log.append("cancelled")
            raise
        log.append("done")
        return ok("fine", size=1)

    sched = _sched(step_s=0.1, status_s=0.02, raw_s=5.0, jpeg_s=5.0, get_s=0.01, stream_last_s=0.0, check_s=0.02, drain_s=2.0)
    env = _env(call, put_folder="/data/mine")
    runner = StepRunner(env, stoprules.StopRules(1, 100.0), sched, started_streams=set(), files={"n1": "/data/mine/x.bin"})
    result = anyio.run(runner.run, "S1", ["n1"])
    assert "cancelled" not in log and log[-1] == "done" and result.stopped_by is None


def test_m3_3_a_call_that_outlasts_the_drain_is_cut_and_stops_the_ramp():
    async def call(cid, tool, args):
        if tool == "n3ds_get":
            await anyio.sleep(5.0)
        return ok("fine")

    sched = _sched(step_s=0.1, status_s=0.02, raw_s=5.0, jpeg_s=5.0, get_s=0.01, stream_last_s=0.0, check_s=0.02, drain_s=0.1)
    runner = StepRunner(_env(call, put_folder="/data/mine"), stoprules.StopRules(1, 100.0), sched, started_streams=set(),
                        files={"n1": "/data/mine/x.bin"})
    result = anyio.run(runner.run, "S1", ["n1"])
    assert result.stopped_by and "still running" in result.stopped_by


def test_m3_3_a_latch_from_a_call_in_flight_at_the_end_keeps_the_next_step_from_starting(tmp_path):
    steps: list[str] = []

    async def call(cid, tool, args):
        if tool == "n3ds_get" and cid == "n1":
            await anyio.sleep(0.15)  # still running when S1's 0.1 s are up; it ends REFUSED LATCH_SET
            return refused(Reason.LATCH_SET, "latched")
        return ok("fine")

    sched = _sched(step_s=0.1, status_s=0.02, raw_s=5.0, jpeg_s=5.0, get_s=0.01, stream_last_s=0.0, check_s=1.0, drain_s=2.0)
    env = _env(call, put_folder="/data/mine")

    async def go_ramp():
        return await run_ramp(env, ["n1", "n2"], sched, SummaryWriter(tmp_path), started_streams=set(),
                              files={"n1": "/data/mine/a.bin", "n2": "/data/mine/b.bin"}, burst=False)

    ramp = anyio.run(go_ramp)
    steps = [s.step for s in ramp.steps]
    assert steps == ["S1"] and ramp.stopped_by and "LATCH_SET" in ramp.stopped_by


def test_m3_3_a_latch_refusal_mid_step_is_a_stop_reason():
    rules = stoprules.StopRules(1, 0.0)
    assert "LATCH_SET" in (rules.check(Readings(**{**GOOD.__dict__, "result_reasons": ("LATCH_SET",)})) or "")


# ---- m3-5: a refused put leaves nothing in the journal; --forget-journal ------------------------------------------------------------
def test_m3_5_a_refused_put_is_marked_done_so_it_never_blocks_the_next_start(tmp_path):
    journal = PutJournal(tmp_path / STRESS_FOLDER / PUTS_NAME, "mcstress-g1-")

    async def call(cid, tool, args):
        return refused(Reason.LATCH_SET, "latched") if cid == "n1" else ok("fine")

    server = Server(call=call, guard_hello=None, guard_bound=None, console_ids=["n1", "n2"], close=None)  # type: ignore[arg-type]
    remote, _ = anyio.run(put_files, server, journal, "/data/mine", "g1", tmp_path)
    assert list(remote) == ["n2"] and journal.pending() == [("n2", "/data/mine", "mcstress-g1-n2.bin")]


def _journal_with(tmp_path: Path) -> Path:
    path = tmp_path / STRESS_FOLDER / PUTS_NAME
    PutJournal(path, "mcstress-old-").record("n1", "/data/mine", "mcstress-old-n1.bin")
    return path


def test_m3_5_forget_journal_needs_a_tty_the_word_and_the_lock(tmp_path):
    from threeds_mcp.stress.entry import forget_journal

    path = _journal_with(tmp_path)
    out = io.StringIO()
    assert forget_journal(tmp_path, isatty=lambda fd: False, ask=lambda q: "forget", out=out) == 2 and path.read_text()
    assert forget_journal(tmp_path, isatty=lambda fd: True, ask=lambda q: "yes", out=io.StringIO()) == 2 and path.read_text()
    out = io.StringIO()
    assert forget_journal(tmp_path, isatty=lambda fd: True, ask=lambda q: "forget", out=out) == 0
    assert path.read_text() == "" and "mcstress-old-n1.bin" in out.getvalue()
    assert PutJournal(path, "x").pending() == []


def test_m3_5_forget_journal_refuses_while_a_run_holds_the_lock(tmp_path):
    from threeds_mcp.screens.video import heavy_lock
    from threeds_mcp.stress.entry import forget_journal

    path = _journal_with(tmp_path)
    with heavy_lock(tmp_path, "stress"):
        code = forget_journal(tmp_path, isatty=lambda fd: True, ask=lambda q: "forget", out=io.StringIO())
    assert code == 2 and path.read_text()


# ---- m3-7: the armed call belongs to its task -----------------------------------------------------------------------------------------
def test_m3_7_two_tasks_that_arm_before_either_consumes_both_get_through():
    fence = fence_mod.RunnerFence("mcstress-")
    verdicts: dict[str, bool] = {}

    async def one(tool: str, args: dict[str, Any]) -> None:
        fence.arm(tool, args)
        await anyio.sleep(0.01)  # the other task arms here
        verdicts[tool] = (await fence.consume(tool)).allowed

    async def main() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, "n3ds_status", {})
            tg.start_soon(one, "n3ds_get", {"path": "x"})

    anyio.run(main)
    assert verdicts == {"n3ds_status": True, "n3ds_get": True}


# ---- n3-2: the journal is emptied after a clean run -----------------------------------------------------------------------------------
def test_n3_2_a_clean_run_leaves_an_empty_journal(tmp_path):
    code, _ = go(tmp_path, FakeServer(ids=["n1"]))
    assert code == 0 and (tmp_path / STRESS_FOLDER / PUTS_NAME).read_text() == ""


def test_n3_2_a_name_that_could_not_be_deleted_stays_in_the_journal(tmp_path):
    fake = FakeServer(ids=["n1"], answers={"n3ds_rm": lambda c, a: failed(Reason.INTERNAL, "card busy")})
    code, _ = go(tmp_path, fake)
    assert code == 1 and PutJournal(tmp_path / STRESS_FOLDER / PUTS_NAME, "x").pending()


# ---- n3-4: streams stop after each passed step ----------------------------------------------------------------------------------------
def test_n3_4_a_stream_is_stopped_after_each_passed_step(tmp_path):
    fake = FakeServer(ids=["n1", "n2"])
    sched = _sched(step_s=0.3, status_s=0.02, raw_s=5.0, jpeg_s=5.0, get_s=5.0, stream_last_s=0.25, check_s=0.03, burst_s=0.1, drain_s=1.0)

    async def build(fence):
        fake.fence = fence
        return fake.server()

    code = run_stress(state=tmp_path, options=StressOptions(schedule=sched, burst=False, max_steps=2, bind_wait_s=1.0), build_server=build,
                      sample=lambda: GOOD, isatty=lambda fd: True, free_disk_gb=100.0, out=io.StringIO(), gid="g1")
    assert code == 0
    n1 = [c[1] for c in fake.calls if c[0] == "n1" and c[1] in ("n3ds_stream_start", "n3ds_stream_stop")]
    assert n1[:4] == ["n3ds_stream_start", "n3ds_stream_stop", "n3ds_stream_start", "n3ds_stream_stop"]


def test_cli_forget_journal_flag_calls_main_forget_journal(monkeypatch):
    """m3-5 wiring: `stress --forget-journal` runs main_forget_journal and never starts the ramp."""
    import threeds_mcp.stress.real as real
    from threeds_mcp import cli

    calls = []
    monkeypatch.setattr(real, "main_forget_journal", lambda: calls.append("forget") or 0)
    monkeypatch.setattr(real, "main_stress", lambda *a: calls.append("stress") or 0)
    assert cli.main(["stress", "--forget-journal"]) == 0
    assert calls == ["forget"]
