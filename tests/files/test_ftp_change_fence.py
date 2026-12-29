"""FTP-F3 part a, step 3: the change fence of the FTP road (FTP-PLAN 4.1) and the two additions to policy.py it uses."""

from __future__ import annotations

import pytest

from threeds_mcp.files.ftpfence import SAVE_FIX, change_fence
from threeds_mcp.files import policy as ftp_rules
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


# ---- T15: the columns "add a new file" and "replace, rename, delete" of FULL-FTP-PLAN 4.1, one path per cell class ------------------------
CLOSED_PLACES = [
    "/luma/mcp/key.bin", "/cias/backup/luma/mcp/x.bin", "/3ds/ftpd/ftpd.cfg", "/luma/kit/x.txt", "/3ds-mcp/card-tag.txt",
    "/luma/x.bin", "/nintendo 3ds/x.bin", "/boot9strap/x.bin", "/cias/boot.firm", "/cias/boot.3dsx", "/boot.firm", "/x.firm",
    "/3ds/app/save.dat", "/cias/x.sav", "/3ds-mcp/link/x.txt", "/3ds-mcp/probe/x.txt", "/3ds-mcp/kit/x.txt", "/cias/LUMA~1", "/cias/x.mcp-part",
]


@pytest.mark.parametrize("path", CLOSED_PLACES)
def test_t15_a_closed_place_takes_no_new_file_and_no_change(path):
    files = files_with(APP)
    for op in ("write", "replace", "mkdir", "delete"):
        assert refusal_text(files, op, path) is not None, op


def test_t15_a_file_at_the_card_root_stays_closed_and_a_new_top_folder_does_not():
    """The Mac's never-write list keeps every file at the card root (narrower than the plan's "everything else"); a folder is no file."""
    assert refusal_text(files_with(), "write", "/root-file.txt") is not None
    assert change_fence(files_with(), "mkdir", "/newtop") is None


@pytest.mark.parametrize("path", ["/3ds/x.bin", "/3ds-mcp/x.txt", "/3DS/deep/x.bin"])
def test_t15_the_two_main_folders_add_replace_rename_and_delete(path):
    files = files_with()
    for op in ("write", "replace", "delete"):
        assert change_fence(files, op, path) is None, op
    assert change_fence(files, "rename", path, "/3ds/other.bin") is None


@pytest.mark.parametrize("path", ["/cias/x.cia.txt", "/roms/game.3dsx", "/gm9/x.bin", "/gm9/out/x.bin", "/newtop/a/b.bin"])
def test_t15_anywhere_else_takes_a_new_file_and_nothing_else(path):
    files = files_with()
    assert change_fence(files, "write", path) is None and change_fence(files, "mkdir", path) is None
    inside = "/3ds/in" + path[path.rindex("."):]  # the same ending: the image-rename rule is not what answers here
    for op, one, other in (("replace", path, None), ("delete", path, None), ("rename", path, inside), ("rename", inside, path)):
        text = refusal_text(files, op, one, other)  # out of the two folders is not an add
        assert text is not None, (op, one, other)
        assert ('route="link"' in text) == (not path.startswith("/gm9/")), (op, text)  # the link never writes /gm9 either


def test_t15_with_new_files_anywhere_off_only_the_link_adds_outside(monkeypatch):
    monkeypatch.setattr(ftp_rules, "FTP_NEW_FILES_ANYWHERE", False)
    for path in ("/roms/x.bin", "/gm9/x.bin"):
        assert refusal_text(files_with(), "write", path) is not None
    assert change_fence(files_with(), "write", "/3ds/x.bin") is None


def test_the_links_own_wall_still_keeps_gm9_closed():
    assert files_with().mac_refusal("write", "/gm9/x.bin", None) is not None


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
