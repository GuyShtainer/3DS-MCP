"""MC-3 (R2-B2): ``net_release(reply_bound_s=B)`` waits at most B for the reply, never settles by reconnecting, and skips the 2 s still-armed read."""

import pytest

from tests.link.waitclock import WaitClock
from tests.link.scripted import Conn, status_payload
from tests.link.test_budget import SCALE, make  # noqa: F401 - the fixture
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind


def test_no_reply_within_b_is_unknown_with_no_reconnect_settle(make):  # noqa: F811
    seen: list[str] = []

    def scenario(conn: Conn):
        if conn.index == 0:
            conn.serve({frames.T_NET_RELEASE: lambda c, f: (_ for _ in ()).throw(ConnectionError()), frames.T_STATUS: lambda c, f: c.ok(status_payload())})
        else:  # a reconnect that would settle the release (the old path); the bounded call must not take it
            seen.append("reconnect")
            conn.serve({frames.T_OP_QUERY: lambda c, f: c.ok(bytes([6])), frames.T_STATUS: lambda c, f: c.ok(status_payload())})

    _, lk = make(scenario)
    clock = WaitClock(SCALE)
    start = clock.now()
    result = lk.net_release(5, reply_bound_s=5.0)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_reconnect_in_budget") and result.latches
    assert clock.now() - start < 15.0


def test_an_ok_skips_the_still_armed_status_read(make):  # noqa: F811
    events: list[str] = []

    def scenario(conn: Conn):
        if conn.index > 0:
            return

        def status(c, f):
            events.append("status")
            c.ok(status_payload())

        def release(c, f):
            events.append("release")
            c.ok()
            raise ConnectionError

        conn.serve({frames.T_NET_RELEASE: release, frames.T_STATUS: status})

    _, lk = make(scenario)
    result = lk.net_release(5, reply_bound_s=5.0)
    assert result.kind is ResultKind.OK
    assert "release" in events and "status" not in events[events.index("release") :]  # the plain call reads STATUS after an OK


def test_a_budget_and_a_bound_together_are_a_programming_error(make):  # noqa: F811
    _, lk = make(lambda conn: None)
    with pytest.raises(ValueError):
        lk.net_release(5, 10.0, reply_bound_s=5.0)
    assert lk.net_release(5, reply_bound_s=0.0).code == "no_budget"
