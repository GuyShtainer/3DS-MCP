"""Fakes for the hardware start of ``3ds-mcp run --hardware`` (B4 plan section 6; HW1b writes them, HW2 extends them).

Nothing here touches a console, a guard or an emulator: a scripted guard that records every op, a clock that lets the test play
Guy (press ``g``), an order log that sees the detector, the link connects, the guard ops and the lock calls in one list."""

from __future__ import annotations

import socket
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from threeds_mcp.server.facade import GuardStatus
from threeds_mcp.server.machinelock import MachineLock


class OrderLog:
    """One list of events in the order they happened: ``detector``, ``connect``, ``guard:<op>``, ``lock.acquire``, ``lock.release``."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def add(self, event: str) -> None:
        self.events.append(event)

    def count(self, event: str) -> int:
        return self.events.count(event)

    def first(self, event: str) -> int:
        return self.events.index(event) if event in self.events else -1

    def guard_ops(self) -> list[str]:
        return [e for e in self.events if e.startswith("guard:")]


class FakeGuard:
    """A guard whose ``status`` follows a script (one ``GuardStatus`` per call; the last one repeats) or, with no script left,
    the live fields the test sets with ``bind`` and ``grant``. Every op is recorded; ``aclose`` is counted apart (it is not an op)."""

    def __init__(self, log: OrderLog | None = None, *, script: list[GuardStatus] | None = None, protocol: int = 2) -> None:
        self.log = log or OrderLog()
        self.script = list(script or [])
        self.reachable = True
        self.protocol = protocol
        self.bound = False
        self.lease_s: float | None = None
        self.latch: str | None = None
        self.latches: dict[str, str] | None = None
        self.hellos: list[dict[str, Any]] = []
        self.statuses = 0
        self.closes = 0
        self.pending: list[tuple[str, str]] = []
        self.hello_binds = False  # True: a hello alone makes this client the bound one (the guard's chooser was answered)

    @property
    def ops(self) -> list[str]:
        return self.log.guard_ops()

    def bind(self) -> None:
        """Guy presses g and picks this client."""
        self.bound = True

    def grant(self, minutes: float) -> None:
        """Guy's grant: the lease runs ``minutes`` from now (the fake keeps the seconds left)."""
        self.lease_s = minutes * 60.0

    async def status(self) -> GuardStatus:
        self.log.add("guard:status")
        self.statuses += 1
        if self.script:
            return self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return GuardStatus(reachable=self.reachable, protocol=self.protocol, bound=self.bound, lease_s=self.lease_s,
                           latch=self.latch, latches=self.latches)  # fmt: skip

    async def hello(self, *, pid: int, name: str, code: str) -> bool:
        self.log.add("guard:hello")
        self.hellos.append({"pid": pid, "name": name, "code": code})
        if self.hello_binds:
            self.bound = True
        return True

    def latch_pending(self, console_id: str, reason: str) -> None:
        self.log.add("guard:latch_pending")
        self.pending.append((console_id, reason))
        self.latch = reason

    async def aclose(self) -> None:
        self.closes += 1


class FakeClock:
    """``monotonic`` and ``sleep`` over a number the test owns; ``on_sleep(clock)`` is where the test plays Guy."""

    def __init__(self, on_sleep: Callable[[FakeClock], None] | None = None) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(self)


def other_process_lock(directory: Path) -> MachineLock:
    """A second ``MachineLock`` on the same folder: it stands for another process (flock is per open file, so the first holder wins)."""
    lock = MachineLock(directory)
    assert lock.acquire() is None
    return lock


def spy_connects(monkeypatch: Any, log: OrderLog) -> None:
    """Record every socket ``connect`` and ``connect_ex`` as ``connect`` (the conftest fence is wrapped, not replaced)."""
    original = socket.socket.connect
    original_ex = socket.socket.connect_ex

    def connect(self: socket.socket, address: Any) -> Any:
        log.add("connect")
        return original(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        log.add("connect")
        return original_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


def with_lease(status: GuardStatus, **changes: Any) -> GuardStatus:
    return replace(status, **changes)


def spy_lock(monkeypatch: Any, log: OrderLog) -> None:
    """Record every ``MachineLock.acquire`` and ``release`` as ``lock.acquire`` / ``lock.release``."""
    acquire, release = MachineLock.acquire, MachineLock.release

    def acquiring(self: MachineLock) -> Any:
        log.add("lock.acquire")
        return acquire(self)

    def releasing(self: MachineLock) -> Any:
        log.add("lock.release")
        return release(self)

    monkeypatch.setattr(MachineLock, "acquire", acquiring)
    monkeypatch.setattr(MachineLock, "release", releasing)


def spy_detector(monkeypatch: Any, log: OrderLog) -> None:
    """Replace the route detector where ``build_wiring`` looks it up: each detection is one ``detector`` event, nothing is sent."""
    from types import SimpleNamespace  # noqa: PLC0415

    def make(host: Any, console_id: str = "n1") -> Any:
        if host is None:
            return None

        def detect() -> Any:
            log.add("detector")
            return SimpleNamespace(status=None)

        return detect

    monkeypatch.setattr("threeds_mcp.server.wiring._detector", make)
