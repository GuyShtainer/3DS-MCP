"""HF-R1 (C1-HANDSFREE plan 3.1, 3.2 step 4): the next routed call finds the console again by age, ``describe`` never
detects, the tidy asks ``redetect_due`` and sends nothing, and ``describe`` names Local Network privacy from a cached ping.
Fake detector and fake clock; no sockets."""

from __future__ import annotations

import dataclasses
import threading

import anyio
import pytest

from threeds_mcp.appprobe.transport_link import LinkProbeFiles
from threeds_mcp.link import detect, lannet
from threeds_mcp.link.detect import Detection
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import (
    REDETECT_FAST_S,
    REDETECT_SLOW_S,
    RETRY_FAST,
    RETRY_SLOW,
    RouteTable,
)

NEVER_BY_AGE = ("inert", "version", "refused", "no_host")
FAKE_HOST = "192.0.2.77"


class World:
    """A clock the test sets, and a detector that answers with the code the test sets and counts its runs."""

    def __init__(self, code: str = "unreachable") -> None:
        self.t = 0.0
        self.code = code
        self.runs = 0

    def detector(self) -> Detection:
        self.runs += 1
        if self.code == "":
            return Detection("link", "", "", self.t)
        return Detection("stock", self.code, detect.FIXES.get(self.code, ""), self.t)

    def table(self, **kw) -> RouteTable:  # noqa: ANN003
        table = RouteTable(self.detector, lambda: self.t, **kw)
        table.refresh()
        self.runs = 0
        return table


def resolve(table: RouteTable, requested: str = "auto"):  # noqa: ANN201
    async def go():  # noqa: ANN202
        return await table.resolve(requested, link_only=True, tool="probe")

    return anyio.run(go)


@pytest.mark.parametrize("code", sorted(RETRY_FAST))
def test_a_fast_code_is_looked_at_again_after_ten_seconds_and_not_before(code: str) -> None:
    w = World(code)
    table = w.table()
    w.t = REDETECT_FAST_S - 0.1
    assert not table.redetect_due()
    resolve(table)
    assert w.runs == 0
    w.t = REDETECT_FAST_S
    assert table.redetect_due()
    resolve(table)
    assert w.runs == 1
    assert not table.redetect_due()  # the new detection is young


@pytest.mark.parametrize("code", sorted(RETRY_SLOW))
def test_a_slow_code_waits_thirty_seconds(code: str) -> None:
    w = World(code)
    table = w.table()
    w.t = REDETECT_FAST_S + 5
    assert not table.redetect_due()
    resolve(table)
    assert w.runs == 0
    w.t = REDETECT_SLOW_S
    assert table.redetect_due()
    resolve(table)
    assert w.runs == 1


@pytest.mark.parametrize("code", ["inert", "refused"])
def test_an_old_inert_or_refused_is_looked_at_again_only_by_a_call_that_may_use_ftp(code: str) -> None:
    """FTP-PLAN 3.1: ``auto`` detects such an answer again after 30 s; the tidy watchers and a named link never do."""
    w = World(code)
    table = w.table()
    w.t = 1e6
    assert not table.redetect_due()
    resolve(table, "link")
    assert w.runs == 0
    resolve(table)
    assert w.runs == 1


@pytest.mark.parametrize("code", ["version", "no_host", ""])
def test_these_are_never_detected_again_by_age(code: str) -> None:
    w = World(code)
    table = w.table()
    w.t = 1e6
    assert not table.redetect_due()
    resolve(table)
    assert w.runs == 0


@pytest.mark.parametrize("code", [*NEVER_BY_AGE, ""])
def test_mark_lost_detects_again_at_once_whatever_the_code(code: str) -> None:
    w = World(code)
    table = w.table()
    table.mark_lost("gone")
    assert table.redetect_due()
    resolve(table)
    assert w.runs == 1


def test_the_code_sets_are_disjoint_and_do_not_hold_the_never_codes() -> None:
    assert not set(RETRY_FAST) & set(RETRY_SLOW)
    assert not (set(RETRY_FAST) | set(RETRY_SLOW)) & set(NEVER_BY_AGE)
    assert {"unreachable", "no_route"} <= set(RETRY_FAST)
    assert {"not_paired", "protocol"} <= set(RETRY_SLOW)


def test_no_detector_is_never_due() -> None:
    table = RouteTable(None, lambda: 1e6)
    assert not table.redetect_due()
    assert resolve(table).route == "link"  # link-only with nothing detected: tries the link, as before


def test_a_decision_never_changes_after_it_is_made() -> None:
    w = World("unreachable")
    table = w.table()
    w.t = 11.0
    first = resolve(table)
    assert first.refusal is not None
    w.code = ""
    w.t = 30.0
    table.mark_lost("x")
    second = resolve(table)
    assert second.refusal is None  # the next call decides again ...
    assert first.refusal is not None  # ... the first one did not move
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.route = "link"  # type: ignore[misc]


def test_describe_follows_redetect_due() -> None:
    w = World("unreachable")
    table = w.table()
    assert table.describe()["redetect_due"] is False
    w.t = 10.0
    assert table.describe()["redetect_due"] is True
    table.refresh()
    assert table.describe()["redetect_due"] is False
    table.mark_lost("x")
    assert table.describe()["redetect_due"] is True


def test_describe_with_a_due_table_runs_no_detection_and_starts_nothing() -> None:  # R-1
    w = World("unreachable")
    table = w.table()
    w.t = 500.0
    threads = threading.active_count()
    for _ in range(3):
        table.describe()
    assert w.runs == 0
    assert table.refreshes == 1
    assert threading.active_count() == threads


# ---- the tidy (R-3) -----------------------------------------------------------------------------------------------
def _tidy(table: RouteTable) -> LinkProbeFiles:
    return LinkProbeFiles(LinkRunner(table, GrantView()), object(), record=lambda _e: None)


def test_the_tidy_sees_an_old_unreachable_as_stale_and_sends_nothing() -> None:
    w = World("unreachable")
    table = w.table()
    files = _tidy(table)
    assert not files._route_is_stale()  # noqa: SLF001
    w.t = 11.0
    assert files._route_is_stale()  # noqa: SLF001
    assert w.runs == 0  # asking started no detection
    assert files._link is None  # noqa: SLF001  nothing was opened


def test_the_tidy_sees_a_mark_lost_as_stale_until_the_next_detection() -> None:
    w = World("")
    table = w.table()
    files = _tidy(table)
    table.mark_lost("x")
    assert files._route_is_stale()  # noqa: SLF001
    table.refresh()
    assert not files._route_is_stale()  # noqa: SLF001


# ---- describe names Local Network privacy (plan 3.2 step 4) --------------------------------------------------------
class Ping:
    def __init__(self, answer: bool) -> None:
        self.answer, self.calls = answer, []

    def __call__(self, host: str) -> bool:
        self.calls.append(host)
        return self.answer


def _lan_table(w: World, ping: Ping, platform: str = "darwin") -> RouteTable:
    lannet.forget()

    def check(host: str) -> bool | None:
        return lannet.local_network_blocked(host, platform=platform, ping=ping, now=lambda: w.t)

    return w.table(lan_host=FAKE_HOST, lan_check=check)


def test_no_route_plus_a_ping_answer_shows_local_network_blocked() -> None:
    w = World("no_route")
    ping = Ping(True)
    data = _lan_table(w, ping).describe()
    assert data["code"] == "local_network_blocked"
    assert data["note"].startswith(detect.FIXES["local_network_blocked"])
    assert FAKE_HOST not in str(data)
    assert ping.calls == [FAKE_HOST]


def test_no_route_with_no_ping_answer_stays_no_route() -> None:
    w = World("no_route")
    assert _lan_table(w, Ping(False)).describe()["code"] == "no_route"


def test_off_macos_nothing_is_pinged() -> None:
    w = World("no_route")
    ping = Ping(True)
    assert _lan_table(w, ping, platform="linux").describe()["code"] == "no_route"
    assert ping.calls == []


@pytest.mark.parametrize("code", ["unreachable", "not_paired", "inert", ""])
def test_only_no_route_runs_the_check(code: str) -> None:
    w = World(code)
    ping = Ping(True)
    assert _lan_table(w, ping).describe()["code"] == code
    assert ping.calls == []


def test_the_verdict_is_cached_between_two_status_calls() -> None:
    w = World("no_route")
    ping = Ping(True)
    table = _lan_table(w, ping)
    table.describe()
    w.t = 5.0
    table.describe()
    assert len(ping.calls) == 1


def test_with_no_host_given_the_check_is_not_run() -> None:
    w = World("no_route")
    table = w.table()
    assert table.describe()["code"] == "no_route"


def test_a_routed_call_with_no_route_never_pings() -> None:  # R-2
    w = World("no_route")
    ping = Ping(True)
    table = _lan_table(w, ping)
    w.t = 11.0  # due: the call detects again, and still does not ping
    decision = resolve(table)
    assert w.runs == 1
    assert ping.calls == []
    assert decision.refusal is not None
    assert decision.refusal.reason.name == "LINK_UNREACHABLE"
    assert FAKE_HOST not in decision.refusal.text


def test_local_network_blocked_has_the_unreachable_reason() -> None:
    w = World("local_network_blocked")
    decision = resolve(w.table())
    assert decision.refusal is not None
    assert decision.refusal.reason.name == "LINK_UNREACHABLE"


# ---- the wiring passes the Local Network check to the route table (as-built review MAJ-3) ---------------------------------
def _wired_routes(monkeypatch: pytest.MonkeyPatch, host: str | None, ping: Ping):  # noqa: ANN202
    """``build_wiring`` with a fake host and a cached ``no_route`` detection; the ping is the fake (darwin, no real ping)."""
    from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config  # noqa: PLC0415
    from threeds_mcp.server import wiring as wiring_module  # noqa: PLC0415

    lannet.forget()
    real = lannet.local_network_blocked
    monkeypatch.setattr(lannet, "local_network_blocked", lambda h: real(h, platform="darwin", ping=ping))
    monkeypatch.setattr(wiring_module, "_detector", lambda h, console_id=None: (lambda: Detection("stock", "no_route", detect.FIXES["no_route"], 0.0)) if h else None)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    if host is not None:
        write_console_config(ConsoleConfig(host, "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    routes = wiring_module.build_wiring(neutral=no_neutral).routes
    routes.refresh()
    return routes


def test_the_wiring_names_local_network_for_a_cached_no_route_and_a_ping_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    ping = Ping(True)
    data = _wired_routes(monkeypatch, FAKE_HOST, ping).describe()
    assert data["code"] == "local_network_blocked"
    assert ping.calls == [FAKE_HOST]
    assert FAKE_HOST not in str(data)


def test_the_wiring_with_no_host_runs_no_check(monkeypatch: pytest.MonkeyPatch) -> None:
    ping = Ping(True)
    data = _wired_routes(monkeypatch, None, ping).describe()
    assert data.get("code") != "local_network_blocked"
    assert ping.calls == []


def test_routing_and_wiring_start_no_task_that_detects() -> None:  # R-1 timer variant (as-built MIN-4)
    import ast  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    from threeds_mcp.server import routing, wiring  # noqa: PLC0415

    starters = {"start_soon", "start", "create_task", "run_in_executor", "Thread", "Timer"}
    for module in (routing, wiring):
        for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in starters:
                    dumped = ast.dump(node)
                    assert "refresh" not in dumped and "resolve" not in dumped, (module.__name__, node.lineno)


def test_the_install_tidy_watch_follows_redetect_due() -> None:  # HF-R1b
    from types import SimpleNamespace  # noqa: PLC0415

    from threeds_mcp.install.hbtools import _RouteWatch  # noqa: PLC0415

    w = World("unreachable")
    table = w.table()
    watch = _RouteWatch(SimpleNamespace(routes=table))
    assert not watch.stale()
    w.t = REDETECT_FAST_S  # an old cached no, no mark_lost: the old counter said False here
    assert watch.stale()
    resolve(table)
    assert not watch.stale()  # a fresh detection
    table.mark_lost("test")
    assert watch.stale()
    resolve(table)
    assert not watch.stale()
