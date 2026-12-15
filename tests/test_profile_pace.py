"""B3 P2: the profiler's pacing (plan §3.5, §4.2, §4.3, §8)."""

from __future__ import annotations

import random

import pytest

from threeds_mcp.gdb import inspect as k22
from threeds_mcp.profile import pace
from threeds_mcp.profile.pace import Pacer

EPS = 1e-9  # float noise only; the bound itself has no slack


class _Fixed:
    """A generator that always returns one jitter factor (``mode``: low, high)."""

    def __init__(self, mode: str) -> None:
        self.mode = mode

    def uniform(self, a: float, b: float) -> float:
        return a if self.mode == "low" else b


def test_share_bound_on_every_cycle() -> None:
    for share in (0.10, 0.05, 0.01):
        bound = share / (1 + share)
        pacer = Pacer(2.5, share, random.Random(7))
        gen = random.Random(11)
        halted_total = wall_total = longest = 0.0
        for _ in range(1000):
            halt = gen.choice([gen.uniform(0.0, 0.05), gen.uniform(0.0, 0.5), gen.uniform(0.0, 3.0)])
            gap = pacer.gap(halt)
            longest = max(longest, halt)
            assert halt / (halt + gap) <= bound + EPS, "cycle share"
            assert longest / (longest + gap) <= bound + EPS, "K22 rule: the gap is set by the largest halt so far"
            halted_total += halt
            wall_total += halt + gap
            assert halted_total / wall_total <= bound + EPS, "cumulative share"


def test_share_uses_the_largest_halt_not_the_current_one() -> None:
    pacer = Pacer(2.5, 0.10, _Fixed("low"))
    pacer.gap(1.0)
    gap = pacer.gap(0.01)  # a short halt after a long one: the long one still sets the gap
    assert gap == pytest.approx(10.0)


def test_first_gap_floor_and_later_floor() -> None:
    pacer = Pacer(2.5, 0.10, _Fixed("low"))
    # 10 ms halts: 1/hz - h = 0.39 and 10 x h = 0.1 are both under the floors, so only a floor can give 0.6 and 0.4
    assert pacer.gap(0.01) == pytest.approx(0.6)
    assert pacer.gap(0.01) == pytest.approx(0.4)
    assert pacer.gap(0.01) == pytest.approx(0.4)


def test_constants_equal_k22() -> None:
    assert pace.HALT_SHARE == k22.HALT_SHARE
    assert pace.HALT_FLOOR_FIRST_S == k22.HALT_FLOOR_FIRST_S
    assert pace.HALT_FLOOR_NEXT_S == k22.HALT_FLOOR_NEXT_S
    assert pace.SHARE_MAX == 1.0 / k22.HALT_SHARE  # no cap above K22's


def test_at_the_cap_the_gap_is_k22s_gap() -> None:
    pacer = Pacer(2.5, 0.10, _Fixed("low"))
    halted: list[float] = []
    for index, halt in enumerate([0.05, 0.2, 0.01, 0.3, 0.02]):
        halted.append(halt)
        expect = max(1 / 2.5 - halt, k22.HALT_SHARE * max(halted), k22.HALT_FLOOR_FIRST_S if index == 0 else k22.HALT_FLOOR_NEXT_S)
        assert pacer.gap(halt) == pytest.approx(expect)


def test_jitter_bounds_and_seed_repeats() -> None:
    def gaps(seed: int) -> list[float]:
        pacer = Pacer(2.5, 0.10, random.Random(seed))
        return [pacer.gap(0.0) for _ in range(200)]

    first = gaps(5)
    assert first == gaps(5)
    assert first != gaps(6)
    assert all(0.4 <= g <= 0.4 * 1.5 + EPS for g in first[1:])
    assert min(first[1:]) < 0.41 and max(first[1:]) > 0.59  # the spread is used
    assert pace.JITTER_MIN == 1.0 and pace.JITTER_MAX == 1.5  # only lengthens


def test_may_read_needs_two_rsp_and_the_halt_cap() -> None:
    rsp = 5.0
    need = pace.OFFLINE_RESERVE_S + 2 * rsp
    assert pace.may_read(need, 0.0, rsp)
    assert not pace.may_read(need - 0.01, 0.0, rsp)  # one rsp's worth of room is not enough
    assert not pace.may_read(need + 100, pace.SAMPLE_HALT_CAP_S, rsp)
    assert pace.may_read(need + 100, pace.SAMPLE_HALT_CAP_S - 0.01, rsp)


def test_may_start_needs_the_reserve() -> None:
    assert pace.may_start(30.0, 30.0)
    assert not pace.may_start(29.9, 30.0)


def test_effective_hz_and_report() -> None:
    pacer = Pacer(2.5, 0.10, _Fixed("low"))
    total_gap = pacer.gap(0.1) + pacer.gap(0.2) + pacer.gap(0.1)
    rep = pacer.report()
    assert rep.samples == 3
    assert rep.halted_total_s == pytest.approx(0.4)
    assert rep.halted_max_s == pytest.approx(0.2)
    assert rep.elapsed_s == pytest.approx(0.4 + total_gap)
    assert rep.effective_hz == pytest.approx(3 / rep.elapsed_s)
    assert rep.halted_share == pytest.approx(0.4 / rep.elapsed_s)
    over = pacer.report(10.0)  # the caller's own wall time
    assert over.effective_hz == pytest.approx(0.3) and over.halted_share == pytest.approx(0.04)
    assert Pacer(1.0, 0.1, _Fixed("low")).report().effective_hz == 0.0


@pytest.mark.parametrize("hz", [0.1, 2.6])
def test_hz_out_of_range_is_refused(hz: float) -> None:
    with pytest.raises(ValueError):
        Pacer(hz, 0.10, random.Random(0))


@pytest.mark.parametrize("share", [0.005, 0.11, 0.25])
def test_share_above_k22_or_below_floor_is_refused(share: float) -> None:
    with pytest.raises(ValueError):
        Pacer(1.0, share, random.Random(0))


def test_hz_ceiling_holds() -> None:
    for hz in (0.2, 1.0, 2.5):
        pacer = Pacer(hz, 0.10, random.Random(3))
        gen = random.Random(4)
        for _ in range(300):
            halt = gen.uniform(0.0, 0.3)
            assert halt + pacer.gap(halt) >= 1.0 / hz - EPS
