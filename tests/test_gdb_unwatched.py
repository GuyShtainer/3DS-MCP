"""The launch without a debugger: what a failed reply leaves open is UNKNOWN."""

from types import SimpleNamespace

import anyio
import pytest

from threeds_mcp.server.results import Failed, Reason, Unknown
from threeds_mcp.gdb.client import GdbClient


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def nothing() -> None:
    return None


@pytest.mark.anyio
@pytest.mark.parametrize(("after", "raised"), [(None, Unknown), (7, Unknown), (5, Failed)], ids=["unread", "runs", "not-running"])
async def test_m11_a_failed_launch_with_an_unread_title_is_unknown(after, raised):
    """Red when a title that cannot be read after a FAILED reply keeps FAILED, without the latch."""
    readings = [5, after]
    client = SimpleNamespace(
        _require_link_launch=lambda: None, resolve_target=lambda app: SimpleNamespace(name="app", process_name="app"),
        _lock=anyio.Lock(), _event=lambda *a: None, _drop=nothing)

    async def running():
        return readings.pop(0)

    async def frame():
        raise Failed(Reason.INTERNAL, "no")

    with pytest.raises(raised):
        await GdbClient.launch_app_unwatched(client, "app", title=7, frame=frame, running=running)
