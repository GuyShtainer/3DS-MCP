"""KF1 step 3: over the link a game image or install file is never renamed to a plain name (it could then be read).

``mac_refusal`` had no image rule, so ``x.gba`` -> ``x.bin`` reached the console. Scripted console, frames counted."""

import pytest

from tests.link.test_m6b_fix import Tools, console_with
from tests.link.test_routing import anyio_backend, make  # noqa: F401 - fixtures
from threeds_mcp.link import frames

pytestmark = pytest.mark.anyio


@pytest.fixture
def tools(make, isolated_env, tmp_path):
    seen: list[int] = []
    return Tools(console_with(make, [], seen), isolated_env, tmp_path), seen


@pytest.mark.parametrize("old", ["/3ds-mcp/x.gba", "/3ds-mcp/X.NDS", "/3ds/app/a.cia", "/3ds-mcp/pack.zip", "/3ds/a.3dsx"])
async def test_an_image_renamed_to_a_plain_name_is_refused_with_nothing_sent(tools, old):
    t, seen = tools
    text = await t.text("n3ds_rename", source=old, target="/3ds-mcp/x.bin")
    assert text.startswith("REFUSED path_policy"), text
    assert seen == []


async def test_an_image_to_an_image_and_plain_to_anything_still_work(tools):
    t, seen = tools
    for old, new in (("/3ds-mcp/x.3dsx", "/3ds-mcp/y.3dsx"), ("/3ds-mcp/x.gba", "/3ds-mcp/y.nds"), ("/3ds-mcp/x.bin", "/3ds-mcp/y.gba"),
                     ("/3ds-mcp/x.bin", "/3ds-mcp/y.bin")):
        seen.clear()
        await t.text("n3ds_rename", source=old, target=new)
        assert frames.T_FS_RENAME in seen, (old, new, seen)  # it passed the Mac's walls and reached the console (the fake says no)


async def test_a_folder_rename_keeps_its_files_names_so_images_inside_stay_unreadable_by_name(tools):
    t, seen = tools
    await t.text("n3ds_rename", source="/3ds-mcp/games", target="/3ds-mcp/stuff")
    assert frames.T_FS_RENAME in seen  # allowed: the names inside do not change, and every reader refuses an image name
