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


@pytest.mark.parametrize("name, args", [("n3ds_reboot", ()), ("n3ds_quiet", (60,)), ("n3ds_net_release", (5,)), ("n3ds_app_front", ("000400000F3DE700",))])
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


async def test_wireless_off_refused_catch_live() -> None:
    """R1.7: a Wi-Fi off drops the debugger link, so a live catch refuses it (the range check still comes first)."""
    result = await _link("n3ds_wireless_off")(None, 60)
    assert result.is_error and result.reason is Reason.CATCH_LIVE
    from threeds_mcp.server.linktools import build_link_tools

    stopped = {s.name: s.fn for s in build_link_tools(MagicMock(), catch_client=lambda: holder("stopped"))}
    assert (await stopped["n3ds_wireless_off"](None, 60)).reason is Reason.CATCH_STOPPED


async def test_quiet_zero_is_never_refused_by_a_live_catch() -> None:
    """S2 (R1.7): ending quiet mode (seconds=0) is always allowed; only starting it is refused. A bad range is BAD_ARGUMENT first."""
    from unittest.mock import AsyncMock

    from threeds_mcp.server.linktools import build_link_tools
    from threeds_mcp.server.results import refused

    routes = MagicMock()
    routes.resolve = AsyncMock(return_value=SimpleNamespace(refusal=refused(Reason.LINK_NOT_PAIRED, "no route in this test")))
    quiet = {s.name: s.fn for s in build_link_tools(routes, catch_client=lambda: holder())}["n3ds_quiet"]
    result = await quiet(None, 0)
    assert result.reason is Reason.LINK_NOT_PAIRED  # it got past the guard, to the route
    assert (await quiet(None, 60)).reason is Reason.CATCH_LIVE
    bad = await quiet(None, 4000)
    assert bad.is_error and bad.reason is Reason.BAD_ARGUMENT


@pytest.mark.parametrize("state, reason", [("running", Reason.CATCH_LIVE), ("stopped", Reason.CATCH_STOPPED)])
async def test_errf_check_refused_catch_live(monkeypatch, tmp_path, state, reason) -> None:
    """X12 (KP0): the A press on Rosalina's error screen reboots the console, so a live catch refuses before any shot or press
    (the error screen is up in the fake, so an unguarded tool would press)."""
    from tests.fakes.errflink import Rig
    from tests.link.test_routing import anyio_backend  # noqa: F401, PLC0415

    rig = Rig(monkeypatch, tmp_path)
    rig.console.gdb = holder(state)
    text = await rig.text("n3ds_errf_check")
    assert text.startswith(f"REFUSED {reason.value}"), text
    assert rig.world.shots == 0 and rig.world.presses == [] and rig.world.reboots == []
