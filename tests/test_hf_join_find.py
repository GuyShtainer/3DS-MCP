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


def card_console(make, card, log, *, clock=None, drops=None, errors=None):
    """A scripted console whose LIST answers from ``card``; a path in ``drops`` (path -> clock bump) adds the bump, then closes the connection;
    a path in ``errors`` (path -> error code) answers that error."""
    drops = drops or {}
    errors = errors or {}

    def list_handler(c, f):
        path, _ = frames._decode_path(f.payload, 0)
        log.append(path)
        if path in drops:
            if clock is not None:
                clock.bump += drops[path]
            raise ConnectionError  # the scripted console closes the socket: FAILED link_lost on the Mac
        if path in errors:
            return c.err(errors[path])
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


# -- J-8, J-7: masked rows carry no size or mtime; a wide folder is not read past what find may still use -------------------------


def test_j8_a_masked_row_carries_no_size_and_no_mtime():
    from threeds_mcp.files.tools import hide_game_files, scrub_title_names  # noqa: PLC0415
    row = {"name": "TID", "size": 123, "is_dir": False, "mtime": 99}
    title = scrub_title_names([{**row, "name": "0004000000AABBCC"}])[0]
    game = hide_game_files([{**row, "name": "game.cia"}])[0]
    assert title == {"name": "[a title id]", "is_dir": False} and game == {"name": "[a game file]", "is_dir": False}
    plain = scrub_title_names([{**row, "name": "n.txt"}])[0]
    assert plain == {**row, "name": "n.txt"}  # an ordinary row keeps both


async def test_j8_the_link_listing_masks_title_ids_and_game_files_without_size_or_mtime(make, isolated_env, tmp_path):
    card = {"/cias": [("0004000000AABBCC", True), ("game.cia", False), ("tool.3dsx", False)]}
    t = Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots())
    rows = data(await t.text("n3ds_ls", path="/cias"))["entries"]
    assert rows[0] == {"name": "[a title id]", "is_dir": True} and rows[1] == {"name": "[a game file]", "is_dir": False}
    assert rows[2]["size"] == 7 and rows[2]["mtime"] == 5


def paged_console(make, names, log, page=5):
    """A scripted console whose LIST of "/3ds" answers ``page`` names at a time (the start offset is in the request); logs every start."""
    def list_handler(c, f):
        path, end = frames._decode_path(f.payload, 0)
        start = struct.unpack_from("<I", f.payload, end)[0]
        log.append((path, start))
        chunk = names[start:start + page]
        body = b"".join(frames.encode_path(n) + struct.pack("<QBQ", 7, 0, 5) for n in chunk)
        c.ok(body + (b"\x01" if start + page < len(names) else b"\x00"))

    def scenario(conn):
        from tests.link.scripted import status_payload  # noqa: PLC0415
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_GRANT_LIST: lambda c, f: c.ok(b"\x00"),
                    frames.T_FS_LIST: list_handler})

    return make(scenario)


async def test_j7_find_reads_no_page_past_what_it_may_still_use(make, isolated_env, tmp_path):
    names = [f"f{i}.txt" for i in range(50)]
    log: list = []
    t = Tools(paged_console(make, names, log), isolated_env, tmp_path, policy=roots())
    got = data(await find(t, "*", "/3ds", max_entries=3))
    assert got["seen"] == 3 and got["truncated"] is True and log == [("/3ds", 0)]  # one page of 5, not ten


async def test_j7_without_a_cap_in_the_way_every_page_is_read(make, isolated_env, tmp_path):
    names = [f"f{i}.txt" for i in range(12)]
    log: list = []
    t = Tools(paged_console(make, names, log), isolated_env, tmp_path, policy=roots())
    got = data(await find(t, "*", "/3ds"))
    assert got["seen"] == 12 and got["truncated"] is False and [s for _, s in log] == [0, 5, 10]


def test_j9_the_not_bound_fix_line_names_the_b_key():
    from threeds_mcp.server.fixlines import FIX_LINES  # noqa: PLC0415
    from threeds_mcp.server.results import Reason  # noqa: PLC0415
    assert "Press b in the guard window" in FIX_LINES[Reason.GUARD_NOT_BOUND][0]


# -- R-1 to R-4: the re-check of the fixes ----------------------------------------------------------------------------------


async def test_r1_a_folder_below_max_depth_is_counted_and_named_in_the_text(make, isolated_env, tmp_path):
    card = {"/3ds": [("a", True)], "/3ds/a": [("b", True)], "/3ds/a/b": [("x.3dsx", False)]}
    t = Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots())
    text = await find(t, "x.3dsx", "/3ds", max_depth=2)
    assert text.startswith("OK: incomplete: 1 folder(s) below max_depth not listed; 0 matches") and data(text)["too_deep"] == 1


async def test_r1_a_walk_that_reached_every_folder_has_no_too_deep(make, isolated_env, tmp_path):
    card = {"/3ds": [("a", True)], "/3ds/a": [("x.3dsx", False)]}
    got = data(await find(Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots()), "x.3dsx", "/3ds", max_depth=2))
    assert got["too_deep"] == 0


async def test_r1_a_folder_skipped_by_the_policy_is_counted_without_a_name_and_is_not_incomplete(make, isolated_env, tmp_path):
    card = {"/3ds": [("app", True)], "/3ds/app": [("saves", True), ("x.3dsx", False)], "/3ds/app/saves": [("s.3dsx", False)]}
    text = await find(Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots()), "x.3dsx", "/3ds")
    assert text.startswith("OK: 1 folder(s) skipped by the policy; 1 matches") and "incomplete" not in text and "saves" not in text


async def test_r1_incomplete_comes_before_the_skipped_count(make, isolated_env, tmp_path):
    card = {"/3ds": [("app", True)], "/3ds/app": [("saves", True), ("b", True)], "/3ds/app/b": [("c", True)]}
    text = await find(Tools(card_console(make, card, []), isolated_env, tmp_path, policy=roots()), "x", "/3ds", max_depth=3)
    assert text.startswith("OK: incomplete: 1 folder(s) below max_depth not listed; 1 folder(s) skipped by the policy; ")


async def test_r2_a_page_that_ends_exactly_at_20000_still_proves_the_folder_goes_on(make, isolated_env, tmp_path):
    names = [f"f{i:05}.txt" for i in range(20002)]  # 250 pages of 80: the page boundary falls on 20000
    t = Tools(paged_console(make, names, [], page=80), isolated_env, tmp_path, policy=roots())
    text = await find(t, "f20001.txt", "/3ds", max_entries=20000)
    got = data(text)
    assert got["truncated"] is True and got["seen"] == 20000 and text.startswith("OK: incomplete: stopped at max_entries")


async def test_r2_ls_stops_at_the_list_cap_as_before(make, isolated_env, tmp_path, monkeypatch):
    monkeypatch.setattr("threeds_mcp.link.fsops.MAX_LIST_ENTRIES", 30)  # the real 20000 would need 250 scripted pages
    names = [f"f{i:03}.txt" for i in range(50)]
    t = Tools(paged_console(make, names, [], page=5), isolated_env, tmp_path, policy=roots())
    assert len(data(await t.text("n3ds_ls", path="/3ds"))["entries"]) == 30


async def test_r3_the_drop_names_its_own_folder_and_error_after_an_earlier_unreadable_folder(make, isolated_env, tmp_path):
    t = Tools(card_console(make, GONE, [], drops={"/3ds/b": 0.0}), isolated_env, tmp_path, policy=roots())
    text = await find(t, "x.3dsx", "/3ds")
    got = data(text)
    assert text.startswith("OK: incomplete: 1 folder(s) could not be listed (first: /3ds/gone: not_found); the link dropped (/3ds/b: link_lost); ")
    assert got["link_error"] == "/3ds/b: link_lost" and got["error"] == "/3ds/gone: not_found"


async def test_r4_an_inert_answer_in_a_subfolder_stops_the_walk(make, isolated_env, tmp_path):
    card = {"/3ds": [("a", True), ("b", True), ("c", True)], "/3ds/a": [], "/3ds/b": [], "/3ds/c": []}
    log: list[str] = []
    t = Tools(card_console(make, card, log, errors={"/3ds/a": frames.ErrorCode.INERT}), isolated_env, tmp_path, policy=roots())
    text = await find(t, "x", "/3ds")
    assert log == ["/3ds", "/3ds/a"] and text.startswith("OK: incomplete: the link dropped (/3ds/a: inert); ") and data(text)["unread"] == 0


async def test_r4_an_inert_answer_at_the_root_still_comes_back_as_it_did(make, isolated_env, tmp_path):
    t = Tools(card_console(make, GONE, [], errors={"/3ds": frames.ErrorCode.INERT}), isolated_env, tmp_path, policy=roots())
    text = await find(t, "x", "/3ds")
    assert text.startswith(("FAILED", "REFUSED", "UNKNOWN")) and "inert" in text
