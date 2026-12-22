"""FTP-F2a step 0: the link wall of the generic file tools refuses the kit's folders (they may only be stat-ed).

``LinkFiles.mac_refusal`` had no rule for ``in_kit_tree``: ``wall("write", "/3ds-mcp/kit/req-1.txt")`` was allowed."""

import pytest

from threeds_mcp.files.tools import LinkFiles

OPS = [
    ("write", "/3ds-mcp/kit/req-1.txt", None),
    ("mkdir", "/3ds-mcp/kit/sub", None),
    ("rename", "/3ds-mcp/kit/req-1.txt", "/3ds-mcp/other.txt"),
    ("rename", "/3ds-mcp/other.txt", "/3ds-mcp/kit/req-2.txt"),
    ("delete", "/3ds-mcp/kit/req-1.txt", None),
    ("delete", "/3ds-mcp/KIT/plugins/a.3gx", None),
    ("write", "/3ds-mcp/kit", None),
    ("delete", "/3ds-mcp/kit", None),
    ("rename", "/3ds-mcp/kit", "/3ds-mcp/kit2", ),
    ("delete", "/3ds-mcp", None),  # a folder that holds the kit's inbox
    ("write", "/luma/kit/res-1.txt", None),
    ("delete", "/luma/kit", None),
    ("delete", "/luma", None),
]


@pytest.fixture
def files():
    return LinkFiles(None)  # type: ignore[arg-type]  # the Mac's wall never touches the runner when it refuses


@pytest.mark.parametrize("op,path,path2", OPS)
def test_a_generic_change_in_or_over_the_kit_folders_is_refused(files, op, path, path2):
    refusal = files.wall(op, path, path2, ())
    assert refusal is not None and refusal.code == "path_policy", (op, path, refusal)


@pytest.mark.parametrize("op,path,path2", [o for o in OPS if o[1].startswith("/3ds-mcp/kit")][:3])
def test_the_kit_rule_is_in_the_macs_first_wall(files, op, path, path2):
    assert files.mac_refusal(op, path, path2) is not None


def test_a_legal_write_beside_the_kit_folder_still_passes(files):
    assert files.wall("write", "/3ds-mcp/kitchen/notes.txt", None, ()) is None
    assert files.wall("write", "/3ds-mcp/kit-notes.txt", None, ()) is None
    assert files.wall("mkdir", "/3ds-mcp/work", None, ()) is None
    assert files.wall("rename", "/3ds-mcp/a.txt", "/3ds-mcp/b.txt", ()) is None


def test_the_kit_clients_own_put_seam_may_write_its_plugin_and_mod_names(files):
    assert files.wall("write", "/3ds-mcp/kit/plugins/" + "a" * 64 + ".3gx", None, (), kit_own=True) is None
    assert files.wall("mkdir", "/3ds-mcp/kit/plugins", None, (), kit_own=True) is None
    assert files.wall("write", "/3ds-mcp/kit/plugins/" + "a" * 64 + ".3gx", None, ()) is not None
