"""Adversarial pre-review of lane H (the sub-agent fence): one test per finding in
docs/phase1/reviews/H-PREREVIEW.md. Every test here is EXPECTED TO FAIL on the reviewed code and pass
once the finding is fixed. Names carry the finding id (h01 ...)."""

import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.fence import hook, setup, store
from threeds_mcp.fence.proof import HookFence

ROOT = Path(__file__).resolve().parent.parent
GOOD = {"hook_event_name": "PreToolUse", "tool_name": "mcp__3ds-mcp__n3ds_press", "tool_use_id": "toolu_1",
        "tool_input": {"buttons": ["a"]}, "session_id": "s", "cwd": "/x"}
TOOL = "mcp__3ds__n3ds_press"


def run_hook(payload) -> int:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return hook.run(io.BytesIO(raw), io.StringIO())


def put(tool=TOOL, use_id=None, *, age=0.0, wall_age=None, rid=None):
    store.append_log(state_dir(), {
        "decision": "allow", "id": rid or store.new_record_id(), "tool": tool, "tool_use_id": use_id,
        "mono": time.monotonic() - age, "wall": time.time() - (age if wall_age is None else wall_age), "keys": [],
    })


# ---- H1 (blocker): the hook logs the full MCP name, the gate asks with the bare spec name -----------------

@pytest.mark.anyio
async def test_h01_hook_record_satisfies_the_gates_bare_spec_name():
    assert run_hook(GOOD) == 0  # tool_name is "mcp__3ds-mcp__n3ds_press", as Claude Code sends it
    verdict = await HookFence().consume("n3ds_press")  # gate.py passes spec.name, which is "n3ds_press"
    assert verdict.allowed, verdict.reason


# ---- H2 (major): a user approval prompt takes longer than 5 s; the id-matched record must survive it ------

@pytest.mark.anyio
async def test_h02_exact_tool_use_id_match_survives_a_slow_permission_prompt():
    put(use_id="toolu_slow", age=20.0)  # PreToolUse ran, the user then took 20 s to click Allow
    verdict = await HookFence().consume(TOOL, "toolu_slow")
    assert verdict.allowed, verdict.reason


# ---- H3 (major, docs): a sub-agent's Bash can mint a record; FENCE.md must say so plainly ---------------------

@pytest.mark.notes
def test_h03_fence_md_names_the_sub_agent_bash_forgery():
    text = (ROOT / "docs" / "phase1" / "FENCE.md").read_text(encoding="utf-8")
    section = text.split("## What it does not do", 1)[1].split("\n## ", 1)[0]
    assert "Bash" in section and "fence.log" in section and "hook pretooluse" in section


# ---- H4 (major): an id-less (forged or odd) record satisfies a call that carries a tool-use id --------------

@pytest.mark.anyio
async def test_h04_idless_record_must_not_satisfy_a_call_that_has_an_id():
    put(use_id=None)
    verdict = await HookFence().consume(TOOL, "toolu_unforgeable")
    assert not verdict.allowed


# ---- H5 (major): the hook must exit 2 on ANY internal error, never crash with exit 1 -----------------------

@pytest.mark.parametrize("exc", [RuntimeError("no home"), ValueError("embedded null byte"), MemoryError()])
def test_h05_hook_exits_2_when_the_store_raises_something_other_than_oserror(monkeypatch, exc):
    def boom(*_a, **_k):
        raise exc
    monkeypatch.setattr(hook.store, "append_log", boom)
    try:
        code = run_hook(GOOD)
    except BaseException as caught:  # noqa: BLE001 - a traceback means exit 1, which fails open without onFailure
        pytest.fail(f"hook.run raised {type(caught).__name__} (process exit 1) instead of returning 2")
    assert code == 2


def test_h05_hook_exits_2_when_state_dir_cannot_be_resolved(monkeypatch):
    def boom():
        raise RuntimeError("Could not determine home directory")
    monkeypatch.setattr(hook, "state_dir", boom)
    try:
        code = run_hook(GOOD)
    except BaseException as caught:  # noqa: BLE001
        pytest.fail(f"hook.run raised {type(caught).__name__}")
    assert code == 2


# ---- H6 (major): `python -m` puts the hook's cwd on sys.path; a threeds_mcp/ there shadows the package -------

def test_h06_hook_command_is_not_shadowed_by_a_threeds_mcp_directory_in_cwd(tmp_path):
    shadow = tmp_path / "proj"
    (shadow / "threeds_mcp").mkdir(parents=True)
    (shadow / "threeds_mcp" / "__init__.py").write_text("")
    (shadow / "threeds_mcp" / "__main__.py").write_text("print('SHADOW')\n")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "THREEDS_MCP_STATE_DIR": str(tmp_path / "st")}
    payload = json.dumps({**GOOD, "agent_id": "a1"}).encode()
    done = subprocess.run(setup.hook_command(), shell=True, cwd=shadow, input=payload, capture_output=True,
                          env=env, timeout=60, check=False)
    assert b"SHADOW" not in done.stdout, "the cwd package ran instead of the real one (use python -P)"
    assert done.returncode == 2


# ---- H7 (minor): the hook entry has no timeout (default 600 s) --------------------------------------------

def test_h07_hook_entry_sets_a_short_timeout():
    handler = setup.hook_block()["hooks"]["PreToolUse"][0]["hooks"][0]
    assert isinstance(handler.get("timeout"), int) and handler["timeout"] <= 30


# ---- H8 (major): the server's flock wait is unbounded; a wedged holder hangs every gated call, n3ds_stop too -

def test_h08_take_allow_gives_up_when_the_lock_is_wedged():
    put()
    state = state_dir()
    result: list = []
    with store.locked(state):  # some other process is stuck holding fence.lock
        worker = threading.Thread(target=lambda: result.append(store.take_allow(state, TOOL, None)), daemon=True)
        worker.start()
        worker.join(3.0)
        hung = worker.is_alive()
    worker.join(5.0)  # released now; let the thread end
    assert not hung, "take_allow blocked on fence.lock with no deadline"
    assert result and result[0][0] is False


# ---- H9 (minor): a group/world-writable log (owned by us) is trusted ---------------------------------------

@pytest.mark.anyio
async def test_h09_world_writable_log_is_refused():
    put()
    os.chmod(state_dir() / "fence.log", 0o666)
    assert stat.S_IMODE(os.stat(state_dir() / "fence.log").st_mode) == 0o666
    assert not (await HookFence().consume(TOOL)).allowed


# ---- H10 (minor): _read_lines reads the HEAD (first 1 MB) of the log, not the tail ----------------------

@pytest.mark.anyio
async def test_h10_record_at_the_end_of_a_big_log_is_seen():
    log = state_dir() / "fence.log"
    log.write_text(("x" * 99 + "\n") * 12_000, encoding="utf-8")  # 1.2 MB of junk, written by anything
    os.chmod(log, 0o600)
    put()  # append_log trims by line count, keeps the last 200 lines
    verdict = await HookFence().consume(TOOL)
    assert verdict.allowed, verdict.reason


# ---- H11 (minor): the consumed-ids rewrite is truncate-then-write; a crash in between resurrects records ----

@pytest.mark.anyio
async def test_h11_crash_during_consumed_rewrite_must_not_resurrect_a_consumed_record(monkeypatch):
    first = store.new_record_id()
    put(rid=first)
    assert (await HookFence().consume(TOOL)).allowed
    consumed = state_dir() / "fence.consumed"
    consumed.write_text("".join(f"f{n:015d}\n" for n in range(1999)) + first + "\n", encoding="utf-8")
    put()
    real_replace = os.replace

    def crash_before_replace(*_a, **_k):  # H11 fix: the rewrite is temp file + os.replace, so a crash is here
        raise OSError("killed")
    monkeypatch.setattr(os, "replace", crash_before_replace)
    await HookFence().consume(TOOL)  # consumes the second record, then the trim 'crashes'
    monkeypatch.setattr(os, "replace", real_replace)
    assert first in consumed.read_text().split()  # the old file is intact, never truncated
    assert not (await HookFence().consume(TOOL)).allowed, "the first record was served a second time"


# ---- H12 / H13 (minor): setup --claude-code keeps a useless .bak, and breaks a symlinked settings file ------

def _setup(home: Path, ask="y"):
    out = io.StringIO()
    code = setup.run_setup(home=home, out=out, is_tty=True, ask=lambda _p: ask, version=lambda: (2, 1, 300),
                           python="/usr/bin/python3")
    return code, out.getvalue()


def test_h12_second_run_does_not_clobber_the_original_bak(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    original = '{"model": "opus"}\n'
    settings.write_text(original)
    assert _setup(tmp_path)[0] == 0
    assert _setup(tmp_path)[0] == 0
    assert settings.with_name("settings.json.bak").read_text() == original


def test_h13_symlinked_settings_file_stays_a_symlink_and_keeps_its_mode(tmp_path):
    real = tmp_path / "dotfiles" / "claude-settings.json"
    real.parent.mkdir()
    real.write_text("{}\n")
    os.chmod(real, 0o600)
    link = tmp_path / ".claude" / "settings.json"
    link.parent.mkdir()
    link.symlink_to(real)
    assert _setup(tmp_path)[0] == 0
    assert link.is_symlink(), "os.replace swapped the symlink for a regular file"
    assert "n3ds_" in real.read_text()
    assert stat.S_IMODE(os.stat(real).st_mode) == 0o600


# ---- H14 (minor): the version regex takes the first x.y.z on any line --------------------------------------

def test_h14_version_parse_ignores_an_update_banner(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho 'Update available: 2.1.300 (run claude update)'\necho '2.1.100 (Claude Code)'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    assert setup.claude_version() == (2, 1, 100)


# ---- H15 / H16 (minor): the status hint says "found" when the hook cannot run -----------------------------

def _write_settings(home: Path, data: dict, python: str = "/usr/bin/python3") -> None:
    path = home / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(setup.merge_settings(data, python)))


def test_h15_hint_warns_when_all_hooks_are_disabled(tmp_path):
    _write_settings(tmp_path, {"disableAllHooks": True})
    assert "disableAllHooks" in HookFence(home=tmp_path).hint()


def test_h16_hint_warns_when_the_hook_interpreter_is_gone(tmp_path):
    _write_settings(tmp_path, {}, python=str(tmp_path / "moved-venv" / "bin" / "python"))
    hint = HookFence(home=tmp_path).hint()
    assert "not found" in hint.lower() and "moved-venv" in hint or "missing" in hint.lower()


# ---- H17 (minor): a one-sided THREEDS_MCP_STATE_DIR fails closed, but the reason hides why -------------------

@pytest.mark.anyio
async def test_h17_refusal_names_the_state_dir_it_looked_in():
    verdict = await HookFence().consume(TOOL)
    assert not verdict.allowed and str(state_dir()) in verdict.reason
