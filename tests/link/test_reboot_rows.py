"""PLAN 9.3 / PROTOCOL.md 11, REBOOT rows after a lost reply: the command arrives, the reply never does. The boot count in
STATUS decides first; the same count is settled by OP_QUERY. Scripted console, fast clock, throwaway keys."""

import struct

import pytest

from tests.link.waitclock import WaitClock
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from tests.link.scripted import Conn, ScriptedConsole, status_payload

KEY = bytes(range(10, 42))
SCALE = 200.0
BOOT = 5


@pytest.fixture
def reboot_after_lost_reply():
    made: list[ScriptedConsole] = []
    links: list[link.Link] = []

    def run(*, boot_later: int, state: int, code: int = 0):
        def lost(conn: Conn, frame):
            raise ConnectionError

        def query(conn: Conn, frame):
            conn.ok(bytes([state]) + (struct.pack("<H", code) if state == 3 else b""))

        def scenario(conn: Conn):
            boot = BOOT if conn.index == 0 else boot_later
            table = {frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=boot)), frames.T_OP_QUERY: query}
            if conn.index == 0:
                table[frames.T_REBOOT] = lost
            conn.serve(table)

        console = ScriptedConsole(KEY, scenario)
        made.append(console)
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=5.0)
        links.append(lk)
        return lk.reboot()

    yield run
    for lk in links:
        lk.close()
    for console in made:
        console.stop()


def test_lost_reply_then_done_error_is_failed_with_the_code(reboot_after_lost_reply):
    result = reboot_after_lost_reply(boot_later=BOOT, state=int(frames.OpState.DONE_ERROR), code=int(frames.ErrorCode.RUNNING_TITLE))
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "running_title", "op_query:done_error")
    assert not result.latches


def test_boot_count_jump_of_two_is_unknown_and_latches(reboot_after_lost_reply):
    result = reboot_after_lost_reply(boot_later=BOOT + 2, state=int(frames.OpState.NOT_SEEN))
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "boot_count_jump") and result.latches


def test_lost_reply_then_not_seen_is_failed(reboot_after_lost_reply):
    result = reboot_after_lost_reply(boot_later=BOOT, state=int(frames.OpState.NOT_SEEN))
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "not_received", "op_query:not_seen")
    assert not result.latches
