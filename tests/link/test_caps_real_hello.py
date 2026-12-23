"""The capability bits the console really reports (mcp-321, H2 gaps): detection runs against the C fake console's own HELLO_R,
never a made-up CAPS_ALL, so a bit the core forgets to set shows up here as a tool that does not route over the link."""

import pytest

from tests.link.waitclock import WaitClock
from tests.link._shared import KEY
from tests.link.test_routing import SCALE, anyio_backend  # noqa: F401 - fixture
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import CAP_FILES, CAP_GRANTS, CAP_PAIRING_OPS, CAP_REBOOT, detect
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio

FILE_TOOLS = ("n3ds_get_file", "n3ds_put_file", "n3ds_ls", "n3ds_put_tree", "n3ds_hash", "n3ds_mkdir")


def _table(port: int) -> RouteTable:
    table = RouteTable(lambda: detect("127.0.0.1", port, KEY, clock=WaitClock(SCALE), io_timeout=10.0), lambda: 0.0)
    table.refresh()
    return table


async def test_the_real_hello_routes_files_grants_and_reboot_over_the_link(fake):
    table = _table(fake().port)
    found = table.detection
    assert found is not None and found.route == "link"
    for bit in (CAP_PAIRING_OPS, CAP_FILES, 5, CAP_REBOOT, CAP_GRANTS):
        assert found.has(bit), f"the console's HELLO_R must set capability bit {bit}"
    runner = LinkRunner(table, GrantView(), link_target=lambda: None, link_factory=lambda t: None)
    for tool in FILE_TOOLS:
        assert (await runner.decide(tool, bit=CAP_FILES, link_only=True)).route == "link", tool
    for tool in ("n3ds_grant_folder", "n3ds_grant_revoke", "n3ds_grants"):
        assert (await runner.decide(tool, bit=CAP_GRANTS, link_only=True)).route == "link", tool
    for bit, tool in ((CAP_REBOOT, "n3ds_reboot"), (CAP_PAIRING_OPS, "n3ds_quiet")):
        decision = await table.resolve("auto", bit=bit, link_only=True, tool=tool)
        assert decision.route == "link" and decision.refusal is None, tool
