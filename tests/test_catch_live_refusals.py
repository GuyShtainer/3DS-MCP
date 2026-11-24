"""R1.7: a live catch refuses the tools that would reset, quiet, cut or stop the debugger (KIT-PLAN K1-B, ``catch_guard``)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio


def holder(state: str = "running", ended=None) -> SimpleNamespace:
    return SimpleNamespace(catch_session=SimpleNamespace(state=state, ended=ended, name="0MCPTEST"))


def test_guard_states() -> None:
    assert catch_guard(SimpleNamespace(catch_session=None)) is None
    assert catch_guard(None) is None
    assert catch_guard(holder(ended=object())) is None  # an ended session holds nothing
    running = catch_guard(holder("running"))
    stopped = catch_guard(holder("stopped"))
    assert running.is_error and running.reason is Reason.CATCH_LIVE
    assert stopped.is_error and stopped.reason is Reason.CATCH_STOPPED
    assert "n3ds_catch_end" in running.text


def _link(name: str):
    from threeds_mcp.server.linktools import build_link_tools

    specs = {s.name: s.fn for s in build_link_tools(MagicMock(), catch_client=lambda: holder())}
    return specs[name]


@pytest.mark.parametrize("name, args", [("n3ds_reboot", ()), ("n3ds_quiet", (60,)), ("n3ds_net_release", (5,))])
async def test_link_tool_refused_catch_live(name, args) -> None:
    result = await _link(name)(None, *args)
    assert result.is_error and result.reason is Reason.CATCH_LIVE


async def test_tree_put_refused_catch_live() -> None:
    from threeds_mcp.files.treetools import build_tree_tools

    console = SimpleNamespace(gdb=holder())
    specs = {s.name: s.fn for s in build_tree_tools(MagicMock(), console)}
    result = await specs["n3ds_tree_put"](None, "/x", "/3ds/x")
    assert result.is_error and result.reason is Reason.CATCH_LIVE


async def test_save_copy_refused_catch_live() -> None:
    from threeds_mcp.files.tools import build_save_copy_tool

    console = SimpleNamespace(gdb=holder("stopped"), manifests=MagicMock())
    result = await build_save_copy_tool(console, MagicMock()).fn(None, "testapp")  # type: ignore[arg-type]
    assert result.is_error and result.reason is Reason.CATCH_STOPPED


async def test_title_install_refused_catch_live() -> None:
    from threeds_mcp.install.link_tools import build_link_title_tools

    console = SimpleNamespace(gdb=holder())
    specs = {s.name: s.fn for s in build_link_title_tools(MagicMock(), console)}
    result = await specs["n3ds_title_install"](None, "/x.cia", "testapp")
    assert result.is_error and result.reason is Reason.CATCH_LIVE


# WO-3 (n3ds_wireless_off refused catch_live): the radio-off tool is not on main at this base, so there is nothing to guard yet;
# Reason.CATCH_WIRELESS_OFF stays declared in ToolSpec.reasons and the test lands with the tool.
