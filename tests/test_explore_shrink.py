"""The shrinker against the pure monkey oracle (B2 plan section 8, lane X2). No console, no real time."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from tests.fakes.clock import FakeClock
from tests.fakes.monkey_oracle import (
    OTHER_SIGNATURE,
    SIGNATURE,
    Elem,
    MonkeyOracle,
    fold_gaps,
    make_log,
    start_ms,
)
from threeds_mcp.explore import shrink as sh

BIG = 10**6


def _test_for(oracle: MonkeyOracle):
    async def test(cand):
        out = await oracle.replay(cand)
        if out.unknown:
            return sh.unknown("an unknown child")
        return sh.REPRODUCED if out.signature == SIGNATURE else sh.OTHER

    return test


def _run(items, oracle, *, max_replays=BIG, shrink_s=1e9, tries=1, confirm=(1, 1), keep_time=fold_gaps, **kw):
    budget = sh.ShrinkBudget(max_replays, shrink_s)
    return asyncio.run(
        sh.shrink(items, _test_for(oracle), budget=budget, tries=tries, confirm=confirm, keep_time=keep_time, **kw)
    )


def test_300_elements_hiding_4_shrink_to_exactly_4():
    trigger = [17, 101, 190, 288]
    oracle = MonkeyOracle(trigger)
    res = _run(make_log(300), oracle, max_replays=120)
    assert [it.tag for it in res.items] == trigger
    assert res.stopped_by == sh.STOP_DONE and res.confirmed
    assert res.replays == len(oracle.calls) <= 120
    assert res.replays == PINNED_300_REPLAYS


# Measured once (lane X2, 2026-12-15) with tries 1, confirm (1, 1), keep-time folding; must stay at or under 120.
PINNED_300_REPLAYS = 108


def test_1_of_30_shrinks_to_1_inside_console_defaults():
    for pos in (0, 7, 29):
        oracle = MonkeyOracle([pos])
        res = _run(make_log(30), oracle, max_replays=40, shrink_s=900, tries=2, confirm=sh.CONSOLE_CONFIRM)
        assert [it.tag for it in res.items] == [pos]
        assert res.stopped_by == sh.STOP_DONE
        assert res.replays <= 40


def test_keep_time_preserves_survivor_t_ms():
    log = [Elem(tag=i, gap_ms=300 + 17 * i, dur_ms=50 + i) for i in range(40)]
    trigger = [5, 22, 39]
    res = _run(log, MonkeyOracle(trigger))
    assert [it.tag for it in res.items] == trigger
    for k, tag in enumerate(trigger):
        assert start_ms(res.items, k) == start_ms(log, tag)


def test_best_log_reproduces_at_every_budget_stop():
    trigger = [3, 9, 20]
    log = make_log(24)
    full = _run(log, MonkeyOracle(trigger), confirm=(2, 2)).replays
    seen_stops = set()
    for limit in range(1, full + 2):
        oracle = MonkeyOracle(trigger)
        res = _run(log, oracle, max_replays=limit, confirm=(2, 2))
        assert res.replays <= limit
        seen_stops.add(res.stopped_by)
        if res.confirmed:
            assert oracle.reproduces(res.items)
        else:
            assert res.stopped_by == sh.STOP_BUDGET_UNCONFIRMED and res.items == log
    assert seen_stops == {sh.STOP_BUDGET, sh.STOP_BUDGET_UNCONFIRMED, sh.STOP_DONE}


def test_flaky_ends_reproducing_or_not_reproducible():
    log = make_log(20)
    outcomes = set()
    for seed in range(25):
        oracle = MonkeyOracle([4, 13], flaky=0.55, seed=seed)
        res = _run(log, oracle, tries=2, confirm=sh.CONSOLE_CONFIRM)
        outcomes.add(res.stopped_by)
        if res.stopped_by == sh.STOP_NOT_REPRODUCIBLE:
            assert res.items == log and not res.confirmed
        else:
            assert res.stopped_by == sh.STOP_DONE and oracle.reproduces(res.items)
    assert outcomes <= {sh.STOP_DONE, sh.STOP_NOT_REPRODUCIBLE}
    never = _run(log, MonkeyOracle([4, 13], flaky=0.0), tries=2, confirm=sh.CONSOLE_CONFIRM)
    assert never.stopped_by == sh.STOP_NOT_REPRODUCIBLE and never.items == log


def test_unknown_outcome_stops_at_once_with_checkpoint():
    oracle = MonkeyOracle([2, 11], unknown_at=6)
    saved = []
    res = _run(make_log(16), oracle, checkpoint=lambda st: saved.append(replace(st)))
    assert res.stopped_by == sh.STOP_LATCHED and res.detail == "an unknown child"
    assert len(oracle.calls) == 6, "nothing is sent after the UNKNOWN"
    assert saved and saved[-1].replays == 6
    assert saved[-1].confirmed and oracle.reproduces(saved[-1].items)


def test_resume_from_checkpoint_equals_uninterrupted():
    trigger = [8, 40, 41, 77]
    log = make_log(90)
    whole = _run(log, MonkeyOracle(trigger))
    for cut in (1, 5, 13):
        oracle = MonkeyOracle(trigger)
        last = []
        first = _run(log, oracle, max_replays=cut, checkpoint=last.append)
        assert first.stopped_by in (sh.STOP_BUDGET, sh.STOP_BUDGET_UNCONFIRMED)
        state = last[-1]
        assert state.replays == first.replays
        second = _run(log, oracle, resume=state)
        assert second.items == whole.items and second.stopped_by == sh.STOP_DONE
        assert second.replays == len(oracle.calls)
        assert len({c for c in oracle.calls}) == len(oracle.calls) or cut == 1  # the cache holds across the resume


def test_cache_never_replays_a_candidate():
    oracle = MonkeyOracle([6, 30, 31])
    res = _run(make_log(50), oracle)
    assert res.stopped_by == sh.STOP_DONE
    cands = oracle.calls[1:]  # the first call is the confirm of the whole cut log
    assert len(set(cands)) == len(cands)


def test_no_replay_starts_when_estimate_exceeds_time_left():
    oracle = MonkeyOracle([1])
    res = _run(make_log(10), oracle, shrink_s=100, estimate=lambda cand: 100.0)
    assert oracle.calls == [] and res.stopped_by == sh.STOP_BUDGET_UNCONFIRMED
    clock = FakeClock()
    slow = MonkeyOracle([1, 5], advance=clock.advance, replay_s=30.0)
    budget = sh.ShrinkBudget(1000, 100, clock=clock.mono)
    res = asyncio.run(sh.shrink(make_log(10), _test_for(slow), budget=budget, confirm=(1, 1), estimate=lambda c: 30.0))
    assert len(slow.calls) == 3, "starts at 100, 70 and 40 s left (36 s needed), not at 10"
    assert res.stopped_by == sh.STOP_BUDGET and res.wall_s <= 100 and res.confirmed
    assert slow.reproduces(res.items)


def test_budget_in_confirm_is_unconfirmed():
    log = make_log(12)
    res = _run(log, MonkeyOracle([3]), max_replays=1, confirm=sh.CONSOLE_CONFIRM)
    assert res.stopped_by == sh.STOP_BUDGET_UNCONFIRMED
    assert not res.confirmed and res.items == log and res.replays == 1


def _compress_state(items):
    return sh.ShrinkState(items=items, confirmed=True, phase="compress")


def test_compress_then_at_most_8_halvings():
    gaps = sh.GapOps(get=lambda e: e.gap_ms, put=lambda e, g: Elem(e.tag, g, e.dur_ms))
    items = [Elem(t, gap_ms=6400) for t in (1, 2, 3)]
    free = _run(items, MonkeyOracle([1, 2, 3]), gaps=gaps, resume=_compress_state(items))
    assert [it.gap_ms for it in free.items] == [100, 100, 100] and free.replays == 1
    oracle = MonkeyOracle([1, 2, 3], need_gap={2: 800})
    res = _run(items, oracle, gaps=gaps, resume=_compress_state(items))
    assert res.replays <= 1 + sh.TRIM_MAX
    assert oracle.reproduces(res.items)
    assert next(it for it in res.items if it.tag == 2).gap_ms >= 800
    assert sum(it.gap_ms for it in res.items) < 3 * 6400


def test_a_named_stop_from_a_replay_ends_the_shrink_and_passes_through():
    calls = []

    async def test(cand):
        calls.append(len(cand))
        return sh.stop("stuck_stop", "a fault mid-replay") if len(calls) == 3 else sh.REPRODUCED

    res = asyncio.run(sh.shrink(make_log(20), test, budget=sh.ShrinkBudget(BIG, 1e9), confirm=(1, 1)))
    assert res.stopped_by == "stuck_stop" and res.detail == "a fault mid-replay" and len(calls) == 3
    assert res.confirmed and len(res.items) < 20


def test_simplify_replaces_an_item_with_a_simpler_one():
    log = [Elem(t, dur_ms=400) for t in range(5)]
    oracle = MonkeyOracle([2])
    res = _run(log, oracle, simplify=lambda e: [Elem(e.tag, e.gap_ms, 100)] if e.dur_ms > 100 else [])
    assert [it.tag for it in res.items] == [2] and res.items[0].dur_ms == 100


def test_the_shrinker_never_imports_the_explore_model():
    src = sh.__file__
    with open(src, encoding="utf-8") as fh:
        text = fh.read()
    assert "import model" not in text and "explore.model" not in text and "from .model" not in text
    assert OTHER_SIGNATURE != SIGNATURE


def test_a_max_replays_stop_stays_budget_and_names_the_knob():
    res = _run(make_log(40), MonkeyOracle([5, 20]), max_replays=6)
    assert res.stopped_by == sh.STOP_BUDGET and res.confirmed and "max_replays" in res.detail and "6" in res.detail
    timed = _run(make_log(10), MonkeyOracle([1]), shrink_s=100, estimate=lambda cand: 100.0)
    assert "shrink_s" in timed.detail


def test_a_time_stop_names_the_call_total_when_that_was_the_cap():
    """B2 fix C m5: the budget's time cap may be the call's total, where raising shrink_s does nothing."""
    budget = sh.ShrinkBudget(BIG, 100, time_knob="the call's total budget ran out")
    res = asyncio.run(sh.shrink(make_log(10), _test_for(MonkeyOracle([1])), budget=budget, confirm=(1, 1), estimate=lambda cand: 100.0))
    assert "the call's total budget ran out" in res.detail and "shrink_s" not in res.detail


def test_resuming_a_not_reproducible_shrink_reports_not_reproducible():
    log = make_log(12)
    saved: list = []
    first = _run(log, MonkeyOracle([3], flaky=0.0), checkpoint=lambda st: saved.append(replace(st)))
    assert first.stopped_by == sh.STOP_NOT_REPRODUCIBLE
    again = _run(log, MonkeyOracle([3], flaky=0.0), resume=saved[-1])
    assert again.stopped_by == sh.STOP_NOT_REPRODUCIBLE and not again.confirmed
