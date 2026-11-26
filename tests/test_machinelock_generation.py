"""PLAN 4 section 5.6 / 8: ``MachineLock.generation`` grows by one on every release this process makes."""

from __future__ import annotations

from pathlib import Path

import pytest

from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S
from threeds_mcp.server.machinelock import MachineLock


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def test_a_new_lock_is_generation_zero_and_acquiring_does_not_count(tmp_path: Path) -> None:
    lock = MachineLock(tmp_path)
    assert lock.generation == 0
    assert lock.acquire() is None and lock.acquire() is None  # a refresh is not a release
    lock.touch()
    assert lock.generation == 0 and lock.held


def test_release_counts_once_and_only_when_held(tmp_path: Path) -> None:
    lock = MachineLock(tmp_path)
    assert lock.release() is False and lock.generation == 0  # not held: nothing released
    lock.acquire()
    assert lock.release() is True and lock.generation == 1 and not lock.held
    assert lock.release() is False and lock.generation == 1
    lock.acquire()
    assert lock.release() is True and lock.generation == 2


def test_the_idle_release_counts(tmp_path: Path) -> None:
    clock = Clock()
    lock = MachineLock(tmp_path, clock)
    lock.acquire()
    clock.t += LOCK_IDLE_RELEASE_S - 1
    assert lock.release_if_idle(busy=False) is False and lock.generation == 0  # not idle long enough
    clock.t += 2
    assert lock.release_if_idle(busy=True) is False and lock.generation == 0  # a tool is running
    assert lock.release_if_idle(busy=False) is True and lock.generation == 1  # exactly one, not two (it calls release)
    assert lock.release_if_idle(busy=False) is False and lock.generation == 1  # already free


def test_a_refused_acquire_changes_nothing_and_each_lock_counts_its_own(tmp_path: Path) -> None:
    first, second = MachineLock(tmp_path), MachineLock(tmp_path)
    assert first.acquire() is None
    assert second.acquire() is not None  # held by the first (flock is per open file description)
    assert (first.generation, second.generation) == (0, 0)
    first.release()
    assert (first.generation, second.generation) == (1, 0)
    assert second.acquire() is None
    second.release()
    assert (first.generation, second.generation) == (1, 1)


@pytest.mark.anyio
async def test_the_gate_s_release_tool_moves_the_generation(tmp_path: Path) -> None:
    """``n3ds_release`` (``Gate.release_lock``) goes through ``release``: a recipe's taint source sees it."""
    from tests.server_helpers import build

    h = build(directory=tmp_path)
    assert h.gate.lock.generation == 0
    h.gate.lock.acquire()
    assert h.gate.release_lock().cls.value == "OK" and h.gate.lock.generation == 1
    assert h.gate.release_lock().cls.value == "OK" and h.gate.lock.generation == 1  # "was not held": no release made
