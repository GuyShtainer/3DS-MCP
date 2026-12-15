"""MC-3 part 3: the stress runner's entry point and ramp over a fake server and a fake guard (no console, no real guard, no sysctl).

The heavy lock is a real flock in a temp folder; the fence is the real ``RunnerFence``; everything else is injected.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.stress import fence as fence_mod
from threeds_mcp.stress.entry import Server, StressOptions, run_stress
from threeds_mcp.stress.puts import PREFIX_FORMAT, PutJournal
from threeds_mcp.stress.runner import Schedule
from threeds_mcp.stress.stoprules import Readings

TINY = Schedule(step_s=0.4, status_s=0.02, raw_s=0.1, jpeg_s=0.15, get_s=0.2, stream_last_s=0.15, check_s=0.03, burst_s=0.2)
GOOD = Readings(now_s=0.0, load1=1.0, cores=8, pressure=1, swap_used_mb=100.0, swap_free_mb=4096.0, server_rss_mb=200.0)


class FakeServer:
    """Records every call; ``answers`` maps a tool to a function (console, args) -> ToolResult. The guard's binding is a list of answers."""

    def __init__(self, ids=("n1", "n2"), answers=None, bound=None, fence=None):
        self.ids = list(ids)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.answers = answers or {}
        self.bound_after = bound  # None: always bound; n: bound for the first n answers, then not
        self.bound_asked = 0
        self.fence = fence
        self.closed = False
        self.hello_ok = True
        self.on_call = None

    async def call(self, console, tool, args):
        if self.fence is not None and tool in fence_mod.ALLOWED_TOOLS:
            self.fence.arm(tool, args)
            verdict = await self.fence.consume(tool)
            if not verdict.allowed:
                return refused(Reason.FENCE_NO_RECORD, verdict.reason)
        self.calls.append((console, tool, dict(args)))
        if self.on_call:
            self.on_call(console, tool, args)
        await anyio.sleep(0)
        return self.answers.get(tool, lambda c, a: ok("fine"))(console, args)

    async def hello(self):
        return self.hello_ok

    async def bound(self):
        self.bound_asked += 1
        return self.bound_after is None or self.bound_asked <= self.bound_after

    async def close(self):
        self.closed = True

    def server(self) -> Server:
        return Server(call=self.call, guard_hello=self.hello, guard_bound=self.bound, console_ids=self.ids, close=self.close)

    def tools(self, tool):
        return [c for c in self.calls if c[1] == tool]


def go(tmp_path: Path, fake: FakeServer, *, folder: str = "/data/mine", isatty=lambda fd: True, also_busy=lambda: None, gid="g1", options=None,
       sample=lambda: GOOD, burst=False) -> tuple[int, str]:
    async def build(fence):
        fake.fence = fence
        return fake.server()

    out = io.StringIO()
    options = options or StressOptions(folder=folder, schedule=TINY, burst=burst, bind_wait_s=1.0)
    code = run_stress(state=tmp_path, options=options, build_server=build, sample=sample, isatty=isatty, also_busy=also_busy, free_disk_gb=100.0,
                      out=out, gid=gid)
    return code, out.getvalue()


def summary(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "stress" / "summary.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


# ---- step 1: the TTY and the lock --------------------------------------------------------------------------------------------------
def test_no_tty_refuses_before_any_lock_or_server(tmp_path):
    fake = FakeServer()
    code, text = go(tmp_path, fake, isatty=lambda fd: False)
    assert code == 2 and "terminal" in text
    assert fake.calls == [] and not (tmp_path / "budget" / "heavy.lock").exists()


def test_a_held_heavy_lock_refuses_and_names_the_holder(tmp_path):
    fake = FakeServer()
    with heavy_lock(tmp_path, "n3ds_emu_vs_hw", "n2"):
        code, text = go(tmp_path, fake)
    assert code == 2 and "another heavy job holds the Mac" in text and "n3ds_emu_vs_hw" in text and "console n2" in text
    assert fake.calls == [] and not fake.closed


def test_another_heavy_job_seen_refuses_to_start(tmp_path):
    fake = FakeServer()
    code, text = go(tmp_path, fake, also_busy=lambda: "pytest is running")
    assert code == 2 and "pytest is running" in text and fake.calls == []


def test_the_lock_is_free_again_after_the_run(tmp_path):
    fake = FakeServer(ids=["n1"])
    assert go(tmp_path, fake, options=StressOptions(schedule=TINY, burst=False, max_steps=1, bind_wait_s=1.0))[0] == 0
    with heavy_lock(tmp_path, "next"):  # would raise Refused if the runner still held it
        pass


def test_the_runners_fence_refuses_any_other_tool(tmp_path):
    fake = FakeServer(ids=["n1"])
    seen: list[ToolResult] = []

    async def build(fence):
        fake.fence = fence
        return fake.server()

    async def probe():
        fence = fence_mod.RunnerFence("mcstress-")
        fake.fence = fence
        fence.arm("n3ds_press", {})
        verdict = await fence.consume("n3ds_press")
        seen.append(failed(Reason.INTERNAL, "") if verdict.allowed else refused(Reason.FENCE_NO_RECORD, verdict.reason))

    anyio.run(probe)
    assert seen[0].reason is Reason.FENCE_NO_RECORD


# ---- the mix and the cleanup --------------------------------------------------------------------------------------------------------
def test_a_clean_ramp_runs_the_mix_and_ends_with_the_cleanup_in_order(tmp_path):
    fake = FakeServer()
    order: list[str] = []
    fake.on_call = lambda c, t, a: order.append(t)
    code, text = go(tmp_path, fake, burst=True)
    assert code == 0, text
    lines = summary(tmp_path)
    assert [line["step"] for line in lines] == ["S1", "S2", "burst", "end"]  # one line per step, the end line last
    kinds = {c[1] for c in fake.calls}
    assert {"n3ds_status", "n3ds_screenshot", "n3ds_put", "n3ds_get", "n3ds_stream_start", "n3ds_stream_stop", "n3ds_neutral", "n3ds_rm"} <= kinds
    assert order.index("n3ds_neutral") < order.index("n3ds_rm")  # neutral before the files go
    assert order[-1] == "n3ds_rm" or "n3ds_rm" in order[-4:]
    assert {c[0] for c in fake.tools("n3ds_stream_start")} <= {"n1", "n2"} and fake.closed
    assert sorted(c[0] for c in fake.tools("n3ds_rm")) == ["n1", "n2"]  # exactly the two names it put


def test_the_summary_line_shape(tmp_path):
    fake = FakeServer(ids=["n1"])
    go(tmp_path, fake, options=StressOptions(folder="/data/mine", schedule=TINY, burst=False, max_steps=1, bind_wait_s=1.0))
    line = summary(tmp_path)[0]
    assert set(line) >= {"step", "consoles", "ran_s", "stopped_by", "results", "per_console", "load_max", "server_rss_max_mb", "at"}
    assert line["step"] == "S1" and line["consoles"] == ["n1"] and line["stopped_by"] is None
    per = line["per_console"]["n1"]
    assert set(per) == {"calls", "status_p50_ms", "status_p95_ms", "shots_ok", "shot_p50_ms", "shot_p95_ms", "link_gap_max_s", "gets_ok", "get_bytes"}
    assert per["calls"]["n3ds_status"]["OK"] > 3 and per["shots_ok"] >= 2 and per["status_p50_ms"] is not None
    assert line["results"]["OK"] >= per["calls"]["n3ds_status"]["OK"]
    assert summary(tmp_path)[-1]["step"] == "end"
    assert "10.0.0" not in json.dumps(line)  # no address


def test_every_put_is_journalled_with_fsync_before_it_goes(tmp_path):
    fake = FakeServer(ids=["n1"])
    seen: list[list[tuple[str, str, str]]] = []
    journal = PutJournal(tmp_path / "stress" / "puts.jsonl", "mcstress-g1-")
    fake.on_call = lambda c, t, a: seen.append(journal.pending()) if t == "n3ds_put" else None
    go(tmp_path, fake, options=StressOptions(folder="/data/mine", schedule=TINY, burst=False, max_steps=1, bind_wait_s=1.0))
    assert seen and seen[0] == [("n1", "/data/mine", "mcstress-g1-n1.bin")]  # the name was already on disk when the put ran
    assert journal.pending() == []  # and the cleanup marked it deleted


# ---- the stop rules at the runner level ---------------------------------------------------------------------------------------------
def test_losing_the_guard_binding_stops_the_step_and_the_ramp(tmp_path):
    fake = FakeServer(bound=3)  # the wait_bound check and two monitor checks pass, then the binding is gone
    code, text = go(tmp_path, fake, burst=True)
    lines = summary(tmp_path)
    assert code == 1 and "GUARD_NOT_BOUND" in text
    assert lines[0]["step"] == "S1" and "GUARD_NOT_BOUND" in lines[0]["stopped_by"]
    assert [x["step"] for x in lines] == ["S1", "end"]  # the ramp stopped at the step; S2 and the burst never ran
    assert lines[-1]["stopped_by"] and fake.tools("n3ds_neutral")  # the cleanup still sent neutral


def test_a_lease_none_result_stops_the_step(tmp_path):
    fake = FakeServer(answers={"n3ds_screenshot": lambda c, a: refused(Reason.LEASE_NONE, "no lease")})
    code, _ = go(tmp_path, fake)
    assert code == 1 and "LEASE_NONE" in summary(tmp_path)[0]["stopped_by"]


def test_an_unknown_result_stops_the_step_and_is_counted(tmp_path):
    fake = FakeServer(answers={"n3ds_get": lambda c, a: unknown(Reason.LINK_UNSETTLED, "no reply")})
    code, text = go(tmp_path, fake)
    first = summary(tmp_path)[0]
    assert code == 1 and "UNKNOWN" in first["stopped_by"] and first["results"].get("UNKNOWN", 0) >= 1
    assert [x["step"] for x in summary(tmp_path)] == ["S1", "end"]


def test_a_reader_that_cannot_read_stops_the_step(tmp_path):
    state = {"n": 0}

    def sample():
        state["n"] += 1
        if state["n"] > 3:  # the start check, the ramp start and the step start pass
            raise ValueError("vm.loadavg is unreadable")
        return GOOD

    code, _ = go(tmp_path, FakeServer(), sample=sample)
    assert code == 1 and "could not be read" in summary(tmp_path)[0]["stopped_by"]


def test_q_stops_the_step(tmp_path):
    out = io.StringIO()

    async def build(fence):
        fake = FakeServer(ids=["n1"], fence=fence)
        return fake.server()

    code = run_stress(state=tmp_path, options=StressOptions(schedule=TINY, bind_wait_s=1.0), build_server=build, sample=lambda: GOOD,
                      isatty=lambda fd: True, free_disk_gb=100.0, out=out, quit_pressed=lambda: True, gid="g1")
    assert code == 1 and "Guy pressed q" in summary(tmp_path)[0]["stopped_by"]


def test_an_unbound_guard_never_lets_the_ramp_start(tmp_path):
    fake = FakeServer(bound=0)
    code, text = go(tmp_path, fake, options=StressOptions(folder="/data/mine", schedule=TINY, bind_wait_s=0.05))
    assert code == 2 and "did not bind" in text and fake.tools("n3ds_put") == [] and fake.tools("n3ds_status") == []


# ---- step 3: a killed run's journal ---------------------------------------------------------------------------------------------------
def test_a_killed_runs_journal_is_cleaned_on_start_and_a_foreign_name_never_deleted(tmp_path):
    old = PutJournal(tmp_path / "stress" / "puts.jsonl", "mcstress-old-")
    old.record("n1", "/data/mine", "mcstress-old-n1.bin")
    old.record("n2", "/data/mine", "mcstress-old-n2.bin")
    with (tmp_path / "stress" / "puts.jsonl").open("a") as fh:  # a hand-edited or damaged journal: a name that is not the runner's
        fh.write(json.dumps({"console": "n1", "folder": "/data/mine", "name": "holiday-photo.jpg"}) + "\n")
        fh.write(json.dumps({"console": "n1", "folder": "/data/mine", "name": "mcstress-../x"}) + "\n")
        fh.write('{"console": "n1", "fol')  # a torn last line
    fake = FakeServer(ids=["n1", "n2"])
    code, _ = go(tmp_path, fake, options=StressOptions(schedule=TINY, burst=False, max_steps=1, bind_wait_s=1.0), gid="g2")
    assert code == 0
    removed = [(c[0], c[2]["path"]) for c in fake.tools("n3ds_rm")]
    assert removed == [("n1", "/data/mine/mcstress-old-n1.bin"), ("n2", "/data/mine/mcstress-old-n2.bin")]
    assert not any("holiday" in p or ".." in p for _, p in removed)
    first_status = next(i for i, c in enumerate(fake.calls) if c[1] == "n3ds_status")
    assert [c[1] for c in fake.calls[:first_status]].count("n3ds_rm") == 2  # before the first step


def test_a_name_that_cannot_be_deleted_stops_the_start_and_stays_in_the_journal(tmp_path):
    old = PutJournal(tmp_path / "stress" / "puts.jsonl", "mcstress-old-")
    old.record("n1", "/data/mine", "mcstress-old-n1.bin")
    fake = FakeServer(ids=["n1"], answers={"n3ds_rm": lambda c, a: failed(Reason.INTERNAL, "card busy")})
    code, text = go(tmp_path, fake)
    assert code == 2 and "mcstress-old-n1.bin" in text and fake.tools("n3ds_status") == []
    assert old.pending() == [("n1", "/data/mine", "mcstress-old-n1.bin")]


def test_the_fence_lets_concurrent_armed_calls_through():
    f = fence_mod.RunnerFence("mcstress-")
    verdicts: list[bool] = []

    async def one(tool):
        f.arm(tool, {"route": "link"})
        verdicts.append((await f.consume(tool)).allowed)

    async def main():
        async with anyio.create_task_group() as tg:
            for tool in ("n3ds_screenshot", "n3ds_get", "n3ds_status"):
                tg.start_soon(one, tool)

    anyio.run(main)
    assert verdicts == [True, True, True]


def test_the_result_classes_are_the_ones_the_runner_counts():
    assert {c.value for c in ResultClass} == {"OK", "REFUSED", "FAILED", "UNKNOWN"} and PREFIX_FORMAT.format(gid="x") == "mcstress-x-"
