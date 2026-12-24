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

    def latch_pending(self, console_id: str, reason: str, *, cls: str = "other") -> None:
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


# ---------------------------------------------------------------------------------------------- HW2: the batch loop (run_hardware)
class LoggedGuard(FakeGuard):
    """``FakeGuard`` whose ``aclose`` is one ``aclose`` event, so one list shows ``aclose`` before ``lock.release``."""

    async def aclose(self) -> None:
        self.log.add("aclose")
        await super().aclose()


class _FakeLock:
    def __init__(self, log: OrderLog) -> None:
        self.log = log

    def release(self) -> None:
        self.log.add("lock.release")


class Script:
    """What the dispatcher answers for one recipe: ``start`` once, each of ``nexts`` in turn (the last repeats), ``end`` once.
    ``verdict`` is what the (faked) judge reads from the run folder named in the end result; ``on_end`` runs after the end call
    (a place to play Guy: take the lease away, set a latch)."""

    def __init__(self, start: Any = None, nexts: list[Any] | None = None, end: Any = None, verdict: str = "PASS",
                 on_end: Callable[[], None] | None = None) -> None:
        self.start = start or ok_result()
        self.nexts = list(nexts or [ok_result(done=True)])
        self.end = end
        self.verdict = verdict
        self.on_end = on_end


def ok_result(**data: Any) -> Any:
    from threeds_mcp.server.results import ResultClass, ToolResult  # noqa: PLC0415

    return ToolResult(ResultClass.OK, text="ok", data=dict(data))


def bad_result(cls: str, reason: str = "internal", text: str = "x", **data: Any) -> Any:
    from threeds_mcp.server.results import Reason, ResultClass, ToolResult  # noqa: PLC0415

    return ToolResult(ResultClass(cls), Reason(reason), text, dict(data))


class FakeDispatcher:
    """Scripted ``n3ds_recipe_start`` / ``next`` / ``end`` results per recipe name. It consumes the runner's real fence on every call, so
    ``calls`` holds each call with whether the fence was armed for it; an unarmed call gets a REFUSED result."""

    def __init__(self, log: OrderLog, fence: Any, scripts: dict[str, Script]) -> None:
        self.log = log
        self.fence = fence
        self.scripts = scripts
        self.calls: list[tuple[str, dict[str, Any], bool]] = []
        self.current = ""
        self.raise_on: str | None = None  # a tool name whose call raises RuntimeError
        self.hang_on: str | None = None  # a tool name whose call waits forever (cancel tests)
        self.latch_on_cancel: list[str | None] | None = None  # the fake gate's latch cell, set when a hung call is cancelled
        self.latch_cell: list[str | None] = [None]
        self.slots: dict[str, Any] = {}
        self.verdicts: dict[str, str] = {}

    def tools(self) -> list[str]:
        return [name for name, _args, _armed in self.calls]

    async def call(self, spec: Any, kwargs: Any, console: Any, tool_use_id: Any) -> Any:
        import anyio  # noqa: PLC0415

        tool = spec.name
        verdict = await self.fence.consume(tool)
        self.calls.append((tool, dict(kwargs), verdict.allowed))
        if not verdict.allowed:
            return bad_result("REFUSED", "bad_argument")
        if self.raise_on == tool:
            raise RuntimeError("runner bug")
        if self.hang_on == tool:
            try:
                await anyio.sleep_forever()
            except BaseException:
                if self.latch_on_cancel is not None:  # the gate's cancel path latches when a step already ran
                    self.latch_on_cancel[0] = "cancelled mid-step"
                raise
        if tool == "n3ds_recipe_start":
            self.current = kwargs["recipe"]
            return self.scripts[self.current].start
        script = self.scripts[self.current]
        if tool == "n3ds_recipe_next":
            return script.nexts.pop(0) if len(script.nexts) > 1 else script.nexts[0]
        name = f"run-{self.current.replace('/', '-')}"
        self.verdicts[name] = script.verdict
        result = script.end or ok_result(verdict=script.verdict, folder=f"runs/{name}", first_line="")
        if script.on_end is not None:
            script.on_end()
        return result


def fake_hardware_start(log: OrderLog, guard: FakeGuard, scripts: dict[str, Script], *, segments: int = 2, lease_required_s: float = 100.0,
                        latch: list[str | None] | None = None, identity: Any = None) -> Any:
    """A ``HardwareStart`` built from fakes: no ``start_hardware`` run. Returns it; the fake dispatcher is ``start.dispatcher``."""
    from pathlib import Path as _Path  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    from threeds_mcp.runcli.fence import RecipeRunnerFence  # noqa: PLC0415
    from threeds_mcp.runcli.hwstart import HardwareStart, runner_identity  # noqa: PLC0415

    fence = RecipeRunnerFence()
    held = latch if latch is not None else [None]
    slot = SimpleNamespace(
        registry=SimpleNamespace(spec=lambda tool: SimpleNamespace(name=tool)),
        gate=SimpleNamespace(latch_reason=lambda: held[0], lock=_FakeLock(log)),
        wiring=SimpleNamespace(console=SimpleNamespace(files=SimpleNamespace(close=lambda: log.add("files.close")))),
    )
    dispatcher = FakeDispatcher(log, fence, scripts)
    dispatcher.slots = {"n1": slot}
    dispatcher.latch_cell = held  # a test sets ``latch_on_cancel = latch_cell`` to model the gate's cancel latch
    plans = [SimpleNamespace(lease_required_s=lease_required_s, segments=segments) for _ in scripts]
    return HardwareStart(dispatcher, slot, "n1", guard, fence, identity or runner_identity(), plans, 600.0, _Path("runs"), (), 0)


def fake_selected(*names: str) -> list[Any]:
    from types import SimpleNamespace  # noqa: PLC0415

    return [SimpleNamespace(entry=SimpleNamespace(app=n.split("/")[0], name=n.split("/")[1], source="repo"), loaded=None, label=n)
            for n in names]


def fake_judge(start: Any) -> Callable[..., Any]:
    """Stand-in for ``report_runs_with_sha``: the verdict the dispatcher recorded for the named run folder."""
    from threeds_mcp.runcli.codes import Outcome, Verdict  # noqa: PLC0415

    def judge(names: Any, root: Any, loader: Any) -> Any:
        name = names[0]
        return [Outcome(name, name, "repo", Verdict(start.dispatcher.verdicts[name]), run_public=name, run_private=name)], {}

    return judge
