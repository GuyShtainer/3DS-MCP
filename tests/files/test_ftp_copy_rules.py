"""T15, the copy column of FULL-FTP-PLAN 4.1: what the FTP road lists and copies, and what it may change, one path per kind of place,
with each of the three permissions off once."""

from __future__ import annotations

import pytest

from threeds_mcp.files import policy
from threeds_mcp.files.policy import Policy, ftp_change_refusal, ftp_copy_refusal

# (folder, name) as ftpd lists them
CLOSED = [
    ("/luma", "mcp"), ("/luma/mcp", "key.bin"), ("/LUMA/MCP", "Grants.txt"), ("/backup/card/luma/mcp", "key.bin"), ("/x/LUMA", "Mcp"),
    ("/3ds/ftpd", "ftpd.cfg"), ("/config/FTPD", "ftpd.cfg"), ("/ftpd", "ftpd.cfg.mcp-ftp-old"), ("/luma", "kit"), ("/luma/kit", "journal.txt"),
    ("/3ds-mcp", "card-tag.txt"), ("/old/3ds-mcp", "CARD-TAG.TXT"),
]
COPIED = [
    ("/", "luma"), ("/", "boot.firm"), ("/luma", "config.ini"), ("/Nintendo 3DS", "ab"), ("/boot9strap", "x.firm"),
    ("/", "LUMA~1"), ("/3ds/JKSV", "a.sav"), ("/3ds-mcp/link", "ticket"), ("/3ds-mcp/probe", "answer.txt"), ("/3ds-mcp/kit", "req-1.txt"),
    ("/3ds", "x.3dsx"), ("/", "pack.zip"), ("/cias", "game.cia"), ("/roms", "game.nds"), ("/gm9/out", "dump.bin"), ("/3ds/ftpd", "other.cfg"),
]


@pytest.mark.parametrize("folder,name", CLOSED)
def test_t15_a_closed_place_is_neither_listed_nor_copied_at_any_depth(folder, name):
    assert ftp_copy_refusal(folder, name) is not None


@pytest.mark.parametrize("folder,name", COPIED)
def test_t15_everything_else_is_copied(folder, name):
    assert ftp_copy_refusal(folder, name) is None


def test_t15_games_off_refuses_games_and_still_copies_apps_and_archives(monkeypatch):
    monkeypatch.setattr(policy, "FTP_GAMES_TO_MAC", False)
    assert ftp_copy_refusal("/cias", "game.CIA") and ftp_copy_refusal("/roms", "game.nds") and ftp_copy_refusal("/x", "title.app")
    for name in ("x.3dsx", "a.zip", "a.7z", "a.rar", "a.elf", "notes.txt"):
        assert ftp_copy_refusal("/3ds", name) is None, name


def test_t15_gm9_off_refuses_that_folder_only(monkeypatch):
    monkeypatch.setattr(policy, "FTP_GM9_OUT", False)
    assert ftp_copy_refusal("/gm9", "out") and ftp_copy_refusal("/GM9/Out/sub", "a.bin")
    assert policy.under_gm9_out("/GM9/Out/a.txt") and not policy.under_gm9_out("/gm9/outside")
    assert ftp_copy_refusal("/gm9", "scripts") is None and ftp_copy_refusal("/backup/gm9/out", "a.bin") is None


NEVER_CHANGED = [
    "/luma/x", "/Nintendo 3DS/x", "/boot9strap/x", "/sub/boot.firm", "/sub/boot.3dsx", "/boot.nds", "/x.firm", "/saves/a", "/x/a.sav",
    "/3ds/Checkpoint/saves-of/a.bin", "/3ds/JKSM/new.bin", "/3ds-mcp/link/a", "/3ds-mcp/probe/a", "/3ds-mcp/kit/a", "/3ds-mcp/card-tag.txt",
    "/a/luma/mcp/x", "/3ds/ftpd/ftpd.cfg", "/LUMA~1/x",
]


@pytest.mark.parametrize("path", NEVER_CHANGED)
def test_a_protected_place_takes_no_change_even_for_a_new_name(path):
    assert ftp_change_refusal("write", path, False) is not None


def test_outside_the_two_folders_ftp_only_adds(monkeypatch):
    assert ftp_change_refusal("write", "/cias/new.txt", False) is None and ftp_change_refusal("mkdir", "/new", False) is None
    assert "exists already" in (ftp_change_refusal("write", "/cias/new.txt", True) or "")
    for op in ("rename", "delete"):
        assert 'route="link"' in (ftp_change_refusal(op, "/cias/a.txt", True) or ""), op
    assert ftp_change_refusal("write", "/3ds/app/a.bin", True) is None and ftp_change_refusal("delete", "/3ds-mcp/x/a", True) is None
    assert ftp_change_refusal("delete", "/3ds", True)
    monkeypatch.setattr(policy, "FTP_NEW_FILES_ANYWHERE", False)
    assert 'route="link"' in (ftp_change_refusal("write", "/cias/new.txt", False) or "")
    assert ftp_change_refusal("write", "/3ds/app/a.bin", True) is None


def test_the_card_tag_is_closed_to_the_policy_of_every_road():
    wide = Policy(lambda: ["sdmc:/3ds-mcp"], lambda: ["sdmc:/3ds-mcp"], lambda: [])
    for tag in ("sdmc:/3ds-mcp/card-tag.txt", "sdmc:/3DS-MCP/Card-Tag.txt"):
        assert not wide.can_read(tag) and not wide.can_stat(tag)
