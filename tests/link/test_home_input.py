"""mcp-337: presses and taps at the HOME menu. A ``tool`` input under a deferred Rosalina menu goes out only on the console's own
answer to an ARM of input. The real gate, the real context tracker (deferred, as at server start), the real ``ArmLink`` and link
client, over ``fakeconsole --arm``. Loopback addresses and throwaway keys only."""

from unittest.mock import AsyncMock

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.test_m5_1 import NO_ARM_CAPS, ArmRig, lose_reply, sent_frames  # noqa: F401 - fixtures
from tests.link.test_routing import CAPS_ALL, anyio_backend  # noqa: F401 - fixture
from tests.test_unattended_policy import TITLE_ID
from tests.test_unattended_switches import policy
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.input.tools import input_specs
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.server.gate import ArmOutcome
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.unattended.oneway import OneWay
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio


class Home:
    """The console at HOME: nothing has proven the Rosalina menu closed."""

    def __init__(self, fake, env, monkeypatch, *options: str, caps: int = CAPS_ALL) -> None:
        self.arm = ArmRig(fake, env, *options, caps=caps)  # its route table, runner and ARM counter
        self.screen = make_screen_rig(state_dir(), screens_kw={"menu_initial": "deferred"},
                                      extra_specs=input_specs(lambda: "L+Y"))  # fmt: skip
        self.gate = self.screen.harness.gate
        self.gate.arm_link = ArmLink(self.arm.runner)
        target = link.LinkTarget("127.0.0.1", bytes(range(32)), self.arm.fake.port)
        monkeypatch.setattr(link, "default_link_target", lambda: target)
        self.shown: list[tuple[str, str]] = []  # the menu state at the moment each script reached the guard
        real = self.screen.guard.play

        async def play(steps, **kw):
            menu = self.screen.screens.context.menu()
            self.shown.append((menu.state, menu.reason))
            return await real(steps, **kw)

        self.screen.guard.play = play  # type: ignore[method-assign]

    async def text(self, tool: str, **kw) -> str:
        return await self.screen.text(tool, **kw)

    def menu(self) -> str:
        return self.screen.screens.context.menu().state


@pytest.fixture
def home(fake, isolated_env, monkeypatch):
    return lambda *options, **kw: Home(fake, isolated_env, monkeypatch, *options, **kw)


@pytest.mark.parametrize("tool, args", [("n3ds_press", {"buttons": ["RIGHT"]}), ("n3ds_press", {"buttons": ["A"]}),
                                        ("n3ds_touch", {"x": 160, "y": 120}), ("n3ds_home", {})])  # fmt: skip
async def test_with_the_menu_closed_each_kind_of_input_goes_out(home, tool, args):
    r = home("--arm-hand", "1")  # input already on: ARM answers state 2
    text = await r.text(tool, **args)
    assert text.startswith("OK"), text
    assert r.shown == [("closed", "arm")] and r.arm.arms == [(1, False)] and r.menu() == "deferred"


async def test_every_play_asks_for_its_own_proof(home):
    r = home("--arm-hand", "1")
    for _ in range(2):
        assert (await r.text("n3ds_press", buttons=["RIGHT"])).startswith("OK")
    assert r.arm.arms == [(1, False), (1, False)] and len(r.shown) == 2


def open_the_menu(monkeypatch) -> None:
    """From now on the console's answer to ARM is the one of an open Rosalina menu: state 3, code -10."""
    real_decode = frames.decode_arm_reply
    monkeypatch.setattr(frames, "decode_arm_reply", lambda body: ((3, -10), *real_decode(body)[1:]))


@pytest.mark.parametrize("answer", ["reply", "error"])
async def test_with_the_menu_open_nothing_is_sent(home, monkeypatch, answer):
    """While the Rosalina menu is open the module answers ARM of input with a normal reply, state 3 and code -10, also when input is
    on; a BUSY error frame means the same to the player. The fake's ARM model does not look at its menu, so the answer is put in at
    the client."""
    r = home("--arm-hand", "1")
    original = link.LinkClient.call_s

    def busy(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if frame_type == frames.T_ARM:
            raise link.ConsoleError(int(frames.ErrorCode.BUSY), 0)
        return original(self, frame_type, *args, **kwargs)

    if answer == "error":
        monkeypatch.setattr(link.LinkClient, "call_s", busy)
    else:
        open_the_menu(monkeypatch)
    text = await r.text("n3ds_press", buttons=["A"])
    assert text.startswith("REFUSED menu_unproven") and "close the Rosalina menu" in text, text
    assert r.shown == [] and r.menu() == "deferred" and read_latch(state_dir()) is None


async def test_the_first_play_arms_then_a_link_picture_pays_the_health_check_and_the_press_goes(home):
    """The console flow: input off; the first press only arms; n3ds_screenshot over the link; the press goes out."""
    r = home()
    first = await r.text("n3ds_press", buttons=["RIGHT"])
    assert first.startswith("REFUSED health_due") and r.shown == [], first
    shot = await r.text("n3ds_screenshot", which="bottom", route="link")
    assert shot.startswith("OK") and r.gate.link.due == "", shot
    text = await r.text("n3ds_press", buttons=["RIGHT"])
    assert text.startswith("OK") and r.shown == [("closed", "arm")], text


async def test_a_proof_that_itself_started_input_owes_a_health_check_and_sends_nothing(home):
    """A recent STATUS reading says input is on, so the arming step sends nothing; it was stopped since, and the proof's ARM turns
    it on (the console answers state 1)."""
    r = home()

    async def reads_on(session, *, strict=False):
        return ArmOutcome("on")

    r.gate.arm_link.arm_input = reads_on  # type: ignore[method-assign]
    text = await r.text("n3ds_press", buttons=["RIGHT"])
    assert text.startswith("REFUSED health_due") and r.arm.arms == [(1, False)], text
    assert r.shown == [] and r.menu() == "deferred" and r.gate.link.due


async def test_a_lost_reply_settled_from_status_is_no_proof(home, lose_reply):
    r = home("--arm-hand", "1")
    lose_reply(frames.T_ARM)
    text = await r.text("n3ds_press", buttons=["A"])
    assert text.startswith("REFUSED menu_unproven") and "STATUS settled it" in text, text
    assert r.shown == [] and r.menu() == "deferred" and read_latch(state_dir()) is None


async def test_an_arm_that_cannot_be_proven_at_all_latches(home, lose_reply):
    r = home("--arm-byte-input", "255")
    lose_reply(frames.T_ARM)
    text = await r.text("n3ds_press", buttons=["A"])
    assert "UNKNOWN link_unsettled" in text and text.startswith("LATCH SET") and r.shown == [], text


async def test_a_console_without_arm_is_refused_as_before(home, sent_frames):
    r = home(caps=NO_ARM_CAPS)
    text = await r.text("n3ds_press", buttons=["A"])
    assert text.startswith("REFUSED menu_unproven") and "cannot ARM" in text, text
    assert r.shown == [] and frames.T_ARM not in sent_frames


async def test_the_menu_combo_stays_refused_and_asks_no_proof(home):
    r = home("--arm-hand", "1")
    text = await r.text("n3ds_press", buttons=["L", "DOWN", "SELECT"])
    assert text.startswith("REFUSED menu_combo") and r.arm.arms == [] and r.shown == [], text


def keeper(r: Home, monkeypatch) -> Home:
    """Nobody at the guard: the guard says it is a keeper that serves ``n1``. The switch table and the one-way rule are the
    real ones over one loaded policy (every switch on and proven). The card's settings file is given at the client: the fake
    console's card holds none."""
    guard = r.screen.guard
    guard.mode, guard.lease_s, guard.refused, guard.parks = "unattended", None, {"n1": ""}, {"n1": {"parked": False}}
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    monkeypatch.setattr(ArmLink, "menu_config", AsyncMock(return_value="rosalina_menu_combo = L+Y\n"))
    loaded_policy = policy()
    r.gate.switches = SwitchBoard(lambda: loaded_policy, {"fake-app": TITLE_ID}.get)
    r.gate.oneway = OneWay(lambda: loaded_policy, TemplateStore(state_dir() / "oneway"))
    return r


def word(text: str) -> str:
    """The class and the reason word of a reply, exactly: "REFUSED menu_unproven"."""
    return " ".join(text.split()[:2]).rstrip(":")


async def test_with_nobody_at_the_guard_the_consoles_own_proof_lets_one_press_out(home, monkeypatch):
    """Red when a keeper's play asks for no proof, and when the proof is kept for a second play."""
    r = keeper(home("--arm-hand", "1"), monkeypatch)
    text = await r.text("n3ds_press", buttons=["RIGHT"])
    assert text.startswith("OK"), text
    assert r.shown == [("closed", "arm")] and r.arm.arms == [(1, False)] and r.menu() == "deferred"
    open_the_menu(monkeypatch)
    again = await r.text("n3ds_press", buttons=["RIGHT"])
    assert word(again) == "REFUSED menu_unproven" and len(r.shown) == 1, again


async def test_with_nobody_at_the_guard_an_open_menu_still_refuses(home, monkeypatch):
    """Red when an answer that is not "closed" lets a keeper's play out."""
    r = keeper(home("--arm-hand", "1"), monkeypatch)
    open_the_menu(monkeypatch)
    text = await r.text("n3ds_press", buttons=["RIGHT"])
    assert word(text) == "REFUSED menu_unproven" and "close the Rosalina menu" in text, text
    assert r.arm.arms == [(1, False)] and r.shown == [] and r.menu() == "deferred" and read_latch(state_dir()) is None


async def test_with_nobody_at_the_guard_a_proof_of_unknown_outcome_latches(home, monkeypatch, lose_reply):
    """Red when an ARM that cannot be proven is taken for a proof, or for a plain refusal."""
    r = keeper(home("--arm-byte-input", "255"), monkeypatch)
    lose_reply(frames.T_ARM)
    text = await r.text("n3ds_press", buttons=["RIGHT"])
    assert text.startswith("LATCH SET") and "UNKNOWN link_unsettled" in text, text
    assert r.shown == [] and len(r.screen.guard.latch_calls) == 1, r.screen.guard.latch_calls
