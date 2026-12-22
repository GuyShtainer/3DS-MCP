"""HF-JOIN-FIX, n3ds_find: an unreadable folder or a spent budget makes the reply say "incomplete" (J-2, J-6); masked rows and the cap (J-7, J-8)."""

from __future__ import annotations

import struct

import pytest

from tests.link.test_m6b_fix import Tools
from tests.link.test_routing import SCALE, anyio_backend, make  # noqa: F401 - fixtures
from tests.test_find import SlowClock, data, find, roots
from threeds_mcp.link import client as link
from threeds_mcp.link import frames

pytestmark = pytest.mark.anyio

# -- J-2 and J-6: n3ds_find says when it is incomplete ----------------------------------------------------------------------


def card_console(make, card, log, *, clock=None, drops=None):
    """A scripted console whose LIST answers from ``card``; a path in ``drops`` (path -> clock bump) adds the bump, then closes the connection."""
    drops = drops or {}

    def list_handler(c, f):
        path, _ = frames._decode_path(f.payload, 0)
        log.append(path)
        if path in drops:
            if clock is not None:
                clock.bump += drops[path]
            raise ConnectionError  # the scripted console closes the socket: FAILED link_lost on the Mac
        entries = card.get(path)
        if entries is None:
            return c.err(frames.ErrorCode.NOT_FOUND)
        body = b"".join(frames.encode_path(n) + struct.pack("<QBQ", 7, int(d), 5) for n, d in entries)
        c.ok(body + b"\x00")

    def scenario(conn):
        from tests.link.scripted import status_payload  # noqa: PLC0415
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_GRANT_LIST: lambda c, f: c.ok(b"\x00"),
                    frames.T_FS_LIST: list_handler})

    return make(scenario)


def timed_tools(make, isolated_env, tmp_path, card, log, drops):
    clock = SlowClock(SCALE)
    t = Tools(card_console(make, card, log, clock=clock, drops=drops), isolated_env, tmp_path, policy=roots())
    t.runner._factory = lambda tgt: link.Link(tgt, clock=clock, io_timeout=10.0)
    return t


GONE = {"/3ds": [("a", True), ("gone", True), ("b", True)], "/3ds/a": [("x.3dsx", False)], "/3ds/b": [("x.3dsx", False)]}


async def test_j2_a_folder_gone_in_mid_walk_is_counted_and_the_next_folder_is_still_read(make, isolated_env, tmp_path):
    log: list[str] = []
    t = Tools(card_console(make, GONE, log), isolated_env, tmp_path, policy=roots())
    text = await find(t, "x.3dsx", "/3ds")
    got = data(text)
    assert text.startswith("OK: incomplete: 1 folder(s) could not be listed (first: /3ds/gone: not_found); ")
    assert [m["path"] for m in got["matches"]] == ["/3ds/a/x.3dsx", "/3ds/b/x.3dsx"] and log == ["/3ds", "/3ds/a", "/3ds/gone", "/3ds/b"]
    assert got["unread"] == 1 and got["error"] == "/3ds/gone: not_found"


async def test_j2_a_complete_walk_has_no_incomplete_text(make, isolated_env, tmp_path):
    text = await find(Tools(card_console(make, {"/3ds": [("a", True)], "/3ds/a": [("x.txt", False)]}, []), isolated_env, tmp_path, policy=roots()),
                      "x.txt", "/3ds")
    assert "incomplete" not in text and data(text)["unread"] == 0 and data(text)["truncated"] is False


async def test_j2_a_budget_that_ends_inside_a_subfolders_list_says_so(make, isolated_env, tmp_path):
    card = {"/3ds": [("top.3dsx", False), ("a", True), ("b", True)], "/3ds/a": [("x.3dsx", False)], "/3ds/b": [("x.3dsx", False)]}
    log: list[str] = []
    t = timed_tools(make, isolated_env, tmp_path, card, log, {"/3ds/a": 60.0})
    text = await find(t, "*.3dsx", "/3ds")
    got = data(text)
    assert text.startswith("OK: incomplete: the walk's time ran out in a folder's listing; ")
    assert got["truncated"] is True and got["budget_end"] is True and [m["path"] for m in got["matches"]] == ["/3ds/top.3dsx"] and "/3ds/b" not in log


async def test_j2_a_budget_that_ends_inside_the_roots_list_is_ok_and_incomplete_not_failed(make, isolated_env, tmp_path):
    t = timed_tools(make, isolated_env, tmp_path, GONE, [], {"/3ds": 60.0})
    text = await find(t, "*", "/3ds")
    got = data(text)
    assert text.startswith("OK: incomplete: ") and got["truncated"] is True and got["budget_end"] is True and got["seen"] == 0


async def test_j2_a_real_drop_at_the_root_stays_failed(make, isolated_env, tmp_path):
    t = Tools(card_console(make, GONE, [], drops={"/3ds": 0.0}), isolated_env, tmp_path, policy=roots())
    text = await find(t, "*", "/3ds")
    assert text.startswith("FAILED") and "link_lost" in text


async def test_j2_a_real_drop_in_a_subfolder_stops_the_walk_without_a_budget_end(make, isolated_env, tmp_path):
    log: list[str] = []
    t = Tools(card_console(make, GONE, log, drops={"/3ds/a": 0.0}), isolated_env, tmp_path, policy=roots())
    text = await find(t, "x.3dsx", "/3ds")
    got = data(text)
    assert text.startswith("OK: incomplete: the link dropped (/3ds/a: link_lost); ") and got["truncated"] is True and got["budget_end"] is False
    assert "/3ds/b" not in log


async def test_j6_exactly_max_entries_on_the_card_is_not_truncated(make, isolated_env, tmp_path):
    card = {"/3ds": [(f"f{i}.txt", False) for i in range(10)]}
    t = Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots())
    text = await find(t, "*", "/3ds", max_entries=10)
    assert data(text)["truncated"] is False and data(text)["seen"] == 10 and "incomplete" not in text


async def test_j6_one_more_entry_than_the_cap_is_truncated_and_says_so(make, isolated_env, tmp_path):
    card = {"/3ds": [(f"f{i}.txt", False) for i in range(11)]}
    t = Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots())
    text = await find(t, "*", "/3ds", max_entries=10)
    assert data(text)["truncated"] is True and text.startswith("OK: incomplete: stopped at max_entries")


async def test_j6_the_cap_reached_with_a_folder_still_queued_is_truncated(make, isolated_env, tmp_path):
    card = {"/3ds": [("a", True)], "/3ds/a": [("x.txt", False)]}
    t = Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots())
    assert data(await find(t, "*", "/3ds", max_entries=1))["truncated"] is True
