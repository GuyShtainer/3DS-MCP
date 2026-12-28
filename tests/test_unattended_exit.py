"""A server that ends switches off what the link armed (brief UN-U1b-2; UNATTENDED-PLAN 6.1 row G4), at its real call site,
``server.app._serve_async``, with two consoles (``n1`` and ``o3``), a scripted console behind each and a guard whose status is made up.

Each test names the change that must turn it red. Every id, key and host is made up.
"""

from __future__ import annotations

import logging
import socket
import struct

import anyio
import pytest

from tests.link.scripted import ScriptedConsole, status_payload
from tests.link.waitclock import WaitClock
from threeds_mcp.config import console_toml_path, rosalina_key_path
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import app, slots
from threeds_mcp.server.asyncguard import AsyncGuard, GuardUnreachable
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.registry import Registry

pytestmark = pytest.mark.anyio

HOSTS = {"n1": "192.0.2.1", "o3": "192.0.2.3"}
KEYS = {"n1": bytes([1]) * 32, "o3": bytes([3]) * 32}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _refuse(console, console_id):
    return False


class Armed:
    """One scripted console: STATUS carries ``byte`` for input, a ``DISARM`` turns a link's 2 off (or is cut, for good)."""

    def __init__(self, console_id: str, byte: int, *, cut: bool = False) -> None:
        self.byte, self.cut, self.dead = byte, cut, False
        self.events: list[str] = []  # neutral steps, DISARM frames and link closes, in order
        self.console = ScriptedConsole(KEYS[console_id], self._serve)

    def _serve(self, conn) -> None:
        if not self.dead:
            conn.serve({frames.T_STATUS: self._status, frames.T_DISARM: self._disarm})

    def _status(self, conn, frame) -> None:
        conn.ok(status_payload(tail={"input_arm": self.byte, "debugger_arm": 0}))

    def _disarm(self, conn, frame) -> None:
        self.events.append(f"disarm:{frame.payload[-1]}")
        if self.cut:
            self.dead = True
            raise ConnectionError
        self.byte = 0
        conn.ok(struct.pack("<BiBi", 1, 0, 0, 0))

    def neutral(self) -> int:
        self.events.append("neutral")
        return 3

    def factory(self, target: link.LinkTarget) -> link.Link:
        lk = link.Link(target, clock=WaitClock(5.0), io_timeout=10.0, neutral_step=self.neutral)
        close = lk.close

        def closing() -> None:
            self.events.append("closed")
            close()

        lk.close = closing  # type: ignore[method-assign]
        return lk

    @property
    def connected(self) -> int:
        return len(self.console.connections)

    @property
    def disarms(self) -> list[str]:
        return [event for event in self.events if event.startswith("disarm")]


class Exit:
    """Runs ``_serve_async`` once: ``during`` sets the state a serving server would have, then the client goes."""

    def __init__(self, monkeypatch) -> None:
        self.wirings: dict[str, object] = {}
        self.gates: dict[str, object] = {}
        self.order: list[str] = []
        self.consoles: dict[str, Armed] = {}
        self.monkeypatch = monkeypatch
        for console_id, host in HOSTS.items():
            path = console_toml_path(console_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'host = "{host}"\n')
            rosalina_key_path(console_id).write_bytes(KEYS[console_id])
        self._wrap()

    def _wrap(self) -> None:
        real_assemble, real_build = app.assemble_wiring, slots.build_wiring
        real_aclose, real_release = AsyncGuard.aclose, MachineLock.release
        order = self.order

        def assemble_wiring(wiring, **kw):
            registry, gate = real_assemble(wiring, **kw)
            self.gates[wiring.console_id] = gate
            return registry, gate

        def build_wiring(guard, **kw):
            wiring = real_build(guard, **kw)
            self.wirings[wiring.console_id] = wiring
            catch, jobs, disarm = wiring.shutdown_catch, wiring.shutdown_jobs, wiring.shutdown_disarm

            async def shutdown_catch():
                order.append(f"catch {wiring.console_id}")
                await catch()

            def shutdown_jobs(wait_s: float = 3.0):
                order.append(f"copies {wiring.console_id}")
                return jobs(wait_s)

            def shutdown_disarm(budget_s: float = 10.0):
                order.append(f"disarm {wiring.console_id}")
                return disarm(budget_s)

            wiring.shutdown_catch, wiring.shutdown_jobs, wiring.shutdown_disarm = shutdown_catch, shutdown_jobs, shutdown_disarm
            return wiring

        async def aclose(guard):
            order.append("guard closed")
            await real_aclose(guard)

        def release(lock):
            if lock.held:
                order.append("released")
            real_release(lock)

        self.monkeypatch.setattr(app, "accept_calibration", _refuse)
        self.monkeypatch.setattr(app, "assemble_wiring", assemble_wiring)
        self.monkeypatch.setattr(slots, "build_wiring", build_wiring)
        self.monkeypatch.setattr(AsyncGuard, "aclose", aclose)
        self.monkeypatch.setattr(MachineLock, "release", release)

    async def run(self, consoles: dict[str, Armed], *, mode: str = "unattended", held: tuple[str, ...] = ("n1",),
                  latched: tuple[str, ...] = (), port: int | None = None) -> None:  # fmt: skip
        self.consoles = consoles

        async def exchange(guard, request, timeout):
            if request["op"] != "status":
                raise GuardUnreachable("no guard in this test")
            ids = {cid: {"latched": False, "refused": "", "park": None} for cid in HOSTS}
            return {"ok": True, "protocol": 3, "mode": mode, "ids": ids}

        async def during(server):
            for console_id, armed in consoles.items():
                wiring = self.wirings[console_id]
                target = link.LinkTarget("127.0.0.1", KEYS[console_id], port or armed.console.port)
                wiring.runner._target = lambda target=target: target
                wiring.runner._factory = armed.factory
            await self.wirings["n1"].console.guard.status()  # as a tool call's gate does
            for console_id in held:
                assert self.gates[console_id].lock.acquire() is None
            for console_id in latched:
                self.gates[console_id].memory_latch = "lost a play"
            for gate in self.gates.values():
                gate._token = anyio.lowlevel.current_token()  # the loop hop production uses

        self.monkeypatch.setattr(AsyncGuard, "_exchange", exchange)
        self.monkeypatch.setattr(Registry, "serve_stdio", staticmethod(during))
        try:
            await app._serve_async()
        finally:
            for armed in consoles.values():
                await anyio.to_thread.run_sync(armed.console.stop)


async def test_g4_what_the_link_armed_goes_off(isolated_env, monkeypatch, caplog):
    """Red when the call is not made."""
    server, n1 = Exit(monkeypatch), Armed("n1", 2)
    with caplog.at_level(logging.WARNING):
        await server.run({"n1": n1})
    assert n1.events == ["neutral", "disarm:1", "closed"] and n1.byte == 0
    assert "console n1: what the link armed was stopped" in caplog.text and "192.0.2" not in caplog.text
    assert server.gates["n1"].latch_reason() is None


async def test_g4b_what_a_person_switched_on_stays(isolated_env, monkeypatch):
    """Red when byte 1 is counted as the link's."""
    server, n1 = Exit(monkeypatch), Armed("n1", 1)
    await server.run({"n1": n1})
    assert n1.connected == 1 and n1.events == ["closed"] and n1.byte == 1


async def test_g4c_with_no_lock_no_command_is_sent(isolated_env, monkeypatch):
    """Red when the lock check goes."""
    server, n1 = Exit(monkeypatch), Armed("n1", 2)
    await server.run({"n1": n1}, held=())
    assert n1.connected == 0 and n1.byte == 2


@pytest.mark.parametrize(("held", "other"), [("n1", "o3"), ("o3", "n1")])
async def test_g4d_each_console_is_judged_by_its_own_lock(isolated_env, monkeypatch, held, other):
    """Red when only the primary slot is served, or all of them."""
    server, consoles = Exit(monkeypatch), {"n1": Armed("n1", 2), "o3": Armed("o3", 2)}
    await server.run(consoles, held=(held,))
    assert consoles[held].disarms == ["disarm:1"] and consoles[other].connected == 0 and consoles[other].byte == 2


async def test_at_a_latch_hands_off(isolated_env, monkeypatch):
    """Red when the latch check goes."""
    server, n1 = Exit(monkeypatch), Armed("n1", 2)
    await server.run({"n1": n1}, latched=("n1",))
    assert n1.connected == 0 and n1.byte == 2


async def test_with_a_person_at_the_window_nothing_is_sent(isolated_env, monkeypatch):
    """Red when the mode is not read."""
    server, n1 = Exit(monkeypatch), Armed("n1", 2)
    await server.run({"n1": n1}, mode="window")
    assert n1.connected == 0 and n1.byte == 2


async def test_it_is_done_while_the_console_is_still_ours(isolated_env, monkeypatch):
    """Red when the step is placed after the guard's close or the lock's release."""
    server = Exit(monkeypatch)
    await server.run({"n1": Armed("n1", 2)})
    order = [step for step in server.order if "o3" not in step]
    order = order[order.index("catch n1"):]  # the guard's close also runs earlier, in the start path
    assert order == ["catch n1", "copies n1", "disarm n1", "guard closed", "released"], server.order


async def test_an_unproven_disarm_latches_and_the_exit_goes_on(isolated_env, monkeypatch):
    """Red when the result is dropped."""
    server, n1 = Exit(monkeypatch), Armed("n1", 2, cut=True)
    await server.run({"n1": n1})
    reason = server.gates["n1"].latch_reason()
    assert reason is not None and reason.startswith("exit: DISARM could not be proven: "), reason
    assert server.order[-2:] == ["guard closed", "released"] and n1.events[-1] == "closed"


async def test_a_console_that_does_not_answer_is_logged_and_not_latched(isolated_env, monkeypatch, caplog):
    """Red when a failure that changed nothing latches, or the log names the address."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        closed_port = free.getsockname()[1]
    server, n1 = Exit(monkeypatch), Armed("n1", 2)
    with caplog.at_level(logging.WARNING):
        await server.run({"n1": n1}, port=closed_port)
    assert server.gates["n1"].latch_reason() is None and server.order[-1] == "released"
    assert "console n1: exit DISARM " in caplog.text and "192.0.2" not in caplog.text and "127.0.0" not in caplog.text


async def test_with_the_time_used_up_nothing_more_is_sent(isolated_env, monkeypatch, caplog):
    """Red when the budget for all consoles together is not counted."""
    monkeypatch.setattr(app, "EXIT_DISARM_TOTAL_S", 0.0)
    server, n1 = Exit(monkeypatch), Armed("n1", 2)
    with caplog.at_level(logging.WARNING):
        await server.run({"n1": n1})
    assert n1.connected == 0 and "console n1: exit DISARM skipped" in caplog.text
