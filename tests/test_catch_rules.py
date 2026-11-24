"""The catch default and the plain launch (KIT-PLAN R1.1)."""

from __future__ import annotations

import inspect

import pytest

from tests.catch_support import catch_client
from threeds_mcp.gdb.catch import CATCH_DEFAULT
from threeds_mcp.gdb.client import GdbClient

pytestmark = pytest.mark.anyio


def test_catch_default_off() -> None:
    assert CATCH_DEFAULT is False
    assert inspect.signature(GdbClient.launch).parameters["catch"].default is False


async def test_launch_without_catch_opens_no_session(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        await rig.g.client.launch()
        assert rig.g.client.catch_session is None and rig.g.stub.attached is None
