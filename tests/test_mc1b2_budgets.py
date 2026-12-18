"""MC-1b2 R2-N8 budgets: ``bulk.lock`` is held across processes, never waited for, and names its holder."""

from __future__ import annotations

import multiprocessing as mp
from pathlib import Path

import pytest

from threeds_mcp.server.budgets import BULK_LOCK, bulk_lock
from threeds_mcp.server.results import Reason, Refused


def _hold(directory: str, ready: object, release: object) -> None:
    with bulk_lock("n2", "n3ds_tree_put", Path(directory)):
        ready.set()  # type: ignore[attr-defined]
        release.wait(20)  # type: ignore[attr-defined]


def test_a_second_bulk_job_is_refused_naming_the_holder(tmp_path: Path) -> None:
    with bulk_lock("n1", "n3ds_install", tmp_path), pytest.raises(Refused) as caught:
        with bulk_lock("n2", "n3ds_tree_put", tmp_path):
            pass
    assert caught.value.reason is Reason.BULK_BUSY
    assert "n3ds_install" in caught.value.text
    assert (tmp_path / "budget" / BULK_LOCK).exists()


def test_the_lock_is_free_again_after_the_job(tmp_path: Path) -> None:
    with bulk_lock("n1", "a", tmp_path):
        pass
    with bulk_lock("n2", "b", tmp_path):
        pass


def test_the_lock_is_free_after_a_failing_job(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError), bulk_lock("n1", "a", tmp_path):
        raise RuntimeError("boom")
    with bulk_lock("n2", "b", tmp_path):
        pass


def test_two_processes_one_wins(tmp_path: Path) -> None:
    ctx = mp.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold, args=(str(tmp_path), ready, release))
    proc.start()
    try:
        assert ready.wait(30)
        with pytest.raises(Refused) as caught, bulk_lock("n1", "n3ds_install", tmp_path):
            pass
        assert caught.value.reason is Reason.BULK_BUSY
        assert "n3ds_tree_put" in caught.value.text
    finally:
        release.set()
        proc.join(20)
    with bulk_lock("n1", "n3ds_install", tmp_path):  # the holder ended: the lock is free
        pass
