"""K18 through the real wiring (``build_wiring``, ``assemble_wiring``): the ledger's start note in ``n3ds_status`` (S4) and the
run end's report of what is still set (S1)."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.wiring import build_wiring

pytestmark = pytest.mark.anyio

T = "0MCPTEST"


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def wire():
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    wiring = build_wiring(neutral=no_neutral)
    registry, _gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring, registry


def dead_pid() -> int:
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait()
    return done.pid


async def test_status_shows_the_note_of_a_killed_servers_memory_write(isolated_env):
    (state_dir() / "effects-live-n1.json").write_text(
        json.dumps({"server_pid": dead_pid(), "run": "r", "entries": [{"kind": "mem_write", "title": T}]}), encoding="utf-8")
    _wiring, registry = wire()
    text = (await registry.build_mcp().call_tool("n3ds_status", {})).content[0].text
    assert "memory was written in the last run of n1; restart the title" in text
    assert not (state_dir() / "effects-live-n1.json").exists()  # read once, at start


async def run_end_text(registry, verdict: str = "FAIL"):
    """The wired run tools, called without the gate (the fence needs a hook log; this test is about what the tool reports)."""
    specs = registry._specs  # noqa: SLF001
    await specs["n3ds_run_start"].fn(None, "r")
    return await specs["n3ds_run_end"].fn(None, verdict)


async def test_run_end_through_the_wiring_names_what_is_still_set(isolated_env):
    wiring, registry = wire()
    wiring.effects.begin("n1", T, "break_any")
    ended = await run_end_text(registry)
    assert "n3ds_catch_end clears them" in ended.text and f"break_any in {T}" in ended.text
    assert ended.data["effects_left"] == [f"break_any in {T}"]


async def test_run_end_through_the_wiring_with_nothing_set_adds_no_note(isolated_env):
    _wiring, registry = wire()
    ended = await run_end_text(registry)
    assert "still set" not in ended.text and "effects_left" not in ended.data
