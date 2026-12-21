"""KF1: the key folder ``sdmc:/luma/mcp`` is never readable, statable, sizable or listable, whatever the user's read list says.

Fails on the old policy: ``read_paths`` = ``sdmc:/luma`` made every file under ``/luma/mcp`` readable on the stock road, and
the link road let the settings and the grant list through (its console mirror stops only the two key names)."""

from __future__ import annotations

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.errflink import Rig
from tests.fakes.files import FakeLister, FakeVFileStub, build_sdfiles
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import state_dir
from threeds_mcp.files import build_file_tools
from threeds_mcp.files.policy import Policy, in_key_folder
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity

KEY_FILES = (
    "sdmc:/luma/mcp/key.bin",
    "sdmc:/luma/mcp/key.bin.tmp",
    "sdmc:/luma/mcp/config.ini",
    "sdmc:/luma/mcp/grants.txt",
    "sdmc:/luma/mcp",
    "sdmc:/LUMA/MCP/KEY.BIN",
    "sdmc:/Luma/Mcp/Config.ini",
    "sdmc:/luma/mcp/sub/deep.txt",
)
DUMP = "sdmc:/luma/dumps/arm11/crash_dump_00000001.dmp"
ERRLOG = "sdmc:/luma/errdisp.txt"


def policy(read_paths: tuple[str, ...]) -> Policy:
    return Policy(lambda: [], lambda: list(read_paths), lambda: [])


@pytest.mark.parametrize("read_paths", [("sdmc:/luma",), ("sdmc:/luma/",), ("sdmc:/luma/mcp",), ("sdmc:/",)])
@pytest.mark.parametrize("path", KEY_FILES)
def test_no_reader_of_the_policy_says_yes_for_the_key_folder(read_paths, path):
    pol = policy(read_paths)
    assert in_key_folder(path)
    assert not pol.can_read(path) and not pol.can_stat(path) and not pol.can_size(path) and not pol.can_list(path)


def test_the_dumps_folder_and_the_error_log_stay_readable():
    pol = policy(("sdmc:/luma",))
    assert pol.can_read(DUMP) and pol.can_stat(DUMP) and pol.can_size(DUMP) and pol.can_list("sdmc:/luma/dumps/arm11")
    assert pol.can_read(ERRLOG) and pol.can_read("sdmc:/luma/config.ini")  # only /luma/mcp is closed, not the rest of /luma
    assert not in_key_folder("sdmc:/luma/mcpx/a") and not in_key_folder("sdmc:/luma/dumps/mcp")


@pytest.fixture
def stock():
    stub = FakeVFileStub({"sdmc:/luma/mcp/key.bin": b"K" * 32, "sdmc:/luma/mcp/grants.txt": b"/3ds/x\n", DUMP: b"dump"})
    rig = make_rig(loaded(state_dir(), CALIBRATED))
    sd = build_sdfiles(rig, stub, read_paths=("sdmc:/luma",), lister=FakeLister())
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                              extra_specs=build_file_tools(rig.console, sd), directory=state_dir())
    yield Harness(rig, registry, gate, registry.build_mcp()), stub
    stub.close()


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["n3ds_get", "n3ds_exists"])
@pytest.mark.parametrize("path", ["sdmc:/luma/mcp/key.bin", "sdmc:/luma/mcp/grants.txt", "sdmc:/LUMA/mcp/Key.bin"])
async def test_the_stock_road_refuses_the_key_folder_and_sends_nothing(stock, tool, path):
    harness, stub = stock
    text = await harness.text(tool, path=path)
    assert text.startswith("REFUSED path_policy"), text
    assert stub.log == []  # nothing reached the fake console


@pytest.mark.anyio
async def test_the_stock_road_still_reads_a_dump(stock):
    harness, _ = stock
    assert (await harness.text("n3ds_get", path=DUMP)).startswith("OK")


@pytest.fixture
def link_rig(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path, with_file_tools=True)
    rig.link_files.policy = policy(("sdmc:/luma",))
    for name in ("key.bin", "key.bin.tmp", "config.ini", "grants.txt"):
        rig.world.files[f"/luma/mcp/{name}"] = b"secret"
    rig.world.files["/luma/dumps/arm11/x.log"] = b"plain dump"
    return rig


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["key.bin", "key.bin.tmp", "config.ini", "grants.txt", "KEY.BIN"])
async def test_the_link_road_refuses_every_reader_of_the_key_folder_and_sends_nothing(link_rig, name):
    path = f"sdmc:/luma/mcp/{name}"
    for tool, kw in (("n3ds_get", {"path": path}), ("n3ds_get", {"path": path, "offset": 0, "length": 1}),
                     ("n3ds_hash", {"path": path}), ("n3ds_exists", {"path": path}), ("n3ds_ls", {"path": "sdmc:/luma/mcp"})):
        text = await link_rig.text(tool, **kw)
        assert text.startswith("REFUSED path_policy"), (tool, text)
        assert link_rig.world.fs_calls == []  # a link may open for the route choice, but no file op reached the console


@pytest.mark.anyio
async def test_the_link_road_still_reads_a_dump(link_rig):
    assert (await link_rig.text("n3ds_get", path="sdmc:/luma/dumps/arm11/x.log")).startswith("OK")
