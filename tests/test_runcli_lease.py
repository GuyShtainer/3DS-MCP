"""T5a and T20a (B4 plan section 6): the batch's lease need, the take-over refusal and the bind wait."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from threeds_mcp.runcli import lease
from threeds_mcp.server.facade import GuardStatus

pytestmark = pytest.mark.anyio


@dataclass
class Plan:
    lease_required_s: float


def test_need_is_the_sum_plus_sixty_seconds_each() -> None:
    assert lease.batch_need_s([Plan(100), Plan(200), Plan(30)]) == 100 + 200 + 30 + 3 * 60


def test_need_is_not_the_first_plans_alone() -> None:
    assert lease.batch_need_s([Plan(10), Plan(10)]) == 140


def test_an_empty_batch_needs_nothing() -> None:
    assert lease.batch_need_s([]) == 0


def test_the_cap_is_120_minutes() -> None:
    assert lease.LEASE_CAP_S == 7200
    assert lease.over_cap(7200) is False
    assert lease.over_cap(7201) is True


def test_another_clients_lease_is_refused_without_take_over() -> None:
    status = GuardStatus(reachable=True, protocol=9, bound=False, lease_s=600)
    text = lease.takeover_refusal(status, False)
    assert text is not None
    assert "--take-over" in text
    assert "another client" in text


def test_take_over_goes_on() -> None:
    status = GuardStatus(reachable=True, protocol=9, bound=False, lease_s=600)
    assert lease.takeover_refusal(status, True) is None


@pytest.mark.parametrize("status", [
    GuardStatus(reachable=True, protocol=9, bound=False, lease_s=0),
    GuardStatus(reachable=True, protocol=9, bound=False, lease_s=None),
    GuardStatus(reachable=True, protocol=9, bound=True, lease_s=600),
])
def test_no_foreign_lease_means_no_refusal(status: GuardStatus) -> None:
    assert lease.takeover_refusal(status, False) is None


@dataclass
class Clock:
    now: float = 0.0
    def monotonic(self) -> float:
        return self.now
    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class FakeGuard:
    script: list[GuardStatus]
    calls: int = 0
    def __post_init__(self) -> None:
        self.ops: list[str] = []
    async def status(self) -> GuardStatus:
        self.ops.append("status")
        status = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        return status


def _st(bound: bool, lease_s: float | None, latch: str | None = None, reachable: bool = True) -> GuardStatus:
    return GuardStatus(reachable=reachable, protocol=9, bound=bound, lease_s=lease_s, latch=latch)


async def test_the_wait_ends_when_bound_with_enough_lease() -> None:
    guard = FakeGuard([_st(False, None), _st(True, 100), _st(True, 500)])
    said: list[str] = []
    got = await lease.wait_bound(guard, 400, 60, Clock(), said.append)
    assert got.ok and got.why == "bound"
    assert guard.ops == ["status"] * 3
    assert all("bind" not in line.lower() or "code" not in line.lower() for line in said)


async def test_a_lease_below_the_need_keeps_waiting_then_times_out() -> None:
    guard = FakeGuard([_st(True, 100)])
    clock = Clock()
    got = await lease.wait_bound(guard, 400, 10, clock, lambda line: None)
    assert not got.ok and got.why == "timeout"
    assert clock.now >= 10
    assert set(guard.ops) == {"status"}


async def test_a_latch_ends_the_wait_at_once() -> None:
    guard = FakeGuard([_st(True, 500, latch="x")])
    got = await lease.wait_bound(guard, 100, 60, Clock(), lambda line: None)
    assert not got.ok and got.why == "latched"
    assert guard.calls == 1


async def test_an_unreachable_guard_ends_the_wait() -> None:
    guard = FakeGuard([_st(False, None, reachable=False)])
    got = await lease.wait_bound(guard, 100, 60, Clock(), lambda line: None)
    assert not got.ok and got.why == "unreachable"


async def test_the_wait_only_reads_status() -> None:
    guard = FakeGuard([_st(False, None), _st(True, 900)])
    await lease.wait_bound(guard, 100, 60, Clock(), lambda line: None)
    assert set(guard.ops) == {"status"}
