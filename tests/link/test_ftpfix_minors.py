"""FTPFIX m4 (ls), m6 to m9, m11 and the cancel of every change on the FTP road, through the gate."""

from __future__ import annotations

import dataclasses
import time

import anyio
import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_exists import free_port
from tests.link.test_ftp_put_tool import NEW, OLDB, X, Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.config import ConfigError
from threeds_mcp.files import ftpconn
from threeds_mcp.files.ftpconn import FtpConn
from threeds_mcp.link.detect import Detection
from threeds_mcp.server.fixlines import with_fix_line
from threeds_mcp.server.results import Reason, ResultClass

pytestmark = pytest.mark.anyio


# ---- m4: ls says how many lines it could not read ----------------------------------------------------------------------------------
async def test_m4_ls_names_the_unread_lines_in_its_text_and_data(rigs, monkeypatch):
    real = FtpConn.list

    def with_unread(self, path):
        got = real(self, path)
        return dataclasses.replace(got, value=dataclasses.replace(got.value, unread=2))

    monkeypatch.setattr(FtpConn, "list", with_unread)
    with ModelFtpd({"/3ds-mcp/a.txt": b"x"}) as card:
        text = await rigs(card.port).h.text("n3ds_ls", path="/3ds-mcp")
        assert text.startswith("OK") and "2 lines of ftpd's listing could not be read" in text and '"unread": 2' in text, text


# ---- m6: a forced change asks the link again when its answer is old --------------------------------------------------------------------
async def test_m6_a_forced_change_detects_again_when_the_cached_link_answer_is_60_s_old(rigs):
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        calls: list[int] = []
        r.table._detector = lambda: (calls.append(1), Detection("stock", "unreachable", "n", 100.0))[1]
        r.table._now = lambda: 100.0
        r.table._detection = Detection("link", "", "", 40.0)
        text = await r.h.text("n3ds_mkdir", path="/3ds/newdir", route="ftp")
        assert calls == [1], (calls, text)
        calls.clear()
        r.table._detection = Detection("link", "", "", 90.0)  # 10 s old: not asked again
        await r.h.text("n3ds_mkdir", path="/3ds/newdir2", route="ftp")
        assert calls == []


# ---- m7: a fault before connecting is not "ftpd found" ---------------------------------------------------------------------------------
async def test_m7_an_unreadable_login_is_not_booked_as_ftpd_found_and_the_text_names_the_section(rigs, monkeypatch):
    def broken(console_id=None):
        raise ConfigError("bad")

    monkeypatch.setattr(ftpconn, "read_ftp_login", broken)
    r = rigs(free_port())
    r.ftp._login = "config"
    text = await r.put(data=b"hello", path="/3ds-mcp/up.bin", route="ftp")
    assert "[ftp]" in text and r.look.found is not True and r.look.looks == 0, (text, r.look.found, r.look.looks)


# ---- m8: stock replies carry their road --------------------------------------------------------------------------------------------------
async def test_m8_a_refused_and_a_failed_stock_reply_carry_route_stock_for_put_and_rm(rigs):
    r = rigs(free_port())
    refused_put = await r.put(data=b"hello", path="sdmc:/3ds-mcp/z.sav")
    assert refused_put.startswith("REFUSED") and '"route": "stock"' in refused_put, refused_put
    failed_rm = await r.h.text("n3ds_rm", path="sdmc:/3ds-mcp/never-made.bin", route="stock")
    assert failed_rm.startswith(("FAILED", "REFUSED")) and '"route": "stock"' in failed_rm, failed_rm
    folder = await r.h.text("n3ds_rm", path="sdmc:/3ds-mcp/dir", recursive=True, route="stock")
    assert folder.startswith("REFUSED") and '"route": "stock"' in folder, folder
    failed_put = await r.put(data=b"x", path="sdmc:/3ds-mcp/a/b/c/d.bin", route="stock")
    assert failed_put.startswith(("FAILED", "REFUSED")) and '"route": "stock"' in failed_put, failed_put


# ---- m9: the fix line of ftp_error is neutral -----------------------------------------------------------------------------------------------
def test_m9_the_ftp_error_line_makes_no_claim_that_a_number_exists():
    line = with_fix_line(Reason.FTP_ERROR, "the old file is back", ResultClass.FAILED)
    assert "Read the text" in line and "answered with an error" not in line and "when there is one" in line, line


# ---- m11: one line in the run's record per change ----------------------------------------------------------------------------------------
async def test_m11_mkdir_rename_and_rm_write_one_record_line_each_with_the_path(rigs):
    with ModelFtpd({"/3ds/old.txt": b"x", "/3ds/gone.txt": b"y"}) as card:
        r = rigs(card.port)
        assert (await r.h.text("n3ds_mkdir", path="/3ds/newdir")).startswith("OK")
        assert (await r.h.text("n3ds_rename", source="/3ds/old.txt", target="/3ds/new.txt")).startswith("OK")
        assert (await r.h.text("n3ds_rm", path="/3ds/gone.txt")).startswith("OK")
        rows = r.rig.run.records("ftp_change")
        assert [(row["op"], row["path"], row["outcome"]) for row in rows] == [
            ("mkdir", "/3ds/newdir", "OK"), ("rename", "/3ds/old.txt", "OK"), ("rm", "/3ds/gone.txt", "OK")], rows
        assert rows[1]["target"] == "/3ds/new.txt" and all(row["route"] == "ftp" for row in rows)
        refused = await r.h.text("n3ds_rm", path="/3ds/x/save.srm")  # a refusal sent nothing: no line
        assert refused.startswith("REFUSED") and len(r.rig.run.records("ftp_change")) == 3


# ---- cancel: one per change, while its command is held -----------------------------------------------------------------------------------
HOLD_S = 1.5


async def cancelled(r: Rig, tool: str, **args) -> str:
    """Cancel the call 0.5 s in, while the held command is still running. The gate shields the worker, so the reply (when one comes back)
    is the truth about the card after the command finished; the test reads both."""
    got: list[str] = []
    with anyio.move_on_after(0.5) as scope:
        got.append(await r.h.text(tool, **args))
    assert scope.cancel_called, got
    await anyio.sleep(HOLD_S + 1.0)  # the worker thread finishes whatever it was doing
    return got[0] if got else ""


def holding(verb: str, match):
    def hook(got_verb: str, arg: str) -> None:
        if got_verb == verb and match(arg):
            time.sleep(HOLD_S)

    return hook


def src(r: Rig):
    r.source.write_bytes(NEW)
    return r.source


async def test_cancel_a_put_while_step_4_is_held_never_loses_both_copies_and_never_says_ok_falsely(rigs):
    with ModelFtpd({X: OLDB}, on_command=holding("RNFR", lambda arg: arg == X)) as card:
        r = rigs(card.port)
        text = await cancelled(r, "n3ds_put", local=str(src(r)), path=X)
        assert any(data in (OLDB, NEW) for data in card.files.values()), card.files  # a whole file is on the card
        if text.startswith("OK"):
            assert card.files == {X: NEW}


async def test_cancel_a_rename_while_its_rnfr_is_held_leaves_one_of_the_two_names(rigs):
    with ModelFtpd({"/3ds/a.txt": b"x"}, on_command=holding("RNFR", lambda arg: True)) as card:
        r = rigs(card.port)
        text = await cancelled(r, "n3ds_rename", source="/3ds/a.txt", target="/3ds/b.txt")
        assert set(card.files) in ({"/3ds/a.txt"}, {"/3ds/b.txt"}) and list(card.files.values()) == [b"x"], card.files
        if text.startswith("OK"):
            assert set(card.files) == {"/3ds/b.txt"}


async def test_cancel_an_rm_while_its_dele_is_held_loses_nothing_but_the_file(rigs):
    with ModelFtpd({"/3ds/a.txt": b"x", "/3ds/keep.txt": b"k"}, on_command=holding("DELE", lambda arg: True)) as card:
        r = rigs(card.port)
        text = await cancelled(r, "n3ds_rm", path="/3ds/a.txt")
        assert card.files.get("/3ds/keep.txt") == b"k"
        if text.startswith("OK"):
            assert "/3ds/a.txt" not in card.files


async def test_cancel_a_mkdir_while_its_mkd_is_held_leaves_a_whole_state(rigs):
    with ModelFtpd({}, {"/3ds"}, on_command=holding("MKD", lambda arg: True)) as card:
        r = rigs(card.port)
        text = await cancelled(r, "n3ds_mkdir", path="/3ds/newdir")
        if text.startswith("OK"):
            assert "/3ds/newdir" in card.dirs
        assert "/3ds" in card.dirs
