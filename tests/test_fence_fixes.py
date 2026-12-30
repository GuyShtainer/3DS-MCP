"""Tests for the lane H pre-review decisions that the pre-review tests do not cover on their own."""

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.fence import hook, setup, store
from threeds_mcp.fence.proof import HookFence

ROOT = Path(__file__).resolve().parent.parent
FULL = "mcp__3ds-mcp__n3ds_press"


def put(tool=FULL, use_id=None, *, age=0.0):
    store.append_log(state_dir(), {
        "decision": "allow", "id": store.new_record_id(), "tool": tool, "tool_use_id": use_id,
        "mono": time.monotonic() - age, "wall": time.time() - age, "keys": [],
    })


@pytest.mark.anyio
async def test_h01_real_hook_subprocess_then_real_consume_with_bare_name(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "THREEDS_MCP_STATE_DIR": str(state_dir())}
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": FULL, "tool_use_id": "toolu_9"}).encode()
    done = subprocess.run([sys.executable, "-P", "-m", "threeds_mcp", "hook", "pretooluse"], input=payload,
                          capture_output=True, env=env, cwd=tmp_path, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert (await HookFence().consume("n3ds_press", "toolu_9")).allowed
    assert not (await HookFence().consume("n3ds_press", "toolu_9")).allowed  # one-shot


@pytest.mark.parametrize("recorded,tool,expected", [
    ("n3ds_press", "n3ds_press", True),
    ("mcp__x__n3ds_press", "n3ds_press", True),
    ("mcp__x__n3ds_press_extra", "n3ds_press", False),
    ("mcp__x__xn3ds_press", "n3ds_press", False),
    ("mcp__x__n3ds_press extra", "n3ds_press", False),
    ("mcp__n3ds_press", "n3ds_press", False),
    (None, "n3ds_press", False),
])
def test_h01_name_matching(recorded, tool, expected):
    assert store.name_matches(recorded, tool) is expected


@pytest.mark.anyio
async def test_h01_extra_suffix_record_does_not_satisfy_the_bare_name():
    put(tool="mcp__x__n3ds_press_extra")
    assert not (await HookFence().consume("n3ds_press")).allowed


@pytest.mark.anyio
async def test_h02_exact_id_window_ends_at_300s_and_idless_fallback_stays_5s():
    put(use_id="toolu_old", age=store.ID_WINDOW_S + 5)
    assert not (await HookFence().consume("n3ds_press", "toolu_old")).allowed
    put(use_id="toolu_x", age=20.0)
    assert not (await HookFence().consume("n3ds_press", None)).allowed  # 20 s is stale without an id
    assert (await HookFence().consume("n3ds_press", "toolu_x")).allowed


@pytest.mark.anyio
async def test_h02_fallback_takes_the_oldest_fresh_record():
    put(use_id="toolu_first", age=2.0)
    put(use_id="toolu_second", age=1.0)
    assert (await HookFence().consume("n3ds_press", None)).allowed
    assert (await HookFence().consume("n3ds_press", "toolu_first")).allowed is False  # the oldest was taken
    assert (await HookFence().consume("n3ds_press", "toolu_second")).allowed


@pytest.mark.notes
def test_h02_fence_md_states_the_known_gap():
    text = (ROOT / "docs" / "phase1" / "FENCE.md").read_text(encoding="utf-8")
    assert "step 5" in text and "more than 5 s" in text and "permission settings" in text
    assert "## What it does not do (Limits)" in text


def test_h05_main_never_returns_1(monkeypatch):
    monkeypatch.setattr(hook, "run", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert hook.main() == 2


def test_h05_fixed_reason_on_internal_error(monkeypatch):
    monkeypatch.setattr(hook, "state_dir", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    err = io.StringIO()
    assert hook.run(io.BytesIO(b'{"hook_event_name":"PreToolUse","tool_name":"t"}'), err) == 2
    assert err.getvalue().strip() == hook.DENY_INTERNAL


def test_h07_timeout_is_seconds_int():
    assert setup.hook_block()["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] == 10


@pytest.mark.real_time
def test_h08_hook_lock_has_a_deadline_too():
    with store.locked(state_dir()):
        t0 = time.monotonic()
        with pytest.raises(store.LockTimeout), store.locked(state_dir(), 0.2):
            pass
        assert time.monotonic() - t0 < 2.0


@pytest.mark.anyio
async def test_h08_refusal_reason_is_fixed_text():
    put()
    with store.locked(state_dir()):
        ok, reason = store.take_allow(state_dir(), "n3ds_press", None)
    assert not ok and "lock busy" in reason


@pytest.mark.anyio
async def test_h09_group_writable_consumed_file_is_refused():
    put()
    consumed = state_dir() / "fence.consumed"
    consumed.write_text("")
    os.chmod(consumed, 0o664)
    verdict = await HookFence().consume("n3ds_press")
    assert not verdict.allowed and "consumed-ids" in verdict.reason


def test_h10_partial_first_line_of_the_tail_is_dropped(monkeypatch):
    monkeypatch.setattr(store, "TAIL_BYTES", 50)
    log = state_dir() / "x.log"
    log.write_text("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n" + "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n" + "cccc\n")
    assert store._read_lines(log) == ["b" * 40, "cccc"]


def test_h12_three_runs_keep_the_original_and_every_later_backup(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"model": "opus"}\n')
    for _ in range(3):
        out = io.StringIO()
        assert setup.run_setup(home=tmp_path, out=out, is_tty=True, ask=lambda _p: "y", version=lambda: (2, 1, 300),
                               python="/usr/bin/python3", which_claude=lambda: "/x/claude") == 0
    backups = sorted(p.name for p in settings.parent.iterdir() if ".bak" in p.name)
    assert len(backups) == 3 and "settings.json.bak" in backups
    assert (settings.parent / "settings.json.bak").read_text() == '{"model": "opus"}\n'


@pytest.mark.parametrize("text,expected", [
    ("2.1.100 (Claude Code)\n", (2, 1, 100)),
    ("Update available: 2.1.300\n2.1.100 (Claude Code)\n", (2, 1, 100)),
    ("  2.1.296  \n", (2, 1, 296)),
    ("Update available: 2.1.300 (run claude update)\n", None),
    ("", None),
])
def test_h14_parse_version(text, expected):
    assert setup.parse_version(text) == expected


def test_h15_h16_hint_ok_path(tmp_path):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps(setup.merge_settings({}, sys.executable)))
    assert "found in" in HookFence(home=tmp_path).hint()


def test_h14_old_tail_entry_is_replaced_by_a_rerun():
    old = {"hooks": {"PreToolUse": [{"matcher": "m", "hooks": [{"type": "command",
           "command": "/p/python -m threeds_mcp hook pretooluse"}]}]}}
    merged = setup.merge_settings(old, "/p/python")
    commands = [h["command"] for g in merged["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert commands == ["/p/python -P -m threeds_mcp hook pretooluse"]
