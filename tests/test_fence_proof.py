"""The server's per-call proof: HookFence over fence.log."""

import json
import sys
import time

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.fence import store
from threeds_mcp.fence.proof import HookFence

pytestmark = pytest.mark.anyio

TOOL = "mcp__3ds__n3ds_press"


def put(tool=TOOL, use_id=None, *, age=0.0, wall_age=None, rid=None, decision="allow"):
    store.append_log(state_dir(), {
        "decision": decision, "id": rid or store.new_record_id(), "tool": tool, "tool_use_id": use_id,
        "mono": time.monotonic() - age, "wall": time.time() - (age if wall_age is None else wall_age), "keys": [],
    })


async def test_no_log_refused():
    verdict = await HookFence().consume(TOOL)
    assert not verdict.allowed and "no fence log" in verdict.reason


async def test_no_record_refused():
    put(tool="other")
    assert not (await HookFence().consume(TOOL)).allowed


async def test_stale_record_refused():
    put(age=6.0)
    assert not (await HookFence().consume(TOOL)).allowed


async def test_stale_wall_clock_refused_even_if_mono_fresh():
    put(age=0.0, wall_age=3600)  # a record from an earlier boot
    assert not (await HookFence().consume(TOOL)).allowed


async def test_fresh_record_allowed_once():
    put()
    fence = HookFence()
    assert (await fence.consume(TOOL)).allowed
    second = await fence.consume(TOOL)
    assert not second.allowed


async def test_one_record_per_call_with_two_records():
    put()
    put()
    fence = HookFence()
    results = [(await fence.consume(TOOL)).allowed for _ in range(3)]
    assert results == [True, True, False]


async def test_deny_record_never_serves():
    put(decision="deny")
    assert not (await HookFence().consume(TOOL)).allowed


async def test_tool_name_mismatch_refused():
    put(tool="mcp__3ds__n3ds_status")
    assert not (await HookFence().consume(TOOL)).allowed


async def test_tool_use_id_mismatch_refused():
    put(use_id="toolu_A")
    assert not (await HookFence().consume(TOOL, "toolu_B")).allowed


async def test_tool_use_id_match_picks_that_record():
    put(use_id="toolu_A")
    put(use_id="toolu_B")
    fence = HookFence()
    assert (await fence.consume(TOOL, "toolu_B")).allowed
    assert not (await fence.consume(TOOL, "toolu_B")).allowed
    assert (await fence.consume(TOOL, "toolu_A")).allowed


async def test_missing_id_matching_rules_h04():
    # Decision H2+H4: a call with an id matches only that exact id; a call without one takes the oldest by name.
    put(use_id=None)
    put(use_id="toolu_A")
    fence = HookFence()
    assert not (await fence.consume(TOOL, "toolu_Z")).allowed  # an id-less record never satisfies an id
    assert (await fence.consume(TOOL, None)).allowed  # the oldest record, call without an id
    assert (await fence.consume(TOOL, "toolu_A")).allowed  # exact id


async def test_garbage_lines_are_skipped():
    put()
    with open(state_dir() / "fence.log", "a") as handle:
        handle.write("{broken\n[]\n")
    assert (await HookFence().consume(TOOL)).allowed


async def test_log_owned_by_someone_else_refused(monkeypatch):
    put()
    monkeypatch.setattr("os.geteuid", lambda: 99999)
    assert not (await HookFence().consume(TOOL)).allowed


async def test_unreadable_log_refused():
    put()
    (state_dir() / "fence.log").chmod(0)
    try:
        verdict = await HookFence().consume(TOOL)
    finally:
        (state_dir() / "fence.log").chmod(0o600)
    assert not verdict.allowed


def test_hint_reflects_settings(tmp_path):
    fence = HookFence(home=tmp_path)
    assert "NOT found" in fence.hint()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "x", "hooks": [{"type": "command", "command": f"{sys.executable} -P -m threeds_mcp hook pretooluse"}]}]}}))
    assert "found in" in fence.hint() and "NOT" not in fence.hint()
    (tmp_path / ".claude" / "settings.json").write_text("{bad")
    assert "cannot read" in fence.hint()


@pytest.mark.parametrize("name", ["consume"])
def test_facade_signature_accepts_tool_use_id(name):
    import inspect

    assert "tool_use_id" in inspect.signature(getattr(HookFence, name)).parameters
