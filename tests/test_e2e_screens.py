"""PLAN 3.10, the screen half: lane V's menu model behind the real gate and the real ``Screens``, served over stdio
by ``tests/fakes/rig_server.py`` and driven by the SDK's stdio client (and, for the reply size, raw frames)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client

from tests.fakes.e2e import StrayWatch, data_of
from tests.fakes.rig_server import FULL_SIZE_ENV
from threeds_mcp.config import config_dir, state_dir
from threeds_mcp.server.registry import REPLY_BUDGET_BYTES

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]


def rig_env() -> dict[str, str]:
    return {"THREEDS_MCP_STATE_DIR": str(state_dir()), "THREEDS_MCP_CONFIG_DIR": str(config_dir()),
            "THREEDS_MCP_GUARD_SOCK": str(state_dir() / "g.sock"), "HOME": str(Path.home())}  # fmt: skip


class Client:
    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def text(self, tool: str, **arguments: object) -> str:
        result = await self.session.call_tool(tool, arguments)
        return "\n".join(block.text for block in result.content if getattr(block, "type", "") == "text")

    async def world(self, knob: str) -> dict:
        return data_of(await self.text("n3ds_t_world", knob=knob))


@asynccontextmanager
async def rig_client() -> AsyncIterator[Client]:
    params = StdioServerParameters(command=sys.executable, args=["-m", "tests.fakes.rig_server"], env=rig_env(), cwd=ROOT)
    with open(state_dir().parent / "rig.err", "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            watched = StrayWatch(read)
            async with ClientSession(watched, write) as session:
                await session.initialize()
                yield Client(session)
                assert not watched.stray, watched.stray


async def test_every_screen_tool_once_over_stdio(isolated_env):
    async with rig_client() as c:
        names = {tool.name for tool in (await c.session.list_tools()).tools}
        assert {"n3ds_screenshot", "n3ds_template_save", "n3ds_wait_for", "n3ds_wait_for_change"} <= names
        assert "n3ds_camera_frame" not in names  # its flag is off; see FAKES.md
        assert (await c.text("n3ds_context", name="test_app")).startswith("OK")
        shot = await c.text("n3ds_screenshot", which="both")
        assert shot.startswith("OK"), shot
        saved = await c.text("n3ds_template_save", name="corner", region=[0, 0, 8, 8], screen="top")
        assert saved.startswith("OK"), saved
        found = await c.text("n3ds_wait_for", template="corner", timeout=5)
        assert found.startswith("OK"), found
        change = await c.text("n3ds_wait_for_change", region=[0, 0, 8, 8], timeout=3)
        assert change.split(" ", 1)[0] in ("OK", "FAILED") and "LATCH" not in change, change  # nothing changes
        assert (await c.world("count"))["latch_calls"] == []


async def test_a_call_queued_behind_a_latching_macro_is_refused(isolated_env):
    async with rig_client() as c:
        assert (await c.text("n3ds_context", name="test_app")).startswith("OK")
        await c.world("slow")
        await c.world("freeze")
        texts: dict[str, str] = {}

        async def call(key: str, delay: float) -> None:
            await anyio.sleep(delay)
            texts[key] = await c.text("n3ds_screenshot")

        async with anyio.create_task_group() as tg:
            tg.start_soon(call, "first", 0.0)
            tg.start_soon(call, "queued", 0.2)  # arrives while the first macro holds the mutex
        state = await c.world("count")
    assert texts["first"].startswith("LATCH SET"), texts["first"]
    assert texts["queued"].startswith("REFUSED latch_set") or "REFUSED latch_set" in texts["queued"], texts["queued"]
    assert state["plays"] >= 1 and len(state["latch_calls"]) >= 1  # the queued call was refused at gate step 5


async def test_a_lease_with_5_s_left_refuses_the_macro_before_any_packet(isolated_env):
    async with rig_client() as c:
        assert (await c.text("n3ds_context", name="test_app")).startswith("OK")
        before = (await c.world("lease5"))["plays"]
        text = await c.text("n3ds_screenshot")
        after = (await c.world("count"))["plays"]
    assert text.startswith("REFUSED lease_short"), text
    assert after == before == 0


def test_the_screenshot_reply_over_stdio_stays_inside_the_budget(isolated_env):
    """Owed by lane V: the real reply size on stdio, with full-size noisy screens, both screens, the right eye and
    inline_all (the worst case). Every stdout line must also be a protocol frame."""
    env = {**os.environ, **rig_env(), FULL_SIZE_ENV: "1"}
    proc = subprocess.Popen([sys.executable, "-m", "tests.fakes.rig_server"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT, env=env)  # fmt: skip
    frames = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "n3ds_context", "arguments": {"name": "test_app"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "n3ds_screenshot", "arguments": {
            "which": "both", "right_eye": True, "inline_all": True}}},
    ]  # fmt: skip
    watchdog = threading.Timer(90, proc.kill)
    watchdog.start()
    try:
        replies = []
        for frame in frames:
            proc.stdin.write((json.dumps(frame) + "\n").encode())
            proc.stdin.flush()
            if "id" in frame:
                replies.append(proc.stdout.readline())
        proc.stdin.close()
        rest, err = proc.stdout.read(), proc.stderr.read()
        proc.wait(timeout=30)
    finally:
        watchdog.cancel()
        proc.kill()
        proc.stdout.close()
        proc.stderr.close()
    for line in [*replies, *rest.splitlines()]:
        assert json.loads(line)["jsonrpc"] == "2.0", line[:200]  # any stray line fails here
    shot_line = replies[2]
    reply = json.loads(shot_line)
    content = reply["result"]["content"]
    text = next(block["text"] for block in content if block["type"] == "text")
    images = [block for block in content if block["type"] == "image"]
    assert text.startswith("OK"), (text, err.decode()[-2000:])
    carried = len(text.encode()) + sum(len(block["data"]) for block in images)
    print(f"screenshot reply: {len(shot_line)} bytes on the wire, {len(images)} inline image(s), {carried} bytes of "
          f"text + base64 (budget {REPLY_BUDGET_BYTES})")  # fmt: skip
    assert images, "no inline image at all"
    assert carried <= REPLY_BUDGET_BYTES
    assert len(shot_line) <= REPLY_BUDGET_BYTES + 4096  # the JSON-RPC envelope around it is small
    if len(images) < 3:
        assert "left out" in text or "by path" in text or "paths" in text, text
