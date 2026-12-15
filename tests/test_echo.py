"""The echo-test driver (threeds_mcp/input/echo.py) against fakes; tests 10 to 12 of H2-GAPS 1.7 are in tests/link/test_echo_cli.py."""

from __future__ import annotations

import random
import re
from pathlib import Path

import pytest

from tests.fakes.echo import FakeClock, FakeEdges, FakeGuard, FakeLoad
from threeds_mcp.input import echo
from threeds_mcp.server import latchfiles

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def scenario(tmp_path: Path, *, seed: int = 11, guard: dict | None = None, load: dict | None = None, edges: dict | None = None,
                   input_state: int | None = 2, latched: str | None = None) -> tuple[echo.EchoReport, FakeGuard, list[str]]:
    clock = FakeClock()
    fguard = FakeGuard(clock, **(guard or {}))
    fload = FakeLoad(clock, **(load or {}))
    fedges = FakeEdges(clock, fguard, fload, random.Random(seed + 1), **(edges or {}))
    unknown: list[str] = []

    def on_unknown(reason: str) -> None:
        unknown.append(reason)
        latchfiles.write_pending(reason, tmp_path)

    report = await echo.run_echo(fguard, fedges.read, fload, rng=random.Random(seed), input_state=lambda: input_state,
                                 latched=lambda: latched, on_unknown=on_unknown, clock=clock.now, sleep=clock.sleep)  # fmt: skip
    return report, fguard, unknown


# 1
async def test_no_added_latency_with_drift_and_quantization_is_ok(tmp_path):
    report, _, _ = await scenario(tmp_path, edges={"drift_ppm": 150.0})
    assert report.kind == "OK" and report.exit_code == 0, report.message
    assert abs(report.added_ms) <= 3.0, report.added_ms
    assert report.load["rounds"] >= 1 and report.load["bytes"] == 8_294_400 * report.load["rounds"]


# 2
async def test_thirty_ms_added_fails_and_fifteen_passes(tmp_path):
    report, _, _ = await scenario(tmp_path, edges={"load_extra_ms": 30.0})
    assert (report.kind, report.code) == ("FAILED", "over_bound") and abs(report.added_ms - 30.0) <= 3.0, report
    report, _, _ = await scenario(tmp_path, edges={"load_extra_ms": 15.0})
    assert report.kind == "OK" and abs(report.added_ms - 15.0) <= 3.0, report


# 3
async def test_a_drift_of_400_ppm_is_fitted_not_averaged_in(tmp_path):
    report, _, _ = await scenario(tmp_path, edges={"drift_ppm": 400.0})
    assert report.kind == "OK" and abs(report.added_ms) <= 3.0, report
    assert abs(report.drift_ppm - 400.0) <= 60.0, report.drift_ppm  # a missing fit (a slope of 0) would read 0 here
    over, _, _ = await scenario(tmp_path, edges={"drift_ppm": 900.0})
    assert (over.kind, over.code) == ("FAILED", "clock_drift")


def test_the_fit_reads_a_400_ppm_slope():
    points = [(float(s), 7.0 + 400e-6 * s) for s in range(0, 90_000, 1500)]
    a, b = echo.fit_baseline(points)
    assert abs(b - 400e-6) < 1e-9 and abs(a - 7.0) < 1e-6


# 4a: the baseline check (H2-GAPS 1.2); each arm of it fails the run alone
def _phases_with_a_shifted_part(shifted_a: int) -> dict[str, list[echo.Sample]]:
    """A, L and B on a clean 12 ms baseline, except that the first ``shifted_a`` presses of A are 10 ms late (a step the line cannot follow)."""
    mk = lambda ph, n, t0, extra: [echo.Sample(ph, i, t0 + i * 400.0, 5e6 + t0 + i * 400.0 + 12.0 + extra(i)) for i in range(n)]  # noqa: E731
    return {"A": mk("A", 30, 1000.0, lambda i: 10.0 if i < shifted_a else 0.0), "L": mk("L", 24, 20000.0, lambda i: 0.0),
            "B": mk("B", 30, 40000.0, lambda i: 0.0)}  # fmt: skip


def test_a_baseline_whose_a_and_b_medians_differ_is_unstable():
    verdict = echo.judge(_phases_with_a_shifted_part(21))
    assert (verdict.kind, verdict.code) == ("FAILED", "baseline_unstable"), verdict
    assert abs(verdict.stats["A"]["median_ms"] - verdict.stats["B"]["median_ms"]) > echo.BASELINE_SHIFT_MS
    assert echo.judge(_phases_with_a_shifted_part(0)).kind == "OK"  # the same data without the shift passes


async def test_a_much_slower_b_phase_ends_clock_drift(tmp_path):
    # a step over DRIFT_LIMIT_PPM x (B - A) reads as a drift above the limit, so it ends clock_drift (or baseline_unstable)
    report, _, _ = await scenario(tmp_path, edges={"phase_extra": {"B": 40.0}})
    assert report.kind == "FAILED" and report.code in ("clock_drift", "baseline_unstable"), report


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
async def test_a_small_b_step_cannot_hide_a_real_load_penalty(tmp_path, seed):
    # B is 15 ms late: the A-B line absorbs it as slope, so L reads about 18 ms and the plain line would pass a true 25 ms penalty
    report, _, _ = await scenario(tmp_path, seed=seed, edges={"phase_extra": {"B": 15.0}, "load_extra_ms": 25.0})
    assert report.kind != "OK", report
    assert (report.kind, report.code) == ("FAILED", "over_bound") and report.step_ms > 0.0, report


async def test_a_clean_43_ppm_run_with_a_12_ms_load_stays_ok(tmp_path):
    for seed in (1, 2, 3):
        report, _, _ = await scenario(tmp_path, seed=seed, edges={"drift_ppm": 43.0, "load_extra_ms": 12.0})
        assert report.kind == "OK", report
        assert 0.0 <= report.step_ms < 8.0 and "step_ms" in report.message


async def test_a_scattered_baseline_is_unstable(tmp_path):
    report, _, _ = await scenario(tmp_path, edges={"jitter_ms": 60.0})
    assert (report.kind, report.code) == ("FAILED", "baseline_unstable"), report


def test_a_press_paired_with_a_far_edge_is_a_pairing_failure():
    phases = _phases_with_a_shifted_part(0)
    phases["L"][3].edge_ms += 300.0  # a stray edge shifted the pairing
    verdict = echo.judge(phases)
    assert (verdict.kind, verdict.code) == ("FAILED", "pairing"), verdict


async def test_a_load_penalty_over_150_ms_is_over_bound_not_pairing(tmp_path):
    report, _, _ = await scenario(tmp_path, edges={"load_extra_ms": 200.0})
    assert (report.kind, report.code) == ("FAILED", "over_bound") and report.added_ms > 150.0, report


# 4
async def test_a_dropped_press_an_extra_edge_and_a_replaced_log(tmp_path):
    lost, _, _ = await scenario(tmp_path, edges={"drop_press": 5})
    assert (lost.kind, lost.code) == ("FAILED", "press_lost")
    extra, _, _ = await scenario(tmp_path, edges={"extra_edge_after": 5})
    assert (extra.kind, extra.code) == ("FAILED", "edge_count")
    replaced, _, _ = await scenario(tmp_path, edges={"replace_at_read": 3})
    assert (replaced.kind, replaced.code) == ("FAILED", "log_replaced")
    quiet, _, _ = await scenario(tmp_path, edges={"drop_press": 0})
    assert (quiet.kind, quiet.code) == ("FAILED", "no_input")  # the warm-up press left no edge


# 4b: reads are 1 precheck, 2 after W, 3 after A, 4 after L, 5 after B
async def _reads(tmp_path: Path, **edges) -> tuple[echo.EchoReport, FakeEdges]:  # noqa: ANN003
    clock = FakeClock()
    guard, load = FakeGuard(clock), FakeLoad(clock)
    fedges = FakeEdges(clock, guard, load, random.Random(12), **edges)
    report = await echo.run_echo(guard, fedges.read, load, rng=random.Random(11), input_state=lambda: 2, latched=lambda: None,
                                 on_unknown=lambda _r: None, clock=clock.now, sleep=clock.sleep)  # fmt: skip
    return report, fedges


async def test_a_short_read_gets_one_more_look_after_another_flush_wait(tmp_path):
    report, edges = await _reads(tmp_path, stale_read=3)  # the log after A misses its last edge on the first read
    assert report.kind == "OK", report
    assert edges.reads == 6  # 5 as usual plus the one more look
    lost, edges = await _reads(tmp_path, drop_press=5)  # really lost: still press_lost, after exactly one more look
    assert (lost.kind, lost.code) == ("FAILED", "press_lost") and edges.reads == 4


async def test_too_many_edges_are_never_read_again(tmp_path):
    report, edges = await _reads(tmp_path, extra_edge_after=5)
    assert (report.kind, report.code) == ("FAILED", "edge_count") and edges.reads == 3


# 5
@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"edges": {"missing": "no_edges_log"}}, "no_edges_log"),
        ({"edges": {"missing": "debugger_off"}}, "debugger_off"),
        ({"input_state": 0}, "input_off"),
        ({"input_state": None}, "input_unreadable"),
        ({"guard": {"bound": False}}, "not_bound"),
        ({"guard": {"reachable": False}}, "guard_absent"),
        ({"latched": "echo-test: play_lost"}, "latched"),
        ({"load": {"unavailable": "FS_STAT said UNSUPPORTED"}}, "load_unavailable"),
    ],
)
async def test_each_precondition_refuses_and_sends_nothing(tmp_path, kw, code):
    report, guard, unknown = await scenario(tmp_path, **kw)
    assert (report.kind, report.code, report.exit_code) == ("REFUSED", code, 2)
    assert guard.plays == [] and unknown == []


# 6: a play is lost in A (the 5th good press, after the warm-up) and in L (the load thread is running)
@pytest.mark.parametrize("lost_at", [5, 1 + echo.PRESSES + 3])
async def test_a_lost_play_is_unknown_latches_and_nothing_follows(tmp_path, lost_at):
    clock = FakeClock()
    guard, load = FakeGuard(clock, lost_at=lost_at), FakeLoad(clock)
    edges = FakeEdges(clock, guard, load, random.Random(12))
    unknown: list[str] = []

    def on_unknown(reason: str) -> None:
        unknown.append(reason)
        latchfiles.write_pending(reason, tmp_path)

    report = await echo.run_echo(guard, edges.read, load, rng=random.Random(11), input_state=lambda: 2, latched=lambda: None,
                                 on_unknown=on_unknown, clock=clock.now, sleep=clock.sleep)  # fmt: skip
    assert (report.kind, report.code, report.exit_code) == ("UNKNOWN", "play_lost", 3)
    assert len(guard.plays) == lost_at and guard.calls == lost_at + 1  # the lost play is the last call: nothing is played after it
    assert edges.reads <= 3  # and no phase read after it
    assert unknown == ["echo-test: play_lost"] and latchfiles.read_latch(tmp_path) == "echo-test: play_lost"
    assert (lost_at < 1 + echo.PRESSES) == (not load.rounds)  # in A no load had started; in L one was running
    failed, _, none = await scenario(tmp_path / "x", guard={"not_ok": True})
    assert (failed.kind, failed.code) == ("FAILED", "play_failed") and none == []


# 7
async def test_a_load_failing_mid_phase_and_a_load_too_short(tmp_path):
    report, _, _ = await scenario(tmp_path, load={"fail_after_ms": 3000.0})
    assert (report.kind, report.code) == ("FAILED", "load_failed")
    short, _, _ = await scenario(tmp_path, load={"round_ms": 1500.0})
    assert (short.kind, short.code) == ("FAILED", "too_few_load_presses")
    assert short.load["rounds"] == echo.MAX_LOAD_ROUNDS


# 8
async def test_a_press_outside_the_load_window_is_not_counted_in_l(tmp_path):
    seen_dropped = 0
    for seed in range(1, 9):
        clock = FakeClock()
        guard, load = FakeGuard(clock), FakeLoad(clock, round_ms=6000.0)
        edges = FakeEdges(clock, guard, load, random.Random(seed))
        report = await echo.run_echo(guard, edges.read, load, rng=random.Random(seed), input_state=lambda: 2, latched=lambda: None,
                                     on_unknown=lambda _r: None, clock=clock.now, sleep=clock.sleep)  # fmt: skip
        windows = [(h.first_ms, h.end_ms - echo.LOAD_TAIL_MS) for h in load.rounds]
        in_l = [r for r in report.rows if r.phase == "L"]
        assert all(any(lo <= r.sent_ms <= hi for lo, hi in windows) for r in in_l)
        assert not any(any(lo <= r.sent_ms <= hi for lo, hi in windows) for r in report.dropped)
        seen_dropped += len(report.dropped)
    assert seen_dropped > 0, "some press in flight at a round's end must have been left out of L"


# 9
def test_parse_down_edges_ignores_half_lines_other_keys_and_up_edges():
    data = b"ms,frame,input,edge\n10,1,X,down\n20,2,X,up\n30,3,A,down\n40,4,X,down\n50,5,X,do"
    assert echo.parse_down_edges(data, "X") == [10, 40]
    assert echo.parse_down_edges(b"10,1,X,down\nxx,2,X,down\n", "X") == [10]


def test_the_edges_path_is_the_test_apps_log_dir():
    source = (ROOT / "testapp" / "source" / "main.c").read_text()
    # LOG_DIR is MCP_LOG_DIR since the fixture build (K11-FIXTURE): the release value is appident.h's #else branch.
    assert re.search(r"#define LOG_DIR MCP_LOG_DIR\b", source)
    ident = (ROOT / "testapp" / "source" / "appident.h").read_text()
    release = ident.split("#else", 1)[1].split("#endif", 1)[0]
    log_dir = re.search(r'#define MCP_LOG_DIR "sdmc:([^"]+)"', release)
    assert log_dir is not None and echo.EDGES_PATH == log_dir.group(1) + "/edges.csv"
    from tests.fakes.manifests import TESTAPP  # noqa: PLC0415

    manifest_edges = next(p for p in TESTAPP.logs if p.endswith("/edges.csv"))
    assert manifest_edges == "sdmc:" + echo.EDGES_PATH  # what input.tools._edges_path reads
