"""HF-R2 (C1-HANDSFREE plan 3.2 item 3): the Local Network check is pure and injectable: Mac only, one ICMP ping with no
shell and a 1.1 s timeout, a verdict cached per host for 60 s."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from threeds_mcp.link import lannet

FAKE_HOST = "192.0.2.77"
OTHER_HOST = "192.0.2.78"


class Ticker:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class CountingPing:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.hosts: list[str] = []

    def __call__(self, host: str) -> bool:
        self.hosts.append(host)
        return self.answer


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    lannet.forget()


def test_not_darwin_is_none_and_no_ping() -> None:
    ping = CountingPing()
    assert lannet.local_network_blocked(FAKE_HOST, platform="linux", ping=ping, now=Ticker()) is None
    assert lannet.local_network_blocked(FAKE_HOST, platform="win32", ping=ping, now=Ticker()) is None
    assert ping.hosts == []


def test_ping_answers_means_blocked() -> None:
    assert lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=CountingPing(True), now=Ticker()) is True


def test_no_ping_answer_means_not_blocked() -> None:
    assert lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=CountingPing(False), now=Ticker()) is False


def test_the_verdict_is_cached_for_sixty_seconds() -> None:
    ping, clock = CountingPing(), Ticker()
    assert lannet.PING_CACHE_S == 60.0
    lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=ping, now=clock)
    clock.t += 59.9
    lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=ping, now=clock)
    assert len(ping.hosts) == 1
    clock.t += 0.2
    lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=ping, now=clock)
    assert len(ping.hosts) == 2


def test_the_cache_is_per_host() -> None:
    ping, clock = CountingPing(), Ticker()
    lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=ping, now=clock)
    lannet.local_network_blocked(OTHER_HOST, platform="darwin", ping=ping, now=clock)
    assert ping.hosts == [FAKE_HOST, OTHER_HOST]


def test_a_cached_false_is_cached_too() -> None:
    ping, clock = CountingPing(False), Ticker()
    for _ in range(3):
        assert lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=ping, now=clock) is False
    assert len(ping.hosts) == 1


def test_run_ping_uses_an_argument_list_and_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lannet.run_ping(FAKE_HOST) is True
    args, kwargs = calls[0]
    assert args == ["/sbin/ping", "-c", "1", "-t", "1", "--", FAKE_HOST]
    assert kwargs["timeout"] == 1.1
    assert not kwargs.get("shell")
    assert kwargs["stdout"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.DEVNULL


def test_run_ping_nonzero_exit_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 2))
    assert lannet.run_ping(FAKE_HOST) is False


def test_run_ping_timeout_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(args, 1.1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lannet.run_ping(FAKE_HOST) is False


def test_run_ping_missing_binary_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lannet.run_ping(FAKE_HOST) is False


def test_the_module_opens_no_tcp_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """ICMP reaches no TCP port, so the fork is not touched."""
    import socket

    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("lannet must not open a socket")

    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    lannet.local_network_blocked(FAKE_HOST, platform="darwin", ping=CountingPing(), now=Ticker())
