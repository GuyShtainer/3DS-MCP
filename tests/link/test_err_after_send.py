"""M4 fix round 2 (N1, N10): an ERR after a command frame is FAILED (the request went out), never REFUSED; a connect-time
NOT_PAIRED stays REFUSED nothing_sent; a lost-class FAILED marks the route table stale; a CLI UNKNOWN writes the pending
latch. Scripted consoles, throwaway key."""

import io

import pytest

from tests.link.waitclock import WaitClock
from tests.link.scripted import Conn, ScriptedConsole, status_payload
from tests.link.test_routing import KEY as ROUTE_KEY
from tests.link.test_routing import Console, Rig, det
from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.rosalina.remove import run_remove
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_latch
from threeds_mcp.server.routing import RouteTable

KEY = bytes(range(10, 42))


def self_remove_console(answer):
    return ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload()),
                                                   frames.T_SELF_REMOVE: lambda c2, f: answer(c2)}))


def lk_for(console):
    return link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(200.0), io_timeout=5.0)


@pytest.mark.parametrize("code", [frames.ErrorCode.NOT_PAIRED, frames.ErrorCode.INERT, frames.ErrorCode.BAD_AUTH])
def test_err_after_a_command_frame_is_failed_console_reply(code):
    console = self_remove_console(lambda c: c.err(int(code), 0))
    try:
        with lk_for(console) as lk:
            settled = lk.self_remove()
        assert settled.kind is ResultKind.FAILED and settled.proof == "console_reply", settled
        assert settled.code == code.name.lower(), settled
    finally:
        console.stop()


def test_connect_time_not_paired_is_still_refused_nothing_sent():
    console = ScriptedConsole(b"", lambda c: c.serve({}))  # no key: HELLO_R flag clear
    try:
        with lk_for(console) as lk:
            settled = lk.self_remove()
        assert settled.kind is ResultKind.REFUSED and settled.code == "not_paired" and settled.proof == "nothing_sent", settled
    finally:
        console.stop()


@pytest.mark.anyio
async def test_failed_not_paired_marks_the_route_table_stale(isolated_env):
    console = Console(ROUTE_KEY, lambda c: c.serve({frames.T_STATUS: lambda c2, f: c2.ok(status_payload()),
                                              frames.T_KEEP_AWAKE: lambda c2, f: c2.err(int(frames.ErrorCode.NOT_PAIRED), 0)}))
    try:
        table = RouteTable(lambda: det(), lambda: 0.0)
        table.refresh()
        rig = Rig(console, table, isolated_env)
        text = await rig.text("n3ds_keep_awake", minutes=5)
        assert text.startswith("FAILED") and '"code": "not_paired"' in text and '"proof": "console_reply"' in text, text
        assert not text.startswith("REFUSED"), text
        assert table._stale, "the route table should detect again after this"
    finally:
        console.stop()


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---- N10 ------------------------------------------------------------------------------------------------------------
def run_cli(console):
    out, err = io.StringIO(), io.StringIO()
    code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, console.port), assume_yes=True,
                      link_factory=lambda t: link.Link(t, clock=WaitClock(200.0), io_timeout=5.0))
    return code, out.getvalue() + err.getvalue()


def test_cli_unknown_writes_the_pending_latch(isolated_env):
    def drop(c: Conn):
        raise ConnectionError  # the reply is lost, every time: UNKNOWN

    console = self_remove_console(drop)
    try:
        code, text = run_cli(console)
        assert code == 1 and "UNKNOWN" in text, text
        assert read_latch() is not None and PENDING_LATCH_FILE in str(state_dir() / PENDING_LATCH_FILE) and (state_dir() / PENDING_LATCH_FILE).exists(), text
        assert "latched" in text and "guard window" in text, text
    finally:
        console.stop()


def test_cli_refused_and_failed_do_not_latch(isolated_env):
    console = self_remove_console(lambda c: c.err(int(frames.ErrorCode.NOT_PAIRED), 0))  # FAILED
    try:
        code, text = run_cli(console)
        assert code == 1 and read_latch() is None, text
    finally:
        console.stop()
    console = ScriptedConsole(b"", lambda c: c.serve({}))  # REFUSED
    try:
        code, text = run_cli(console)
        assert code == 2 and read_latch() is None, text
    finally:
        console.stop()
