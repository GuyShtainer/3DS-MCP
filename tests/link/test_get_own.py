"""C1-A1 (bug 2): ``LinkProbeFiles.get_own`` reads the app's own files under sdmc:/3ds-mcp/ over the link, or via vFile when down."""

from __future__ import annotations

import pytest

from tests.link.test_probe_over_link import Rig, StockFiles
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixtures
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio
BOOT = "sdmc:/3ds-mcp/testapp/boot.txt"


@pytest.fixture
def rig(fake):
    made: list[Rig] = []

    def make(**kw):
        made.append(Rig(fake, **kw))
        return made[-1]

    yield make
    for r in made:
        r.close()


def seed(r: Rig, data: bytes = b"build_id=X\n\n") -> None:
    lk = r.files._open(600.0)  # noqa: SLF001
    assert FsOps(lk).mkdir("/3ds-mcp/testapp").kind is link.ResultKind.OK
    assert FsOps(lk).write("/3ds-mcp/testapp/boot.txt", data).kind is link.ResultKind.OK


async def test_get_own_reads_over_the_link(rig):
    r = rig()
    seed(r)
    r.stock.get = pytest.fail  # type: ignore[attr-defined]
    assert await r.files.get_own(BOOT) == b"build_id=X\n\n" and r.files.last_route == "link"


async def test_get_own_falls_back_to_vfile_when_the_link_is_down(rig):
    r = rig(detection=False)

    async def get(path: str) -> bytes:
        return b"stock:" + path.encode()

    r.stock.get = get  # type: ignore[attr-defined]
    assert await r.files.get_own(BOOT) == b"stock:" + BOOT.encode()


async def test_get_own_refuses_outside_the_app_folder_and_in_the_probe_tree(rig):
    r = rig()
    for path in ("sdmc:/luma/config.ini", "sdmc:/3ds-mcp/probe/tapp/boot.txt", "sdmc:/other/x", "sdmc:/3ds-mcp/../luma/x"):
        with pytest.raises(Refused) as caught:
            await r.files.get_own(path)
        assert caught.value.reason is Reason.PATH_POLICY, path
