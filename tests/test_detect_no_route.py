"""HF-R2 (C1-HANDSFREE plan 3.2): a connect that fails with EHOSTUNREACH is ``no_route``, any other connect error stays
``unreachable``; both connects of the client keep the errno; the fix texts name no host and no interpreter path."""

from __future__ import annotations

import errno
import socket
import sys
from typing import Any

import pytest

from threeds_mcp.link import client as link
from threeds_mcp.link import detect

FAKE_HOST = "192.0.2.77"
KEY = bytes(range(32))


def _refuse_with(monkeypatch: pytest.MonkeyPatch, code: int) -> list[tuple[Any, ...]]:
    seen: list[tuple[Any, ...]] = []

    def fake(*args: Any, **kwargs: Any) -> None:
        seen.append(args)
        raise OSError(code, "fake")

    monkeypatch.setattr(socket, "create_connection", fake)
    return seen


def test_ehostunreach_is_no_route(monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_with(monkeypatch, errno.EHOSTUNREACH)
    found = detect.detect(FAKE_HOST, key=KEY)
    assert (found.route, found.code) == ("stock", "no_route")
    assert found.note == detect.FIXES["no_route"]


def test_ehostunreach_without_a_key_is_no_route_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_with(monkeypatch, errno.EHOSTUNREACH)
    assert detect.detect(FAKE_HOST, key=None).code == "no_route"


@pytest.mark.parametrize("code", [errno.ECONNREFUSED, errno.ETIMEDOUT, errno.ENETUNREACH, errno.EACCES])
def test_every_other_connect_error_stays_unreachable(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    _refuse_with(monkeypatch, code)
    assert detect.detect(FAKE_HOST, key=KEY).code == "unreachable"


def test_a_timeout_without_an_errno_stays_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", fake)
    assert detect.detect(FAKE_HOST, key=KEY).code == "unreachable"


def test_connect_keeps_the_errno(monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_with(monkeypatch, errno.EHOSTUNREACH)
    client = link.LinkClient(FAKE_HOST, link.DEFAULT_PORT, KEY)
    with pytest.raises(link.LinkUnreachable) as caught:
        client.connect()
    assert caught.value.errno == errno.EHOSTUNREACH
    assert str(caught.value) == "cannot connect: OSError"


def test_open_hello_keeps_the_errno(monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_with(monkeypatch, errno.ECONNREFUSED)
    client = link.LinkClient(FAKE_HOST, link.DEFAULT_PORT, KEY)
    with pytest.raises(link.LinkUnreachable) as caught:
        client.open_hello()
    assert caught.value.errno == errno.ECONNREFUSED


def test_the_errno_defaults_to_none() -> None:
    assert link.LinkUnreachable("no time left to connect").errno is None
    assert str(link.LinkUnreachable("x", errno=5)) == "x"


def test_the_no_time_left_path_has_no_errno() -> None:
    client = link.LinkClient(FAKE_HOST, link.DEFAULT_PORT, KEY)
    client.limit = -1.0
    with pytest.raises(link.LinkUnreachable) as caught:
        client.connect()
    assert caught.value.errno is None


def test_detect_never_calls_the_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-2: no ping inside a call, so a detection spends none of its budget on it."""
    from threeds_mcp.link import lannet

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("detect must not ping")

    monkeypatch.setattr(lannet, "run_ping", boom)
    monkeypatch.setattr(lannet, "local_network_blocked", boom)
    _refuse_with(monkeypatch, errno.EHOSTUNREACH)
    assert detect.detect(FAKE_HOST, key=KEY).code == "no_route"


def test_detect_does_not_import_lannet() -> None:
    assert "lannet" not in vars(detect)


def test_the_fix_texts_name_no_host_and_no_interpreter() -> None:
    for code in ("no_route", "local_network_blocked"):
        text = detect.FIXES[code]
        assert FAKE_HOST not in text
        assert sys.executable not in text
        assert "/" not in text.replace("`", "").replace("System Settings > Privacy & Security > Local Network", "")


def test_no_route_text_names_the_local_network_cause_and_the_status_tool() -> None:
    text = detect.FIXES["no_route"]
    assert "Local Network" in text and "n3ds_status" in text


def test_local_network_blocked_text_says_where_to_turn_it_on() -> None:
    text = detect.FIXES["local_network_blocked"]
    assert "Privacy & Security > Local Network" in text and "Python" in text
