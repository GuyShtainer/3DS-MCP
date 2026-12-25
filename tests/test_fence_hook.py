"""The PreToolUse hook: deny cases, allow records, hostile input, concurrency, no MCP import."""

import io
import json
import multiprocessing
import os
import stat
import subprocess
import sys

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.fence import hook

GOOD = {"hook_event_name": "PreToolUse", "tool_name": "mcp__3ds__n3ds_press", "tool_use_id": "toolu_1",
        "tool_input": {"buttons": ["a"]}, "session_id": "s", "cwd": "/x"}


def run_hook(payload) -> tuple[int, str]:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    err = io.StringIO()
    code = hook.run(io.BytesIO(raw), err)
    return code, err.getvalue()


def log_lines() -> list[dict]:
    path = state_dir() / "fence.log"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_allow_writes_one_record():
    code, err = run_hook(GOOD)
    assert (code, err) == (0, "")
    (entry,) = log_lines()
    assert entry["decision"] == "allow" and entry["tool"] == "mcp__3ds__n3ds_press"
    assert entry["tool_use_id"] == "toolu_1" and entry["id"] and entry["mono"] > 0 and entry["wall"] > 0
    assert "tool_input" in entry["keys"] and "buttons" not in json.dumps(entry)  # keys only, never input


def test_log_file_is_0600():
    run_hook(GOOD)
    assert stat.S_IMODE(os.stat(state_dir() / "fence.log").st_mode) == 0o600


def test_allow_without_tool_use_id():
    run_hook({k: v for k, v in GOOD.items() if k != "tool_use_id"})
    assert log_lines()[0]["tool_use_id"] is None


def test_agent_id_denied_and_logged():
    code, err = run_hook({**GOOD, "agent_id": "a1", "agent_type": "general-purpose"})
    assert code == 2 and err.strip() == hook.DENY_SUB_AGENT
    (entry,) = log_lines()
    assert entry["decision"] == "deny" and "agent_id" in entry["keys"]


def test_a_sub_agent_is_denied_the_unattended_switch():
    call = {**GOOD, "tool_name": "mcp__3ds__n3ds_unattended_switch", "tool_input": {"on": True}}
    code, err = run_hook({**call, "agent_id": "a1"})
    assert code == 2 and err.strip() == hook.DENY_SUB_AGENT
    assert run_hook(call)[0] == 0


def test_agent_type_alone_is_a_main_loop():
    assert run_hook({**GOOD, "agent_type": "my-agent"})[0] == 0


def test_nested_agent_id_does_not_count():
    assert run_hook({**GOOD, "tool_input": {"agent_id": "x"}})[0] == 0


@pytest.mark.parametrize("payload", [
    b"not json", b"", b"\xff\xfe", b"[1,2]", b'"s"', b"null",
    {"tool_name": "t"}, {"hook_event_name": "PreToolUse"}, {"hook_event_name": "PreToolUse", "tool_name": ""},
    {"hook_event_name": "PreToolUse", "tool_name": 5}, {"hook_event_name": "PostToolUse", "tool_name": "t"},
])
def test_bad_input_denied(payload):
    code, err = run_hook(payload)
    assert code == 2 and err.strip() == hook.DENY_BAD_INPUT
    assert log_lines()[0]["decision"] == "deny"


def test_nan_denied():
    raw = b'{"hook_event_name":"PreToolUse","tool_name":"t","x":NaN}'
    assert run_hook(raw)[0] == 2


def test_two_megabytes_denied():
    raw = json.dumps({**GOOD, "pad": "x" * (2 * 1024 * 1024)}).encode()
    code, err = run_hook(raw)
    assert code == 2 and err.strip() == hook.DENY_TOO_BIG


def test_deep_nesting_denied_not_crashed():
    assert run_hook(b"[" * 500_000)[0] == 2


def test_hostile_strings_are_clipped():
    run_hook({**GOOD, "tool_name": "t" * 10_000, "tool_use_id": "u" * 10_000, "k" * 5000: 1})
    entry = log_lines()[0]
    assert len(entry["tool"]) == 200 and len(entry["tool_use_id"]) == 200 and len(entry["keys"][-1]) == 200


def test_unwritable_log_denies_an_allow(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", "/dev/null/nope")
    code, err = run_hook(GOOD)
    assert code == 2 and err.strip() == hook.DENY_LOG


def _append(n):
    for _ in range(n):
        run_hook(GOOD)


def test_concurrent_appends_do_not_corrupt_the_log():
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_append, args=(40,)) for _ in range(6)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(60)
        assert proc.exitcode == 0
    lines = log_lines()  # every line parses
    assert len(lines) == 240 and len({e["id"] for e in lines}) == 240


def test_log_is_trimmed_when_large():
    from threeds_mcp.fence import store

    for _ in range(800):
        store.append_log(state_dir(), {"decision": "deny", "pad": "x" * 500})
    assert (state_dir() / "fence.log").stat().st_size < store.MAX_LOG_BYTES


def test_cli_subprocess_denies_and_never_imports_mcp(tmp_path):
    code = (
        "import sys, io;"
        "sys.stdin = io.TextIOWrapper(io.BytesIO(b'{\"agent_id\":\"a\",\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"t\"}'));"
        "from threeds_mcp.cli import main;"
        "rc = main(['hook','pretooluse']);"
        "print('MCP' if any(m == 'mcp' or m.startswith('mcp.') for m in sys.modules) else 'CLEAN', file=sys.stderr);"
        "sys.exit(rc)"
    )
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path / "st")}
    done = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, env=env, timeout=60, check=False)
    assert done.returncode == 2 and "CLEAN" in done.stderr and "sub-agent" in done.stderr


def test_python_dash_m_entry(tmp_path):
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path / "st")}
    done = subprocess.run([sys.executable, "-m", "threeds_mcp", "hook", "pretooluse"],
                          input=json.dumps(GOOD).encode(), capture_output=True, env=env, timeout=60, check=False)
    assert done.returncode == 0 and (tmp_path / "st" / "fence.log").exists()
