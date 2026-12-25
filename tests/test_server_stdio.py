"""`3ds-mcp serve` as a real subprocess: the SDK's own stdio client, and a raw check that
stdout carries only protocol frames (logging goes to stderr)."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]
INERT = {"n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_run_start", "n3ds_run_end", "n3ds_neutral",
         "n3ds_stop", "n3ds_unattended_switch"}


def server_env(isolated_env: Path) -> dict[str, str]:
    return {"THREEDS_MCP_STATE_DIR": str(isolated_env / "st"), "THREEDS_MCP_CONFIG_DIR": str(isolated_env / "cfg"),
            "THREEDS_MCP_GUARD_SOCK": str(isolated_env / "st" / "g.sock"), "HOME": str(isolated_env / "home")}  # fmt: skip


@pytest.mark.anyio
async def test_sdk_client_lists_tools_and_calls_status(isolated_env):
    params = StdioServerParameters(command=sys.executable, args=["-m", "threeds_mcp", "serve"],
                                   env=server_env(isolated_env), cwd=ROOT)  # fmt: skip
    with open(isolated_env / "server.err", "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {t.name for t in tools} == INERT  # no calibration file: inert
                by_name = {t.name: t for t in tools}
                assert by_name["n3ds_stop"].annotations.read_only_hint is False
                assert by_name["n3ds_neutral"].annotations.read_only_hint is False
                status = await session.call_tool("n3ds_status", {})
                assert not status.is_error
                text = status.content[0].text
                assert text.startswith("OK") and '"inert": true' in text and "no calibration file" in text
    assert "server inert" in (isolated_env / "server.err").read_text(encoding="utf-8")  # logging went to stderr


def test_stdout_carries_only_protocol_frames(isolated_env):
    proc = subprocess.Popen([sys.executable, "-m", "threeds_mcp", "serve"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT,
                            env={**os.environ, **server_env(isolated_env)})  # fmt: skip
    frames = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "n3ds_status", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "n3ds_stopwatch", "arguments": {}}},
    ]  # fmt: skip
    watchdog = threading.Timer(60, proc.kill)  # a hung server must not hang the suite
    watchdog.start()
    try:
        for frame in frames:
            proc.stdin.write((json.dumps(frame) + "\n").encode())
            proc.stdin.flush()
        replies = [proc.stdout.readline() for _ in range(4)]  # initialize, list, status, stopwatch
        proc.stdin.close()  # EOF = the client went away: the server exits cleanly
        rest, err = proc.stdout.read(), proc.stderr.read()
        proc.wait(timeout=30)
        out = b"".join(replies) + rest
    finally:
        watchdog.cancel()
        proc.kill()
        proc.stdout.close()
        proc.stderr.close()
    assert proc.returncode == 0, err.decode()
    lines = out.decode("utf-8").splitlines()
    assert lines, "no output at all"
    parsed = [json.loads(line) for line in lines]  # any stray print/log line fails right here
    assert all(msg.get("jsonrpc") == "2.0" and ("result" in msg or "error" in msg or "method" in msg) for msg in parsed)
    assert sorted(msg["id"] for msg in parsed if "id" in msg) == [1, 2, 3, 4]
    assert b"inert" in err  # the warning is on stderr, not stdout
