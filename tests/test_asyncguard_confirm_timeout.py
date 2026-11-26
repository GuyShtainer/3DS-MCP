"""X7 (PLAN 19 v5): ``AsyncGuard.confirm(question, tool, timeout_s=None)`` sends ``timeout_s`` to the guard and waits ``timeout_s`` + 10."""

from __future__ import annotations

import pytest

from threeds_mcp.server.asyncguard import CONFIRM_EXCHANGE_MARGIN_S, CONFIRM_EXCHANGE_S, AsyncGuard

pytestmark = pytest.mark.anyio


class Spy(AsyncGuard):
    """The real ``confirm`` over a recorded exchange: no socket."""

    def __init__(self, reply: dict | None = None) -> None:
        super().__init__()
        self.seen: list[tuple[dict, float]] = []
        self._reply = {"ok": True, "answer": True} if reply is None else reply

    async def _exchange(self, request, timeout):  # type: ignore[override]
        self.seen.append((dict(request), timeout))
        return self._reply


async def test_no_timeout_keeps_the_fixed_exchange_and_sends_no_timeout_key():
    guard = Spy()
    assert (await guard.confirm("q?", "t")).yes is True
    request, bound = guard.seen[0]
    assert "timeout_s" not in request and bound == CONFIRM_EXCHANGE_S == 130.0


async def test_timeout_goes_to_the_guard_and_the_exchange_waits_ten_seconds_longer():
    guard = Spy()
    await guard.confirm("q?", "t", timeout_s=45)
    request, bound = guard.seen[0]
    assert request["timeout_s"] == 45.0 and bound == 45.0 + CONFIRM_EXCHANGE_MARGIN_S == 55.0
    await guard.confirm("q?", "t", timeout_s=120)
    assert guard.seen[1][1] == 130.0  # the longest ask_human (120 s) fits the old bound exactly


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, True, "60"])
async def test_a_timeout_that_is_not_seconds_asks_nothing_and_is_a_no(bad):
    guard = Spy()
    result = await guard.confirm("q?", "t", timeout_s=bad)  # type: ignore[arg-type]
    assert result.yes is False and not guard.seen
