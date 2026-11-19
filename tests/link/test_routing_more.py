"""Detection and routing, second round (review M4-ASBUILT N2, N4)."""

from __future__ import annotations

import pytest

from tests.link.scripted import Conn, status_payload
from tests.link.test_routing import KEY, Rig, anyio_backend, det, detect_at, make, rig_for  # noqa: F401
from threeds_mcp.link import frames
from threeds_mcp.link.detect import FIXES


def _version_two_console(make):
    """A console whose HELLO_R header says frame version 2."""
    console = make()

    def hello(conn: Conn, version=2):
        raw = bytearray(frames.encode_frame(frames.T_HELLO_R, frames.encode_hello_r(
            frames.HelloR(3, 7, 13, 4, b"\0\0\0\0", 1, 0xFFF, bytes(range(0x40, 0x50)))), seq=conn.seq, flags=0, key=None,
            direction=frames.DIR_CONSOLE))
        raw[2] = version
        conn.sock.sendall(bytes(raw))
        conn.seq += 1

    console._hello = hello
    return console


def test_version_two_hello_r_has_its_own_code_and_fix(make):
    found = detect_at(_version_two_console(make).port)
    assert (found.route, found.code) == ("stock", "version")
    assert "too old or too new" in found.note and found.note == FIXES["version"]


def test_version_two_without_a_key_is_the_same(make):
    assert detect_at(_version_two_console(make).port, key=None).code == "version"


@pytest.mark.anyio
async def test_a_quiet_that_ends_unknown_marks_the_table_stale(make, isolated_env):
    def scenario(conn: Conn):
        if conn.index == 0:  # the first QUIET is lost and the console then stays away
            conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()), frames.T_QUIET: _drop})
        else:
            raise ConnectionError

    rig = rig_for(make(scenario), isolated_env)
    assert not rig.table.describe()["redetect_due"]
    text = await rig.text("n3ds_quiet", seconds=5)
    assert "UNKNOWN" in text and "reply_lost_twice" in text, text
    assert rig.table.describe()["redetect_due"]


def _drop(conn: Conn, frame):
    raise ConnectionError


def test_a_link_only_tool_on_a_version_mismatch_refuses_as_unsupported():
    from threeds_mcp.link.detect import Detection
    from threeds_mcp.server.results import Reason
    from threeds_mcp.server.routing import decide

    found = Detection("stock", "version", FIXES["version"], 0.0)
    decision = decide("auto", found, bit=0, link_only=True, tool="n3ds_reboot")
    assert decision.refusal is not None and decision.refusal.reason == Reason.LINK_UNSUPPORTED
    assert "too old or too new" in decision.refusal.text
