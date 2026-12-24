"""Every latch says what kind it is (UN-U3a-2, item mcp-354): the class is read back from the record on disk."""

from __future__ import annotations

import functools
import json
import os

import anyio
import anyio.lowlevel
import pytest

from tests.server_helpers import build
from tests.test_guard_engine import FakeClock
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import GuardEngine, GuardServer
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_entries
from threeds_mcp.unattended.rules import Peer

pytestmark = pytest.mark.anyio


def pending_classes() -> list[str]:
    return [entry.cls for entry in read_entries(state_dir() / PENDING_LATCH_FILE) or []]


async def test_c1_the_socket_op_of_a_protocol_3_guard_carries_the_class(isolated_env, tmp_path):
    """Red when the ``class`` key is dropped."""
    engine = GuardEngine([].append, FakeClock(), lambda: 5000.0, host="192.0.2.1", state=tmp_path / "n1", console_id="n1",
                         pid_alive=lambda pid: True, sleep=lambda s: None)  # fmt: skip
    engine.add_console("o3", [].append, "192.0.2.3", tmp_path / "o3")
    server = GuardServer(engine, guard_socket_path(), peer_of=lambda conn: Peer(os.getpid(), os.getuid(), "/"))
    server.start()
    try:
        assert await AsyncGuard().latch("n1", "A", cls="install") is True
    finally:
        server.close()
    assert json.loads((tmp_path / "n1" / "latch.json").read_text(encoding="utf-8"))["class"] == "install"


async def test_c1_a_protocol_2_guard_is_sent_no_class_key(isolated_env, monkeypatch):
    """Red when the key is always sent."""
    sent: list[dict] = []

    async def fake_exchange(self, request, timeout):
        sent.append(request)
        return {"ok": True, "persisted": True}

    monkeypatch.setattr(AsyncGuard, "_exchange", fake_exchange)
    assert await AsyncGuard().latch("n1", "A", cls="install") is True
    assert sent[-1] == {"op": "latch", "reason": "A"}


@pytest.mark.parametrize("way", ["latch_from_task", "latch_from_thread", "_latch_outside_session"])
async def test_c2_the_class_reaches_the_pending_file_when_the_guard_is_gone(isolated_env, way):
    """Red when ``cls`` is not handed on."""
    h = build()
    h.gate.console.guard = DownGuard()
    if way == "latch_from_task":
        await h.gate.latch_from_task("n1", "boom", "x", cls="install")
    elif way == "latch_from_thread":
        h.gate.latch_from_thread("boom", cls="install")
    else:
        await h.gate._latch_outside_session("boom", cls="install")  # noqa: SLF001
    assert pending_classes() == ["install"]


async def test_c2_a_job_thread_hands_the_class_over_the_event_loop(isolated_env):
    """Red when the hop to the loop drops ``cls``."""
    h = build()
    h.gate.console.guard = DownGuard()
    h.gate._token = anyio.lowlevel.current_token()  # noqa: SLF001 - what a gated call leaves behind
    await anyio.to_thread.run_sync(functools.partial(h.gate.latch_from_thread, "boom", cls="link_write"))
    assert pending_classes() == ["link_write"]


class DownGuard(AsyncGuard):
    """A guard nobody answers: the real client's pending writer, every ``latch`` False."""

    async def latch(self, console_id: str, reason: str, *, cls: str = "other") -> bool:
        return False
