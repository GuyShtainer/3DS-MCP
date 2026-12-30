"""MC-1-FIX S6 (MULTI-CONSOLE 2.4): the Mac-wide ``bulk.lock`` is taken by the save copy and the CIA install too, and a nested bulk call
(a reset's own copy or install part) does not take it a second time. Ids are made up."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from threeds_mcp.server.budgets import bulk_lock, release_bulk, take_bulk
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


def test_a_nested_bulk_call_in_the_same_chain_does_not_take_the_lock_again(tmp_path: Path) -> None:
    with bulk_lock("n1", "n3ds_reset_to", tmp_path):
        assert take_bulk("n1", "n3ds_tree_put", tmp_path) is None  # inside the reset: already held
        with bulk_lock("n1", "n3ds_title_install", tmp_path):
            pass
    held = take_bulk("n2", "n3ds_tree_put", tmp_path)  # after the outer lock ends it is free again
    assert held is not None
    with pytest.raises(Refused) as caught:
        take_bulk("n1", "n3ds_tree_put", tmp_path)
    assert caught.value.reason is Reason.BULK_BUSY and "n2" in caught.value.text
    release_bulk(held)


async def test_save_copy_is_refused_bulk_busy_while_another_console_holds_the_lock(isolated_env, monkeypatch) -> None:
    from threeds_mcp.files import tools as files_tools
    from threeds_mcp.files.tools import build_save_copy_tool

    manifest = SimpleNamespace(saves=["/a"], backup=[], optional_saves=[], save_copy_kib=1, process_name="0MCPTEST")
    console = SimpleNamespace(gdb=SimpleNamespace(catch_session=None, processes=_none), manifests={"demo": manifest},
                              run=SimpleNamespace(current=lambda: SimpleNamespace(folder=str(isolated_env)), record=lambda e: None))
    calls: list[str] = []

    async def fake_copy(*a, **k):
        calls.append("copy")
        return SimpleNamespace(folder=isolated_env, files=[], total_bytes=0)

    monkeypatch.setattr(files_tools, "save_copy", fake_copy)
    spec = build_save_copy_tool(console, MagicMock(cap_bytes=1000))  # type: ignore[arg-type]
    held = take_bulk("n2", "n3ds_tree_put")  # another console's job
    try:
        with pytest.raises(Refused) as caught:
            await spec.fn(None, "demo")  # type: ignore[arg-type]
    finally:
        release_bulk(held)
    assert caught.value.reason is Reason.BULK_BUSY and calls == []
    result = await spec.fn(None, "demo")  # type: ignore[arg-type]
    assert result.cls.name == "OK" and calls == ["copy"]


async def _none():
    return []


def test_the_title_install_tool_runs_inside_the_bulk_lock() -> None:
    """The install harness is heavy (a CIA, a title list, two questions); this is the reading check that its link call sits in ``bulk_lock``."""
    import ast
    import inspect

    from threeds_mcp.install import link_tools

    tree = ast.parse(inspect.getsource(link_tools))
    install = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "n3ds_title_install")
    send = next(n for n in ast.walk(install) if isinstance(n, ast.AsyncFunctionDef) and n.name == "send")
    assert any(getattr(c.func, "attr", "") == "run" for c in ast.walk(send) if isinstance(c, ast.Call))  # the link call is in send
    locked = [n for n in ast.walk(install) if isinstance(n, ast.With) and any(
        isinstance(i.context_expr, ast.Call) and getattr(i.context_expr.func, "id", "") == "bulk_lock" for i in n.items)]
    sends = [c for c in ast.walk(install) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "send"]
    assert locked and len(sends) == 1 and any(c is sends[0] for w in locked for c in ast.walk(w))  # the waiting call: inside the lock
    # the job's way (fast control S5) takes the same lock before the thread starts
    assert any(isinstance(c, ast.Call) and getattr(c.func, "id", "") == "take_bulk" for c in ast.walk(install))
