"""A latch frees the console's lock under a keeper, and a lock that was away leaves no kept login (brief UN-U3a-2b, mcp-354).

Each test names the change that must turn it red. Nothing here clears a latch. Every id and path is made up.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest

from tests.fakes.files import FakeVFileStub, build_sdfiles
from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.link.conftest import fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m5_1 import new_link, read_status, sent_frames  # noqa: F401 - fixture
from tests.link.test_probe_over_link import StockFiles
from tests.server_helpers import Harness, build, console_specs
from tests.test_unattended_gate import FREE, harness
from tests.test_unattended_lock import ON, armed, keeper_rig
from threeds_mcp.appprobe.transport_link import LinkProbeFiles
from threeds_mcp.config import state_dir
from threeds_mcp.guardapp import words
from threeds_mcp.link import client as link
from threeds_mcp.server import gate as gate_module
from threeds_mcp.server import groupfiles
from threeds_mcp.server.app import assemble, idle_release_tick
from threeds_mcp.server.gate import FenceToken, GateSession, ServerIdentity
from threeds_mcp.server.latchfiles import write_pending
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.results import Reason, ToolResult, Unknown, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.wiring import Wiring
from tests.fakes.guard import FakeGuard

pytestmark = pytest.mark.anyio
KEEPER_WORDS = "look at the console, then unlock in the guard app, or open 3ds-mcp guard and press c"
WINDOW_WORDS = words.UNLOCK


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class DiskGuard(FakeGuard):
    """A guard for ``n1`` whose latch reaches the disk, as the real one's does. ``last_mode`` is what it last said it was."""

    def __init__(self, directory: Path, mode: str = "unattended") -> None:
        lease = None if mode == "unattended" else 3600.0
        super().__init__(mode=mode, lease_s=lease, refused={"n1": ""}, parks={"n1": dict(FREE)})
        self.directory, self.last_mode = directory, mode

    async def latch(self, console_id: str, reason: str, *, cls: str = "other") -> bool:
        write_pending(reason, self.directory, console_id=console_id, cls=cls)
        return await super().latch(console_id, reason, cls=cls)

    def latch_pending(self, console_id: str, reason: str, *, cls: str = "other") -> None:
        write_pending(reason, self.directory, console_id=console_id, cls=cls)
        super().latch_pending(console_id, reason, cls=cls)


class Bench:
    """One real gate over fakes on the test's state folder. ``n3ds_t_lose`` ends UNKNOWN after ``during`` ran."""

    def __init__(self, directory: Path, mode: str = "unattended") -> None:
        self.directory = directory
        self.guard = DiskGuard(directory, mode)
        self.h: Harness = harness(self.guard, directory=directory)
        self.gate = self.h.gate
        self.during = None
        add_lose(self)
        self.releases: list[int] = []  # ``in_flight`` at each release of the lock
        real = self.gate.lock.release

        def release() -> bool:
            self.releases.append(self.gate.in_flight)
            return real()

        self.gate.lock.release = release  # type: ignore[method-assign]

    async def text(self, tool: str) -> str:
        return await self.h.text(tool)

    def another_can_take(self) -> bool:
        """What a second process sees: it takes the lock and gives it back."""
        other = MachineLock(self.directory)
        if other.acquire() is not None:
            return False
        other.release()
        return True


def add_lose(b) -> None:
    """Give ``b.h`` (a ``Bench`` or an ``ArmRig``) the tool that ends UNKNOWN."""

    async def lose(_session: GateSession) -> ToolResult:
        if getattr(b, "during", None) is not None:
            await b.during()
        raise Unknown(Reason.CONSOLE_UNKNOWN, "the reply was lost (test)")

    b.h.registry.add(ToolSpec("n3ds_t_lose", lose, Kind.CONSOLE, "test loss", console_specs()[0].budget_for({})))
    b.h.mcp = b.h.registry.build_mcp()


# ---- R9: the lock goes and stays free -----------------------------------------------


@pytest.mark.parametrize("pinned", [False, True], ids=["free", "pinned by an open group"])
async def test_k1_a_latch_frees_the_lock_also_when_pinned(isolated_env, pinned):
    """Red when the pin keeps it."""
    if pinned:
        groupfiles.write_group(groupfiles.GroupFile("g-test-0001", ("n1", "n2"), 1000.0, "test-session"))
    b = Bench(isolated_env)
    assert (b.gate.pin() is not None) is pinned
    reply = await b.text("n3ds_t_lose")
    assert "UNKNOWN" in reply and not b.gate.lock.held, reply
    assert b.another_can_take() and b.another_can_take()


async def test_k2_the_lock_is_not_taken_again(isolated_env):
    """Red when the refusal comes after the acquire."""
    b = Bench(isolated_env)
    await b.text("n3ds_t_lose")
    generation = b.gate.lock.generation
    reply = await b.text("n3ds_t_press")
    assert "REFUSED latch_set" in reply and KEEPER_WORDS in reply, reply
    assert b.gate.lock.generation == generation and not b.gate.lock.held and b.guard.plays == []
    assert (await b.text("n3ds_stop")).startswith("OK")  # a SAFETY tool still runs


async def test_k2b_a_latch_that_missed_the_disk_keeps_its_own_words(isolated_env):
    """Red when the memory latch is not looked at."""
    b = Bench(isolated_env)
    b.gate.memory_latch = "lost a play"
    reply = await b.text("n3ds_t_press")
    assert "REFUSED latch_set" in reply and "restart the server after a person clears the latch" in reply, reply
    assert not b.gate.lock.held and b.gate.lock.generation == 0


@pytest.mark.parametrize("queued_at", ["the fence", "the mutex"])
async def test_k3_the_lock_is_not_freed_under_a_queued_call(isolated_env, queued_at):
    """Red when ``in_flight`` is not looked at (the call that waits at its fence check holds no mutex)."""
    b = Bench(isolated_env)
    first_go, second_go = anyio.Event(), anyio.Event()
    b.during = first_go.wait
    replies: dict[str, str] = {}
    fence = b.gate.fence_check
    held_back: list[str] = []

    async def fence_check(spec, tool_use_id):
        if queued_at == "the fence" and spec.name == "n3ds_t_press":
            held_back.append(spec.name)
            await second_go.wait()
        return await fence(spec, tool_use_id)

    b.gate.fence_check = fence_check  # type: ignore[method-assign]

    async def call(tool: str) -> None:
        replies[tool] = await b.text(tool)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call, "n3ds_t_lose")
        with anyio.fail_after(10):
            while not b.gate._mutex.locked():  # noqa: SLF001
                await anyio.sleep(0.01)
        tasks.start_soon(call, "n3ds_t_press")
        with anyio.fail_after(10):
            while not (held_back or b.gate._mutex.statistics().tasks_waiting):  # noqa: SLF001
                await anyio.sleep(0.01)
        first_go.set()
        if queued_at == "the fence":
            with anyio.fail_after(10):
                while "n3ds_t_lose" not in replies:
                    await anyio.sleep(0.01)
            assert b.gate.lock.held and b.releases == []
            second_go.set()
    assert "REFUSED latch_set" in replies["n3ds_t_press"], replies
    assert b.releases == [0] and not b.gate.lock.held


@pytest.mark.parametrize("what", ["job", "catch"])
async def test_k4_a_job_or_a_catch_keeps_the_lock_until_a_tick_after_it(isolated_env, what):
    """Red when ``busy`` is not looked at, or the tick lacks the call."""
    b = Bench(isolated_env)
    running: list[str] = []
    b.gate.set_job_probe(lambda: running[0] if running and what == "job" else None)
    b.gate.set_catch_probe(lambda: bool(running) and what == "catch")

    async def start() -> None:
        running.append("j1")  # it starts while the call runs

    b.during = start
    await b.text("n3ds_t_lose")
    assert b.gate.lock.held
    await idle_release_tick(b.gate)
    assert b.gate.lock.held
    running.clear()
    await idle_release_tick(b.gate)
    assert not b.gate.lock.held and b.another_can_take()


async def test_k5_a_latch_inside_a_group_action_frees_the_lock_at_its_end(isolated_env):
    """Red when the call at the end of ``hold`` is missing."""
    b = Bench(isolated_env)
    async with b.gate.hold(FenceToken("n3ds_t_lose", None), "n3ds_t_lose", None):
        assert "UNKNOWN" in await b.text("n3ds_t_lose")
        assert b.gate.lock.held
    assert not b.gate.lock.held


async def test_k6_an_open_module_update_is_not_a_latch(isolated_env, monkeypatch):
    """Red when ``peek_latch`` is used."""
    b = Bench(isolated_env)
    assert (await b.text("n3ds_t_press")).startswith("OK")
    monkeypatch.setattr(gate_module, "module_update_latch", lambda _d: "a module update is open")
    await idle_release_tick(b.gate)
    assert b.gate.peek_latch() is not None and b.gate.lock.held


async def test_k7_under_a_window_the_lock_is_kept(isolated_env):
    """Red when the mode is not looked at."""
    b = Bench(isolated_env, mode="window")
    assert "UNKNOWN" in await b.text("n3ds_t_lose")
    await idle_release_tick(b.gate)
    assert b.gate.lock.held
    reply = await b.text("n3ds_t_press")
    assert "REFUSED latch_set" in reply and WINDOW_WORDS in reply and b.gate.lock.held, reply


async def test_k8_freeing_the_lock_sends_nothing(fake, isolated_env, sent_frames):
    """Red when a DISARM goes out."""
    r = await armed(fake, isolated_env)
    guard = DiskGuard(isolated_env)
    r.h.rig.console.guard = r.h.rig.guard = guard
    add_lose(r)
    sent_frames.clear()
    assert "UNKNOWN" in await r.text("n3ds_t_lose")
    await idle_release_tick(r.h.gate)
    assert not r.h.gate.lock.held and r.arms == [ON] and sent_frames == []
    assert r.byte("input") == 2  # what stood on the console stands


# ---- R10: a lock that was away --------------------------------------------------------


def away(gate) -> None:
    """This server's lock goes, another session takes the console and frees it again."""
    assert gate.release_lock().text == "machine lock released"
    other = MachineLock(gate.directory)
    assert other.acquire() is None
    other.release()


def bound(h: Harness, **kw) -> None:
    Wiring(console=h.rig.console, link=h.gate.link, **kw).bind_gate(h.gate)


async def test_k9_the_probes_link_is_opened_anew(fake, isolated_env, monkeypatch):
    """Red when ``routes.renew()`` goes."""
    r = keeper_rig(fake, isolated_env)
    probe = LinkProbeFiles(r.runner, StockFiles(), record=lambda _e: None)
    seen: list[link.LinkClient] = []
    original = link.LinkClient._send

    def recording(self, *args, **kwargs):
        seen.append(self)
        return original(self, *args, **kwargs)

    async def look(_session: GateSession) -> ToolResult:
        await probe.exists("sdmc:/3ds-mcp/probe/tapp/boot.txt")
        return ok("looked")

    r.h.registry.add(ToolSpec("n3ds_t_look", look, Kind.CONSOLE, "test look", console_specs()[0].budget_for({})))
    r.h.mcp = r.h.registry.build_mcp()
    monkeypatch.setattr(link.LinkClient, "_send", recording)
    assert (await r.text("n3ds_t_look")).startswith("OK")
    assert (await r.text("n3ds_t_look")).startswith("OK")
    assert len(set(map(id, seen))) == 1  # the login is kept between calls
    old = seen[0]
    away(r.h.gate)
    seen.clear()
    assert (await r.text("n3ds_t_look")).startswith("OK")
    assert seen and old not in seen and not old.is_open
    probe.close()


@pytest.mark.parametrize("flags", [("gdb_attach",), ("gdb_attach", "gdb_read_running")], ids=["halted", "running"])
async def test_k9_the_debugger_connects_again(isolated_env, flags):
    """Red when ``client.renew()`` goes (running: also when the running-mode read does not look at it)."""
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=flags)) as g:
        sent: list[int] = []  # the number of the connection each packet went out on
        connector, made = g.client._connector, [0]  # noqa: SLF001

        async def spying(host, port):
            stream = await connector(host, port)
            made[0] += 1
            number, send = made[0], stream.send

            async def recorded(data):
                sent.append(number)
                await send(data)

            stream.send = recorded
            return stream

        g.client._connector = spying  # noqa: SLF001

        async def peek(session: GateSession) -> ToolResult:
            await session.console.gdb.read("0MCPTEST", "g_frame", 4)
            return ok("read")

        budget = console_specs()[-1].budget_for({})
        specs = [ToolSpec("n3ds_t_peek", peek, Kind.CONSOLE, "test peek", budget, needs_gdb=flags == ("gdb_attach",))]
        registry, gate = assemble(g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs,
                                  directory=state_dir())  # fmt: skip
        h = Harness(g.rig, registry, gate, registry.build_mcp())
        bound(h, client=g.client)
        first = await h.text("n3ds_t_peek")
        assert first.startswith("OK"), first
        assert (await h.text("n3ds_t_peek")).startswith("OK") and set(sent) == {1}
        away(gate)
        sent.clear()
        again = await h.text("n3ds_t_peek")
        assert again.startswith("OK"), again
        assert sent and set(sent) == {2} and g.stub.connections == 2
        g.client.renew()  # the two other places that reach for the kept connection
        assert (await g.client.check()).ok and g.stub.connections == 3  # gate step 7 does not read the Luma check of before
        if len(flags) > 1:
            await g.client.read("0MCPTEST", "g_frame", 4)  # it stays attached and running
            assert g.client._attached is not None  # noqa: SLF001
            g.client.renew()
            sent.clear()
            await g.client._end_attached_checked()  # noqa: SLF001 - a catch's start
            assert sent == [] and g.client._attached is None  # noqa: SLF001 - no ``D`` on the connection of before


async def test_k9_the_vfile_connection_is_opened_anew(isolated_env):
    """Red when ``files.close()`` goes."""
    stub = FakeVFileStub({"sdmc:/3ds-mcp/testapp/a.bin": b"a"})
    socks: list = []

    def connect(host, port, timeout):
        socks.append(FakeVFileStub.connect(stub, host, port, timeout))
        return socks[-1]

    stub.connect = connect  # type: ignore[method-assign]
    try:
        h = build(specs=[], directory=state_dir())
        files = build_sdfiles(h.rig, stub)

        async def look(_session: GateSession) -> ToolResult:
            await files.exists("sdmc:/3ds-mcp/testapp/a.bin")
            return ok("looked")

        h.registry.add(ToolSpec("n3ds_t_look", look, Kind.CONSOLE, "test look", console_specs()[0].budget_for({})))
        h.mcp = h.registry.build_mcp()
        bound(h, files=files)
        first = await h.text("n3ds_t_look")
        assert first.startswith("OK"), first
        assert (await h.text("n3ds_t_look")).startswith("OK") and len(socks) == 1
        away(h.gate)
        assert (await h.text("n3ds_t_look")).startswith("OK")
        assert len(socks) == 2 and socks[0].fileno() == -1
        files.close()
    finally:
        stub.close()


async def test_k10_a_kept_status_does_not_skip_the_arm(fake, isolated_env):
    """Red when the kept STATUS stays."""
    r = await armed(fake, isolated_env)
    r.runner.routes.note_status(read_status(r.fake))
    assert r.runner.routes.recent_input_arm() == 2
    with new_link(r.fake, neutral=lambda: 3) as lk:  # the other session stops input
        assert lk.arm(1, disarm=True).kind is link.ResultKind.OK
    away(r.h.gate)
    await r.text("n3ds_t_press5")
    assert r.arms == [ON, ON] and r.byte("input") == 2


async def test_k11_a_renewal_makes_no_notice_about_an_armed_service(fake, isolated_env):
    """Red when ``mark_lost`` is used."""
    r = await armed(fake, isolated_env)
    away(r.h.gate)
    reply = await r.text("n3ds_t_press5")
    r.runner.routes.note_status(read_status(r.fake))
    assert r.runner.routes.arm_notice is None, reply


async def test_k12_a_renewal_that_fails_sends_nothing_and_is_tried_again(isolated_env):
    """Red when the error is swallowed."""
    b = Bench(isolated_env)
    works = [True]

    def renew() -> None:
        if not works[0]:
            raise OSError("test")

    b.gate.renew = renew
    assert (await b.text("n3ds_t_press")).startswith("OK")
    works[0] = False
    away(b.gate)
    for _ in range(2):
        reply = await b.text("n3ds_t_press")
        assert reply.startswith("REFUSED internal") and len(b.guard.plays) == 1, reply
    works[0] = True
    assert (await b.text("n3ds_t_press")).startswith("OK") and len(b.guard.plays) == 2


# ---- a keeper that came back (brief UN-U3c-2, H1) ------------------------------------


async def test_h1_a_new_hello_drops_the_context_under_a_keeper_only(isolated_env, monkeypatch):
    """Red when the call is missing, or when the first hello drops too."""
    b = Bench(isolated_env)
    dropped: list[int] = []
    monkeypatch.setattr(b.gate.console.context, "invalidate", lambda: dropped.append(b.guard.hello_count))

    def hello(count: int, mode: str = "unattended") -> None:
        b.guard.hello_count, b.guard.last_mode = count, mode
        b.gate._after_new_hello(mode == "unattended")  # noqa: SLF001 - what the wiring calls with the status bound

    hello(1)
    assert dropped == []  # the first hello of a server drops nothing
    hello(2)
    hello(2)
    assert dropped == [2]
    hello(3, "lease")  # a person's window: what is on the screen is what the person sees
    assert dropped == [2]
