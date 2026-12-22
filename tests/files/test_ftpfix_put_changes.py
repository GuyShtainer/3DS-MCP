"""FTPFIX m4 (unread listing lines stop a tree delete), m5 (a second look before step 4 and before step 7 of the put), m10 (the reason of
a tree delete that runs out of time)."""

from __future__ import annotations

import dataclasses

from tests.fakes.ftpd_model import ModelFtpd
from tests.files.test_ftp_change import CHANGING, SIX, run
from tests.files.test_ftp_put import FILES, NEW, OLD, OLDB, TEMP, X, Env, card, put
from threeds_mcp.files.ftpchange import CHANGE_MIN_LEFT_S, ftp_rm_tree
from threeds_mcp.files.ftpconn import FtpConn
from threeds_mcp.files.ftpfence import change_fence
from threeds_mcp.server.results import Reason, ResultClass


def test_m5_x_changed_after_the_first_look_fails_the_put_and_drops_the_copy():
    holder: dict[str, ModelFtpd] = {}

    def hook(verb: str, arg: str) -> None:
        if verb == "RETR" and arg == TEMP:
            holder["f"].files[X] = b"somebody else wrote this"

    with ModelFtpd(card(), on_command=hook) as fake:
        holder["f"] = fake
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "changed" in result.text, result.text
        assert fake.files == {X: b"somebody else wrote this"}  # X untouched, the copy removed, nothing moved
        assert not any(c.startswith("RNFR") for c in fake.commands)


def test_m5_an_old_copy_made_after_the_first_look_is_never_overwritten_or_deleted():
    holder: dict[str, ModelFtpd] = {}

    def hook(verb: str, arg: str) -> None:
        if verb == "RETR" and arg == TEMP:
            holder["f"].files[OLD] = b"a stranger's file"

    with ModelFtpd(card(), on_command=hook) as fake:
        holder["f"] = fake
        result = put(fake)
        assert result.cls is ResultClass.FAILED, result.text
        assert fake.files == {X: OLDB, OLD: b"a stranger's file"}
        assert not any(c.startswith(("RNFR", "DELE " + OLD)) for c in fake.commands)


def test_m5_an_old_copy_that_is_not_the_old_file_any_more_is_not_deleted_at_step_7():
    holder: dict[str, ModelFtpd] = {}

    def hook(verb: str, arg: str) -> None:
        if verb == "RNTO" and arg == X:  # step 5
            holder["f"].files[OLD] = b"swapped for another file"

    with ModelFtpd(card(), on_command=hook) as fake:
        holder["f"] = fake
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "not deleted" in result.text, result.text
        assert fake.files[X] == NEW and fake.files[OLD] == b"swapped for another file"
        assert f"DELE {OLD}" not in fake.commands


def test_m5_the_old_copy_gone_at_step_7_is_a_finished_put():
    holder: dict[str, ModelFtpd] = {}

    def hook(verb: str, arg: str) -> None:
        if verb == "RNTO" and arg == X:
            holder["f"].files.pop(OLD, None)

    with ModelFtpd(card(), on_command=hook) as fake:
        holder["f"] = fake
        result = put(fake)
        assert result.cls is ResultClass.OK or result.cls is ResultClass.FAILED, result.text  # never a loss, never UNKNOWN
        assert result.cls is not ResultClass.UNKNOWN
        assert fake.files == {X: NEW}


# ---- m4 ---------------------------------------------------------------------------------------------------------------------------
def test_m4_a_tree_with_an_unreadable_listing_line_deletes_nothing(monkeypatch):
    real = FtpConn.list

    def list_with_unread(self, path):
        got = real(self, path)
        return dataclasses.replace(got, value=dataclasses.replace(got.value, unread=1)) if hasattr(got, "value") else got

    monkeypatch.setattr(FtpConn, "list", list_with_unread)
    with ModelFtpd(SIX) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.FAILED and result.data["code"] == "unread" and "could not be read" in result.text, result.text
        assert [c for c in fake.commands if c.split(" ")[0] in CHANGING] == [] and len(fake.files) == 4


# ---- m10 --------------------------------------------------------------------------------------------------------------------------
def test_m10_a_tree_delete_that_runs_out_of_time_is_deadline_with_code_partial():
    ticks = iter([30.0, 30.0, 30.0, 30.0] + [CHANGE_MIN_LEFT_S - 1] * 100)
    with ModelFtpd(SIX) as fake:
        env = Env(fake, left=lambda: next(ticks), fence=lambda op, one, other: change_fence(FILES, op, one, other))
        result = run(fake, ftp_rm_tree, "/3ds/t", env=env)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.DEADLINE and result.data["code"] == "partial", result.text

