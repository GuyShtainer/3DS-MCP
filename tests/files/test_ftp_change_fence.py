"""FTP-F3 part a, step 3: the change fence of the FTP road (FTP-PLAN 4.1) and the two additions to policy.py it uses."""

from __future__ import annotations

import pytest

from threeds_mcp.files.ftpfence import GRANT_FIX, SAVE_FIX, change_fence
from threeds_mcp.files.policy import GrantNeed, Policy, grant_need
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, ResultClass

APP = Manifest(
    name="app", title_id="0004000000AABBCC", process_name="APP",
    saves=("sdmc:/3ds/app/save.dat",), optional_saves=("sdmc:/3ds/app/opt.bin",), backup=("sdmc:/3ds/app/bak/",),
    logs=("sdmc:/3ds/app/log/",), writable=("sdmc:/3ds/app/out/",),
)


def files_with(*manifests: Manifest) -> LinkFiles:
    """A LinkFiles whose runner is never used: the fence reads only its policy and path form."""
    return LinkFiles(None, Policy(lambda: list(manifests), lambda: [], lambda: []))  # type: ignore[arg-type]


def refusal_text(files: LinkFiles, op: str, path: str, path2: str | None = None) -> str | None:
    result = change_fence(files, op, path, path2)
    if result is None:
        return None
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.PATH_POLICY
    assert "route" not in result.data  # the link's render would write route="link": only the message is taken
    return result.text


# the paths of T11's put rows: each must be refused by the fence, with its own words
FENCED_WRITES = [
    ("/luma/mcp/x.bin", "protect"), ("/luma/mcp/key.bin", "protect"), ("/3ds-mcp/probe/x.txt", "probe"),
    ("/3ds-mcp/kit/req-1.txt", "kit"), ("/luma/kit/journal.txt", "kit"), ("/boot.3dsx", "protect"), ("/3ds/boot.3dsx", "protect"),
    ("/root-file.txt", "protect"), ("/3ds-mcp/testapp/boot.txt", "log"), ("/3ds/boot.txt", "log"), ("/3ds-mcp/link/x.txt", "protect"),
]


@pytest.mark.parametrize("path,word", FENCED_WRITES)
def test_t11_a_fenced_path_is_refused_for_a_write(path, word):
    text = refusal_text(files_with(APP), "write", path)
    assert text is not None and path in text


def test_t11_a_folder_that_only_the_console_can_check_names_no_tool():
    text = refusal_text(files_with(), "write", "/roms/game.3dsx")
    assert text is not None and GRANT_FIX in text
    assert "n3ds_grant_folder" not in text and "Ask the user" not in text


def test_the_kit_check_stands_on_its_own_without_the_link_rule(monkeypatch):
    """``mac_refusal`` already refuses the kit folders (FTP-F2a step 0); the fence must not rely on it."""
    files = files_with()
    monkeypatch.setattr(LinkFiles, "mac_refusal", lambda self, op, path, path2, **kw: None)
    for path in ("/3ds-mcp/kit/req-1.txt", "/luma/kit/res-1.txt"):
        text = refusal_text(files, "write", path)
        assert text is not None and "kit" in text


@pytest.mark.parametrize("op,path,path2", [
    ("write", "/3ds/app.3dsx", None), ("write", "/3ds/app.3dsx.mcp-ftp-a1b2c3", None), ("rename", "/3ds/app.3dsx", "/3ds/app.3dsx.mcp-ftp-old"),
    ("rename", "/3ds/app.3dsx.mcp-ftp-a1b2c3", "/3ds/app.3dsx"), ("delete", "/3ds/app.3dsx.mcp-ftp-old", None), ("write", "/3ds-mcp/x.txt", None),
    ("write", "/3ds/app/out/x.bin", None),
])
def test_the_names_of_a_put_pass(op, path, path2):
    assert change_fence(files_with(APP), op, path, path2) is None


def test_a_rename_of_an_image_to_a_plain_name_is_refused_with_the_links_words():
    text = refusal_text(files_with(), "rename", "/3ds/game.gba", "/3ds/game.txt")
    assert text is not None and "never allows renaming a game image" in text


# ---- the save rule (T18, unit half) -------------------------------------------------------------------------------------------------
SAVE_PATHS = [
    "/3ds/app/save.dat", "/3ds/app/opt.bin", "/3ds/app/bak/one.bin", "/3ds/app/bak", "/3ds/APP/SAVE.DAT", "/3ds/other/x.sav", "/3ds/other/X.SAV",
    "/3ds/other/x.SaV.mcp-ftp-old", "/3ds/other/x.sav.mcp-ftp-a1b2c3", "/3ds/app/save.dat.mcp-ftp-a1b2c3", "/3ds/app/save.dat.mcp-ftp-old",
]


@pytest.mark.parametrize("path", SAVE_PATHS)
def test_t18_a_save_is_refused_over_ftp_for_every_op(path):
    for op, other in (("write", None), ("delete", None), ("rename", "/3ds/elsewhere.bin")):
        text = refusal_text(files_with(APP), op, path, other)
        assert text is not None and SAVE_FIX in text, (op, path, text)


def test_t18_a_save_name_in_the_target_of_a_rename_is_refused_too():
    text = refusal_text(files_with(APP), "rename", "/3ds/app/out/x.bin", "/3ds/app/save.dat")
    assert text is not None and SAVE_FIX in text


def test_t18_a_sav_in_no_manifest_is_refused_and_a_plain_file_next_to_a_save_is_not():
    assert SAVE_FIX in (refusal_text(files_with(), "write", "/3ds/x.sav") or "")
    assert change_fence(files_with(APP), "write", "/3ds/app/save.dat.txt") is None
    assert change_fence(files_with(APP), "write", "/3ds/app/saved.dat") is None


def test_t18_a_folder_that_holds_a_save_cannot_be_renamed_or_deleted_over_ftp():
    saves_only = Manifest(name="s", title_id="0004000000AABBCC", process_name="S", saves=("sdmc:/3ds/app/save.dat",))
    for op in ("rename", "delete"):
        text = refusal_text(files_with(saves_only), op, "/3ds/app", "/3ds/app2" if op == "rename" else None)
        assert text is not None and SAVE_FIX in text


# ---- policy.py: the two additions ---------------------------------------------------------------------------------------------------
def test_save_prefixes_are_the_three_manifest_lists_and_nothing_else():
    keys = Policy(lambda: [APP], lambda: [], lambda: []).save_prefixes()
    assert sorted(keys) == sorted(["sdmc:/3ds/app/save.dat", "sdmc:/3ds/app/opt.bin", "sdmc:/3ds/app/bak"])


@pytest.mark.parametrize("op,path,grants,expected", [
    ("write", "/roms/x.bin", (), GrantNeed("/roms", False)),
    ("write", "/roms/x.bin", ("/roms",), None),
    ("mkdir", "/newtop", (), GrantNeed("/newtop", True)),
    ("write", "/3ds/x.bin", (), None),
    ("write", "/luma/x.bin", (), None),
    ("write", "/x.bin", (), None),
])
def test_grant_need_says_whether_a_grant_could_have_opened_a_path(op, path, grants, expected):
    assert grant_need(op, path, grants) == expected
