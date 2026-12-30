"""SPEED-PLAN S1: fewer trips per press. The real gate, the real ``ArmLink`` and link client over a scripted console (trips are
counted there) and, for the file call, over ``fakeconsole --arm``. Loopback addresses and throwaway keys only.

A trip here is what the Mac waits for: a connect, HELLO, the sign-in, and then each request."""

import asyncio
import contextlib
import socket
import struct
from types import SimpleNamespace

import pytest

from tests.link.scripted import ScriptedConsole, status_payload
from tests.link.test_home_input import Home, keeper
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixture
from tests.link.waitclock import WaitClock
from tests.fakes.screens import make_screen_rig
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles, build_file_tools
from threeds_mcp.input.tools import input_specs
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import linkrun
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
KEY = bytes(range(32))  # the key ``Home``'s link target holds
ARM_ON = struct.pack("<BiBi", 2, 0, 0, 0)  # input "already on"


class Console:
    """A scripted console that notes every request. ``cut(conn, what)`` returning True drops the connection instead of answering."""

    def __init__(self) -> None:
        self.asked: list[tuple[int, int]] = []  # (connection, frame type)
        self.cut = lambda conn, ftype: False
        self.op_state = frames.OpState.DONE_OK
        self.it = ScriptedConsole(KEY, self.serve)
        self.port = self.it.port

    def serve(self, conn) -> None:
        replies = {
            frames.T_STATUS: lambda: conn.ok(status_payload(tail={"input_arm": 1})),
            frames.T_ARM: lambda: conn.ok(ARM_ON),
            frames.T_GRANT_LIST: lambda: conn.ok(b"\x00"),
            frames.T_OP_QUERY: lambda: conn.ok(bytes([self.op_state])),
        }

        def answer(ftype: int):
            def handle(c, _frame) -> None:
                self.asked.append((c.index, ftype))
                if self.cut(c, ftype):
                    raise ConnectionError
                replies[ftype]()

            return handle

        conn.serve({ftype: answer(ftype) for ftype in replies})

    def count(self, ftype: int) -> int:
        return sum(1 for _, got in self.asked if got == ftype)

    def trips(self) -> int:
        return 3 * len({index for index, _ in self.asked}) + len(self.asked)

    def clear(self) -> None:
        self.asked.clear()


@pytest.fixture
def scripted(isolated_env, monkeypatch):
    made: list[Console] = []

    def build() -> tuple[Console, Home]:
        console = Console()
        made.append(console)
        return console, keeper(Home(lambda *_options: console, isolated_env, monkeypatch), monkeypatch)

    yield build
    for console in made:
        console.it.stop()


async def press(rig: Home) -> str:
    return await rig.text("n3ds_press", buttons=["RIGHT"])


async def test_a_press_is_five_trips_and_the_first_one_six(scripted, monkeypatch):
    """T4. Red on a press that connects for each question or asks for the grant list first."""
    console, rig = scripted()
    silences: list[tuple[int, float]] = []
    real = link.LinkClient._ok

    def ok(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        silences.append((frame_type, self._io_timeout))
        return real(self, frame_type, *args, **kwargs)

    monkeypatch.setattr(link.LinkClient, "_ok", ok)
    assert (await press(rig)).startswith("OK")  # the first one after a pause: STATUS says input is on, the title, the proof
    first = (console.trips(), console.count(frames.T_ARM), console.count(frames.T_STATUS))
    kinds = {ftype for _, ftype in console.asked}
    console.clear()
    silences.clear()
    assert (await press(rig)).startswith("OK")
    assert (console.trips(), console.count(frames.T_ARM)) == (5, 1), console.asked
    assert first == (6, 1, 2), first  # one trip more: the STATUS that says input is still on (ARM asks none: S4 point 4)
    assert frames.T_GRANT_LIST not in kinds | {ftype for _, ftype in console.asked}
    assert [s for f, s in silences if f == frames.T_STATUS] == [10.0]  # the title on a new connection; the proof takes that STATUS


@pytest.mark.parametrize("case", ["cut before STATUS", "cut after ARM", "a link call in between", "too old"])
async def test_a_connection_handed_on_fails_safely(scripted, monkeypatch, case):
    """T5. Red when a kept connection that died, or was pushed off, costs the press or gets the ARM sent twice."""
    console, rig = scripted()
    before_play = rig.gate.oneway.before_play
    kept: list[object] = []

    async def between(*args):
        place = await before_play(*args)
        if case == "too old":
            await asyncio.sleep(0.5)
        else:
            other = rig.arm.runner.open_link()  # as a save copy does between the title and the ARM
            kept.append(rig.arm.runner._kept)
            with other:
                other.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())
        return place

    if case == "cut before STATUS":
        monkeypatch.setattr(link, "JUST_READ_S", -1.0)  # ARM reads its own STATUS, as after a pause
        console.cut = lambda c, ftype: c.index == 0 and ftype == frames.T_STATUS and console.count(frames.T_STATUS) == 2
    elif case == "cut after ARM":
        console.cut = lambda c, ftype: ftype == frames.T_ARM
    else:
        monkeypatch.setattr(linkrun, "KEPT_S", 0.2 if case == "too old" else linkrun.KEPT_S)
        monkeypatch.setattr(rig.gate.oneway, "before_play", between)
    text = await press(rig)
    assert console.count(frames.T_ARM) == 1, console.asked  # an ARM that went out is never sent again
    assert rig.arm.runner._kept is None
    if case == "cut after ARM":  # settled as before the change
        assert text.startswith("REFUSED menu_unproven") and "STATUS settled it" in text and rig.shown == [], text
        return
    assert text.startswith("OK"), text
    assert len(console.it.connections) == {"cut before STATUS": 2, "a link call in between": 3, "too old": 2}[case], console.asked
    if case == "a link call in between":
        assert kept == [None]  # closed before the other call signed in


async def test_a_kept_connection_dead_right_before_arm_is_not_ok(scripted, monkeypatch):
    """Review missing test 3, with the default ``JUST_READ_S``: the connection dies after STATUS, so ARM is the first frame on
    the dead connection and the console never gets it. Red when the lost ARM is sent again, or the call ends OK."""
    console, rig = scripted()
    sent: list[int] = []
    real = link.LinkClient.call_s

    def call_s(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if frame_type == frames.T_ARM:
            if not sent:
                for conn in console.it.connections:
                    with contextlib.suppress(OSError):  # one already closed
                        conn.sock.shutdown(socket.SHUT_RDWR)
            sent.append(frame_type)
        return real(self, frame_type, *args, **kwargs)

    assert (await press(rig)).startswith("OK")  # a connection is kept
    console.clear()
    console.op_state = frames.OpState.NOT_SEEN  # what a console says of an op it never received
    monkeypatch.setattr(link.LinkClient, "call_s", call_s)
    shown = len(rig.shown)
    text = await press(rig)
    assert sent == [frames.T_ARM] and console.count(frames.T_ARM) == 0, (sent, console.asked)
    assert not text.startswith("OK") and "internal" not in text and len(rig.shown) == shown, text



async def test_a_file_call_after_a_press_still_asks_for_the_grants(fake, isolated_env, tmp_path, monkeypatch):
    """T6. Real C. Red when a press's way of asking (no grant list) reaches the file tools."""
    console = fake("--arm", "--arm-hand", "1")
    view = GrantView()
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", KEY, console.port)
    monkeypatch.setattr(link, "default_link_target", lambda: target)
    runner = LinkRunner(table, view, link_target=lambda: target, link_factory=lambda t: link.Link(t, clock=WaitClock(5.0), io_timeout=10.0))
    stub = SimpleNamespace(run=SimpleNamespace(current=lambda: None, record=lambda event: None))
    files = build_file_tools(stub, SimpleNamespace(cap_bytes=1000), put_sources=lambda: [str(tmp_path)],
                             link_files=LinkFiles(runner, Policy(lambda: [], lambda: ["sdmc:/3ds-mcp"], lambda: [])))  # type: ignore[arg-type]
    rig = make_screen_rig(isolated_env, screens_kw={"menu_initial": "deferred"}, extra_specs=[*input_specs(lambda: "L+Y"), *files])
    rig.harness.gate.arm_link = ArmLink(runner)
    asked: list[int] = []
    real = link.LinkClient.call_s

    def call_s(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        asked.append(frame_type)
        return real(self, frame_type, *args, **kwargs)

    monkeypatch.setattr(link.LinkClient, "call_s", call_s)
    assert (await rig.text("n3ds_press", buttons=["RIGHT"])).startswith("OK")
    assert frames.T_GRANT_LIST not in asked and frames.T_ARM in asked
    text = await rig.text("n3ds_ls", path="/3ds-mcp")
    assert text.startswith("OK") and frames.T_GRANT_LIST in asked, text
