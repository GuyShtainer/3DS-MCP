"""Probe suite fixtures.  Isolation and the network fence come from tests/conftest.py (autouse)."""
from __future__ import annotations

import pytest


@pytest.fixture
def rig():
    """Virtual clock + console + RSP stub + guard; fails the test on any rule-7 violation."""
    from probe_fakes import FakeClock, FakeConsole, FakeGuard, FakeStub, Rig

    clock = FakeClock()
    console = FakeConsole(clock)
    stub = FakeStub(console, clock)
    guard = FakeGuard(clock, console)
    wired = Rig(clock, console, stub, guard)
    yield wired
    wired.close()
    assert stub.violations == [], stub.violations
