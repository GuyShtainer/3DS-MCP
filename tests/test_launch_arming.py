"""``LaunchArming``: the one owner of the debugger's ARM and DISARM (KIT-PLAN R1.11, N4)."""

from __future__ import annotations

import pathlib
import re
from typing import Any

import pytest

from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.tools import LinkHooks
from threeds_mcp.server.results import Unknown, Reason

pytestmark = pytest.mark.anyio


class FakeClient:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error, self.launched = error, 0

    async def launch(self, app: str, catch: bool = False) -> Any:
        self.launched += 1
        if self.error:
            raise self.error
        return object()


class Manifest:
    name, process_name = "testapp", "0MCPTEST"


def make(error=None, was_on=False):
    counts = {"arm": 0, "disarm": 0}

    async def owned(s, t):
        return True

    async def arm(s):
        counts["arm"] += 1
        return not was_on

    async def disarm(s):
        counts["disarm"] += 1
        return ""

    return LaunchArming(FakeClient(error), LinkHooks(owned, arm, disarm)), counts  # type: ignore[arg-type]


async def test_kit_client_launch_arms_once_disarms_once() -> None:
    arming, counts = make()
    await arming.launch(None, Manifest(), catch=True)  # type: ignore[arg-type]
    assert counts == {"arm": 1, "disarm": 0} and arming.bits() == 1
    assert await arming.owe_disarm(None, "testapp") == ""  # type: ignore[arg-type]
    assert counts["disarm"] == 1 and arming.bits() == 0


async def test_catch_end_owes_disarm() -> None:
    arming, counts = make()
    await arming.launch(None, Manifest())  # type: ignore[arg-type]
    arming.mark_owed("testapp")
    assert arming.left_on and arming.describe() is not None
    await arming.owe_disarm(None, "testapp")  # type: ignore[arg-type]
    assert not arming.left_on and counts["disarm"] == 1


async def test_second_owe_disarm_noop() -> None:
    arming, counts = make()
    await arming.launch(None, Manifest())  # type: ignore[arg-type]
    await arming.owe_disarm(None, "testapp")  # type: ignore[arg-type]
    assert await arming.owe_disarm(None, "testapp") is None  # type: ignore[arg-type]
    assert counts["disarm"] == 1


async def test_hand_armed_debugger_is_never_disarmed() -> None:
    arming, counts = make(was_on=True)
    await arming.launch(None, Manifest())  # type: ignore[arg-type]
    assert await arming.owe_disarm(None, "testapp") is None and counts["disarm"] == 0  # type: ignore[arg-type]


async def test_lost_marks_owed_never_sends() -> None:
    arming, counts = make()
    await arming.launch(None, Manifest(), catch=True)  # type: ignore[arg-type]
    arming.mark_owed("testapp")
    assert counts["disarm"] == 0 and arming.left_on and arming.bits() == 1


async def test_failed_launch_disarms_and_unknown_keeps_the_arm() -> None:
    arming, counts = make(error=RuntimeError("no"))
    with pytest.raises(RuntimeError):
        await arming.launch(None, Manifest())  # type: ignore[arg-type]
    assert counts["disarm"] == 1 and arming.bits() == 0
    arming, counts = make(error=Unknown(Reason.CATCH_LOST_STOPPED, "x"))
    with pytest.raises(Unknown):
        await arming.launch(None, Manifest())  # type: ignore[arg-type]
    assert counts["disarm"] == 0 and arming.bits() == 1


async def test_orphan_bits_from_a_killed_server_pay_once() -> None:
    arming, counts = make()
    arming.load_owed(1)
    assert arming.left_on and arming.bits() == 1
    await arming.owe_disarm(None, "anything")  # type: ignore[arg-type]
    await arming.owe_disarm(None, "anything")  # type: ignore[arg-type]
    assert counts["disarm"] == 1


def test_no_arm_call_outside_arming() -> None:
    root = pathlib.Path(__file__).resolve().parents[1] / "threeds_mcp"
    pattern = re.compile(r"\.(arm|disarm)\(")
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "arming.py":
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if pattern.search(line) and "hooks" in line.lower() and "def " not in line:
                offenders.append(f"{path.relative_to(root)}:{number}")
    assert offenders == []
