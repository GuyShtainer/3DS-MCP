"""One run folder, several catch sessions: a stop's file is never written over an older one. Each session counts from 1, so without the
folder's own count a relaunch wrote over the files of the app's first life. The hang report's half is in ``test_hang_check.py``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.catch_support import STACK_BASE, catch_rig, run_session
from threeds_mcp.gdb import catchfiles

pytestmark = pytest.mark.anyio


def saved(tmp_path: Path) -> dict[str, Any]:
    return {path.name: json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / "run" / "catch").glob("stop-*.json")}


async def one_life(tmp_path: Path, pc: int) -> None:
    """Launch, one fault at ``pc``, its record written."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.stub.push_fault(0x0B, pc=pc, sp=STACK_BASE)
        with anyio.fail_after(5):
            while rig.session.stops_collected == 0:
                await anyio.sleep(0)


async def test_a_relaunch_in_the_same_run_folder_keeps_the_first_stops_file(tmp_path) -> None:
    await one_life(tmp_path, 0x100010)
    await one_life(tmp_path, 0x100020)
    assert {name: record["registers"]["pc"] for name, record in saved(tmp_path).items()} == {"stop-1.json": 0x100010, "stop-2.json": 0x100020}


def test_the_number_follows_the_folders_highest_not_its_first_gap(tmp_path) -> None:
    for name in ("stop-2.json", "stop-10.json", "hang-40.json", "stop-99.json.tmp"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    assert catchfiles.next_number(tmp_path, "stop") == 11 and catchfiles.next_number(tmp_path, "stop", 12) == 13
    assert catchfiles.next_number(tmp_path / "none", "stop") == 1


def test_a_number_taken_since_is_left_alone_and_the_next_one_is_told(tmp_path) -> None:
    (tmp_path / "stop-1.json").write_text("other", encoding="utf-8")  # taken between the choice of the number and the write
    assert catchfiles.write_new(tmp_path, "stop", 1, "mine") == "stop-2.json"
    assert [(tmp_path / f"stop-{n}.json").read_text(encoding="utf-8") for n in (1, 2)] == ["other", "mine"]
