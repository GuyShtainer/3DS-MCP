"""The two hooks a catch session registers (KIT-PLAN R1.4 (c), S5): ``LinkWatch.subscribe`` and ``Link.add_status_observer``."""

from types import SimpleNamespace

from threeds_mcp.link import client as link
from threeds_mcp.server.linkwatch import LinkWatch


def test_subscriber_runs_at_the_end_of_lost():
    watch, seen = LinkWatch(), []
    watch.subscribe(lambda why: seen.append((why, watch.due, watch.events)))
    watch.lost("the link went")
    assert seen == [("the link went", "the link went", 1)]  # state is set before the callback runs


def test_unsubscribe_stops_calls_and_is_idempotent():
    watch, seen = LinkWatch(), []
    off = watch.subscribe(seen.append)
    off()
    off()
    watch.lost("x")
    assert seen == []


def test_a_failing_subscriber_does_not_hide_the_loss_from_the_next():
    watch, seen = LinkWatch(), []

    def bad(why):
        raise RuntimeError("boom")

    watch.subscribe(bad)
    watch.subscribe(seen.append)
    watch.lost("x")
    assert seen == ["x"] and watch.events == 1


def _link_with_statuses(statuses):
    lk = link.Link(link.LinkTarget("127.0.0.1", b"k" * 32, 1))
    queue = list(statuses)
    lk.client = lambda role=None: SimpleNamespace(status_info=lambda: queue.pop(0))  # type: ignore[method-assign]
    return lk


def test_status_observer_sees_each_status_and_can_be_removed():
    lk = _link_with_statuses([SimpleNamespace(boot_count=3, journal_line=0), SimpleNamespace(boot_count=4, journal_line=0)])
    seen = []
    off = lk.add_status_observer(lambda s: seen.append(s.boot_count))
    lk.new_op_id(fresh=True)
    off()
    off()
    lk.new_op_id(fresh=True)
    assert seen == [3] and lk.last_status.boot_count == 4


def test_a_failing_status_observer_never_fails_the_read():
    lk = _link_with_statuses([SimpleNamespace(boot_count=3, journal_line=0)])

    def bad(status):
        raise RuntimeError("boom")

    lk.add_status_observer(bad)
    assert len(lk.new_op_id(fresh=True)) == 16
