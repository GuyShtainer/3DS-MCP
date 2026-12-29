"""A keeper's session as it starts, end to end (UN-FIRST-REVIEW B1, C1). The real server from the real wiring, so the screen
tracker starts as a server's does (the Rosalina menu not proven closed); the real link client to ``fakeconsole --arm`` for STATUS,
ARM and pictures; and a real keeper on its socket with the real rules, whose input arrives as datagrams at a loopback receiver:
the console's own record of what was pressed. Loopback addresses and throwaway keys only."""

import os

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import FakeFence
from tests.link._shared import KEY_HEX
from tests.server_helpers import CALIBRATED, Harness
from tests.test_unattended_engine import LiveKeeper
from tests.test_unattended_policy import TITLE_ID
from tests.test_unattended_rules import HOSTS
from tests.test_unattended_switches import policy
from threeds_mcp.config import ENV_LINK_PORT, ConsoleConfig, console_state_dir, rosalina_key_path, state_dir, write_console_config
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.screens.templates import Pixels, Region, TemplateStore
from threeds_mcp.server import app, wiring
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.unattended import rules

pytestmark = pytest.mark.anyio

LOOPBACK = "127.0.0.1"
LISTED = TITLE_ID
UNLISTED = "000400000F3DE701"


async def _no_neutral() -> int:
    raise AssertionError("the direct neutral sender is not the keeper's: nothing here may use it")


def word(text: str) -> str:
    """The class and the reason word of a reply, exactly."""
    return " ".join(text.split()[:2]).rstrip(":")


class Session:
    """One server and one keeper over one fake console."""

    def __init__(self, live: LiveKeeper, built: wiring.Wiring, harness: Harness) -> None:
        self.live, self.wiring, self.harness = live, built, harness

    async def text(self, tool: str, **kw) -> str:
        return await self.harness.text(tool, **kw)

    def pressed(self) -> list[bytes]:
        """Every packet but the neutral one that reached the console since it started."""
        return [packet for packet in self.live.rx["n1"].drain(0.3, settle=0.05) if packet != NEUTRAL_PACKET]

    def first_press(self) -> None:
        """Wait for the first packet that is not neutral (``drain`` would wait for the whole play: it sends at 60 Hz)."""
        sock = self.live.rx["n1"].sock
        sock.settimeout(20)
        while sock.recv(64) == NEUTRAL_PACKET:
            pass

    async def picture(self) -> None:
        text = await self.text("n3ds_screenshot", which="both", inline_all=True, route="link")  # the lower screen in the reply
        assert text.startswith("OK"), text


@pytest.fixture
def session(fake, isolated_env, tmp_path, monkeypatch):
    """``session(*options of the fake console)``. The keeper's policy and the server's both list one app, ``fake-app``."""
    keepers: list[LiveKeeper] = []

    def make(*options: str, hand: bool = True) -> Session:
        console = fake("--arm", *(("--arm-hand", "1") if hand else ()), *options)  # ``hand``: input was switched on by hand
        monkeypatch.setenv(ENV_LINK_PORT, str(console.port))
        write_console_config(ConsoleConfig(LOOPBACK, "L+Down+Select"))
        key = rosalina_key_path("n1")
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_bytes(bytes.fromhex(KEY_HEX))
        served = policy()
        monkeypatch.setattr(wiring, "load_installed", lambda **_: served)
        # the fake console's card holds no Luma settings file: its one line is given at the client
        monkeypatch.setattr(wiring.ArmLink, "menu_config", _menu_config)
        monkeypatch.setitem(HOSTS, "n1", LOOPBACK)  # the keeper serves the address the server's slot uses
        monkeypatch.setattr(rules, "check_console_host", _loopback_only)  # a keeper refuses loopback; here it is the console
        live = LiveKeeper(tmp_path)
        live.world.combos["n1"] = "L+DOWN+SELECT"
        keepers.append(live.__enter__())
        where = console_state_dir("n1")
        built = wiring.build_wiring(AsyncGuard(), neutral=_no_neutral, calibration=loaded(where, CALIBRATED),
                                    fence=FakeFence(allow_all=True))  # fmt: skip
        guard = built.console.guard
        guard.hosts, guard.expected_ids = {"n1": LOOPBACK}, ("n1",)  # as ``slots`` does
        registry, gate = app.assemble_wiring(built, identity=ServerIdentity(os.getpid(), "3ds-mcp serve", "KQZT"))
        return Session(live, built, Harness(None, registry, gate, registry.build_mcp()))

    yield make
    for live in keepers:
        live.__exit__(None, None, None)


async def _menu_config(self, session) -> str:  # noqa: ANN001
    return "rosalina_menu_combo = L+Down+Select\n"


def _loopback_only(host: str) -> None:
    assert host == LOOPBACK, "the rehearsal speaks to nothing but this machine"


def save_one_way(pixels: Pixels, name: str = "delete-save") -> None:
    TemplateStore(state_dir() / "oneway").save(name, "bottom", Region(0, 0, 320, 240), pixels)


def some_other_screen() -> None:
    """A touch needs at least one saved one-way screen; this one is no screen of the fake console."""
    save_one_way(Pixels(320, 240, bytes([255, 0, 255]) * (320 * 240)))


def lower_screen() -> Pixels:
    """The fake console's lower screen as the keeper's look reads it."""
    lk = link.Link(link.default_link_target("n1"))
    try:
        got = lk.read_only(frames.ROLE_CONTROL, lambda client: client.shot_exact(frames.SCREEN_BOTTOM))
        return got.value.pixels["bottom"]  # type: ignore[union-attr]
    finally:
        lk.close()


async def test_picture_touch_on_home_picture(session):
    some_other_screen()
    s = session()
    assert s.wiring.console.context.menu().state == "deferred"  # as a server starts: nothing has proven the menu closed
    await s.picture()
    text = await s.text("n3ds_touch", x=160, y=120)
    assert text.startswith("OK"), text
    packets = s.pressed()
    assert packets and packets[0] != build_packet([]), packets
    await s.picture()


async def test_one_press_in_the_listed_app(session):
    s = session("--running-title", LISTED)
    await s.picture()
    text = await s.text("n3ds_press", buttons=["RIGHT"])
    assert text.startswith("OK"), text
    assert set(s.pressed()) == {build_packet(["RIGHT"])}


async def test_a_menu_settled_before_the_keeper_came_is_asked_again(session, monkeypatch):
    """A person at the window settled the menu as closed; it was opened by hand since (ARM answers state 3, code -10)."""
    s = session("--running-title", LISTED)
    s.wiring.console.context.settle_menu("guard")
    real_decode = frames.decode_arm_reply
    monkeypatch.setattr(frames, "decode_arm_reply", lambda body: ((3, -10), *real_decode(body)[1:]))
    await s.picture()
    text = await s.text("n3ds_press", buttons=["RIGHT"])
    assert word(text) == "REFUSED menu_unproven", text
    assert s.pressed() == []


async def test_after_a_release_one_more_press_owes_a_picture(session):
    """Input the link itself switched on: a release switches it off, so the next press arms again and owes a picture."""
    s = session("--running-title", LISTED, hand=False)
    first = await s.text("n3ds_press", buttons=["RIGHT"])
    assert word(first) == "REFUSED health_due" and s.pressed() == [], first
    await s.picture()
    assert (await s.text("n3ds_press", buttons=["RIGHT"])).startswith("OK")
    released = await s.text("n3ds_release")
    assert released.startswith("OK"), released
    before = len(s.pressed())
    text = await s.text("n3ds_press", buttons=["LEFT"])
    assert word(text) == "REFUSED health_due", text
    assert len(s.pressed()) == before
    await s.picture()
    text = await s.text("n3ds_press", buttons=["LEFT"])
    assert text.startswith("OK"), text
    assert build_packet(["LEFT"]) in s.pressed()


async def test_input_in_an_app_the_policy_does_not_list_is_refused(session):
    s = session("--running-title", UNLISTED)
    await s.picture()
    text = await s.text("n3ds_press", buttons=["RIGHT"])
    assert word(text) == "REFUSED app_not_listed", text
    assert s.pressed() == []
    text = await s.text("n3ds_home")  # the way out stays
    assert text.startswith("OK"), text
    assert build_packet(["HOME"]) in s.pressed()


async def test_a_saved_one_way_screen_is_not_touched(session):
    s = session()
    save_one_way(await anyio.to_thread.run_sync(lower_screen))
    await s.picture()
    text = await s.text("n3ds_touch", x=160, y=120)
    assert word(text) == "REFUSED one_way_screen", text
    assert s.pressed() == []


async def test_the_menu_keys_are_refused(session):
    s = session()
    await s.picture()
    text = await s.text("n3ds_press", buttons=["L", "DOWN", "SELECT"])
    assert word(text) == "REFUSED menu_combo", text
    assert s.pressed() == []


async def test_a_keeper_that_dies_during_a_play_is_unknown_and_latches(session):
    s = session("--running-title", LISTED)
    await s.picture()
    said: list[str] = []
    async with anyio.create_task_group() as tg:

        async def press() -> None:
            said.append(await s.text("n3ds_sequence", steps=[{"buttons": ["RIGHT"], "ms": 100}, {"buttons": [], "ms": 100}] * 20))

        tg.start_soon(press)
        await anyio.to_thread.run_sync(s.first_press)  # the play is running: its packets are arriving
        assert not said, said
        await anyio.to_thread.run_sync(s.live.server.close)  # every connection drops, as when the process ends
    assert said[0].startswith("LATCH SET") and "UNKNOWN " in said[0], said
    assert read_latch(console_state_dir("n1")) is not None
    again = await s.text("n3ds_press", buttons=["RIGHT"])
    assert not again.startswith("OK"), again
