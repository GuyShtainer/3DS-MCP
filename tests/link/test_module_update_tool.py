"""AU4d step 4: ``n3ds_module_update`` is a tool the agent can see, and it always refuses while the policy is off.

Nothing is sent: the route is not even looked up (the detection is a counter that must stay at zero), the link is not built,
and no file under ``threeds_mcp/server/`` may name the update run. The run itself is only a Mac command a person starts."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.test_routing import CAPS_ALL, anyio_backend, det  # noqa: F401 - fixture
from threeds_mcp.link import client as link
from threeds_mcp.server import moduleupdate
from threeds_mcp.server.linktools import build_link_tools
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio

SERVER = Path(__file__).resolve().parents[2] / "threeds_mcp" / "server"


class Touched:
    """Counts every way the tool could reach the console: the route lookup, the link target, the link factory."""

    def __init__(self) -> None:
        self.lookups = 0
        self.targets = 0
        self.links = 0

    def detect(self):
        self.lookups += 1
        return det(caps=CAPS_ALL)

    def target(self):
        self.targets += 1
        return link.LinkTarget("127.0.0.1", b"\0" * 8, 9)

    def factory(self, _target):
        self.links += 1
        raise AssertionError("the link must not be built")

    @property
    def total(self) -> int:
        return self.lookups + self.targets + self.links


@pytest.fixture
def rig(isolated_env):
    touched = Touched()
    table = RouteTable(touched.detect, lambda: 0.0)
    specs = build_link_tools(table, link_target=touched.target, link_factory=touched.factory)
    touched.lookups = 0  # a first look at start is not the tool's
    return make_screen_rig(isolated_env, extra_specs=specs), touched


def test_the_policy_is_off_and_nothing_else():
    assert moduleupdate.module_update_policy() == "off"


async def test_the_tool_refuses_with_the_policy_off_and_touches_nothing(rig):
    screen, touched = rig
    text = await screen.text("n3ds_module_update", set_name="any")
    assert text.startswith("REFUSED module_update_off"), text
    assert "nothing was sent" in text and "3ds-mcp rosalina update --apply" in text, text
    assert touched.total == 0, (touched.lookups, touched.targets, touched.links)


async def test_the_tool_refuses_the_same_way_if_the_policy_were_auto(rig, monkeypatch):
    screen, touched = rig
    monkeypatch.setattr(moduleupdate, "module_update_policy", lambda: "auto")
    text = await screen.text("n3ds_module_update", set_name="any")
    assert text.startswith("REFUSED module_update_off"), text
    assert touched.total == 0


def server_files_naming_the_run(root: Path) -> list[str]:
    bad = []
    for path in sorted(root.rglob("*.py")):
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"\bautoupdate\b|\brun_flow\b", line):
                bad.append(f"{path.relative_to(root)}:{no}")
    return bad


def test_no_server_file_names_the_update_run():
    assert server_files_naming_the_run(SERVER) == []


def test_the_lint_sees_an_import_of_the_run(tmp_path):
    (tmp_path / "a.py").write_text("from threeds_mcp.rosalina.autoupdate import run_flow\n")
    (tmp_path / "b.py").write_text("x = 1\n")
    assert server_files_naming_the_run(tmp_path) == ["a.py:1"]
