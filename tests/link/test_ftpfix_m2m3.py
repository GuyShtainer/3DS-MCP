"""FTPFIX M2 (a folder is never renamed into itself, on both roads) and M3 (what counts as a save over FTP)."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_put_tool import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_m6b_fix import Tools, console_with
from tests.link.test_routing import anyio_backend, make  # noqa: F401 - fixtures
from threeds_mcp.link import frames

pytestmark = pytest.mark.anyio


# ---- M2 ---------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def tools(make, isolated_env, tmp_path):
    seen: list[int] = []
    return Tools(console_with(make, [], seen), isolated_env, tmp_path), seen


@pytest.mark.parametrize("target", ["/3ds-mcp/a/b", "/3ds-mcp/A/b", "/3ds-mcp/a/b/c"])
async def test_m2_link_a_folder_into_itself_is_refused_with_nothing_sent(tools, target):
    t, seen = tools
    text = await t.text("n3ds_rename", source="/3ds-mcp/a", target=target)
    assert text.startswith("REFUSED bad_argument") and "into itself" in text, text
    assert seen == []


async def test_m2_link_equal_names_a_case_change_and_a_sibling_keep_their_answers(tools):
    t, seen = tools
    for old, new in (("/3ds-mcp/a", "/3ds-mcp/a"), ("/3ds-mcp/a", "/3ds-mcp/A"), ("/3ds-mcp/a", "/3ds-mcp/ab")):
        seen.clear()
        text = await t.text("n3ds_rename", source=old, target=new)
        assert "into itself" not in text and frames.T_FS_RENAME in seen, (old, new, text, seen)


@pytest.mark.parametrize("target", ["/3ds/a/b", "/3ds/A/b"])
async def test_m2_ftp_a_folder_into_itself_is_refused_and_no_rnfr_is_sent(rigs, target):
    with ModelFtpd({"/3ds/a/x": b"x"}) as card:
        r = rigs(card.port)
        text = await r.h.text("n3ds_rename", source="/3ds/a", target=target)
        assert text.startswith("REFUSED bad_argument") and "into itself" in text and '"route": "ftp"' in text, text
        assert card.path_commands() == [] and set(card.files) == {"/3ds/a/x"}


async def test_m2_ftp_equal_names_and_a_sibling_keep_their_answers(rigs):
    with ModelFtpd({"/3ds/a/x": b"x"}, {"/3ds/ab0"}) as card:
        r = rigs(card.port)
        same = await r.h.text("n3ds_rename", source="/3ds/a", target="/3ds/a")
        assert same.startswith("FAILED") and '"code": "exists"' in same, same
        sibling = await r.h.text("n3ds_rename", source="/3ds/a", target="/3ds/ab")
        assert sibling.startswith("OK"), sibling


# ---- M3 ---------------------------------------------------------------------------------------------------------------------------
SAVES = ["/3ds/Checkpoint/saves/g/main", "/3ds/JKSM/Saves/g/main", "/3ds/x/EXTDATA/y", "/3ds/x/game.srm", "/3ds/x/save.DSV", "/3ds/x.sav.bak",
         "/3ds/x.sav.1", "/3ds/x/game.SRM"]
DELETES = ("DELE", "RMD", "RNFR", "RNTO", "STOR", "MKD")


def sent(card) -> list[str]:
    return [c for c in card.commands if c.split(" ")[0] in DELETES]


@pytest.mark.parametrize("path", SAVES)
async def test_m3_put_rename_and_rm_of_a_save_are_refused_with_no_command(rigs, path):
    with ModelFtpd({path: b"old"}, {"/3ds"}) as card:
        r = rigs(card.port)
        assert (await r.put(data=b"new", path=path)).startswith("REFUSED path_policy")
        assert (await r.h.text("n3ds_rename", source=path, target=path + "z")).startswith("REFUSED path_policy")
        assert (await r.h.text("n3ds_rename", source="/3ds/plain", target=path)).startswith("REFUSED path_policy")
        assert (await r.h.text("n3ds_rm", path=path)).startswith("REFUSED path_policy")
        assert sent(card) == [] and card.files[path] == b"old"


@pytest.mark.parametrize("path", SAVES)
async def test_m3_a_save_inside_a_tree_refuses_the_whole_recursive_delete(rigs, path):
    inside = "/3ds/tree/" + path.split("/3ds/", 1)[1]
    with ModelFtpd({"/3ds/tree/a": b"a", inside: b"s"}) as card:
        r = rigs(card.port)
        text = await r.h.text("n3ds_rm", path="/3ds/tree", recursive=True)
        assert text.startswith("REFUSED path_policy"), text
        assert sent(card) == []


@pytest.mark.parametrize("root", ["/3ds/Checkpoint", "/3ds/JKSM", "/3ds/JKSV", "/3ds/checkpoint"])
async def test_m3_the_root_folder_of_a_save_manager_is_refused_for_recursive_rm_and_rename(rigs, root):
    with ModelFtpd({f"{root}/readme.txt": b"r"}) as card:
        r = rigs(card.port)
        rm = await r.h.text("n3ds_rm", path=root, recursive=True)
        mv = await r.h.text("n3ds_rename", source=root, target="/3ds/gone")
        assert rm.startswith("REFUSED path_policy") and mv.startswith("REFUSED path_policy"), (rm, mv)
        assert sent(card) == []


async def test_m3_an_ordinary_name_is_still_changed(rigs):
    with ModelFtpd({"/3ds/plain/a.txt": b"a", "/3ds/savesx/b": b"b", "/3ds/x.savx": b"c"}) as card:
        r = rigs(card.port)
        for path in ("/3ds/plain/a.txt", "/3ds/savesx/b", "/3ds/x.savx"):
            assert (await r.h.text("n3ds_rm", path=path)).startswith("OK"), path
