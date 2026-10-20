"""Lane B1: the five integration tests of PLAN 8.0, on the fake console with a scripted FBI screen fake.

The FBI screen fake is local to this file (lane B2's ``FbiFake`` replaces it later). It models only what these tests
need: which FBI screen is up, and which keys reach FBI (those sent while the Rosalina menu is closed and the combo
is not held). The driver functions below play the part of lane B2's step machine, using the Screens API only.
"""

import pytest

from tests.fakes.screens import MenuConsole, make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.context import (
    FBI_CONTEXTS,
    FBI_INSTALL_PROMPT,
    FBI_LAUNCH_PROMPT,
    FBI_MAIN_0,
    FBI_MAIN_6,
    FBI_MAIN_11,
    FBI_RECEIVE_URLS,
    FBI_REMOTE_INSTALL_0,
    FBI_TITLE_ACTION,
    FBI_TITLES,
    UNKNOWN,
    is_context_name,
)
from threeds_mcp.screens.macro import Capture, MacroOutcome
from threeds_mcp.script import Step
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

INERT = frozenset({"L", "Y"})
OUT: dict = {}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FbiWorld(MenuConsole):
    """The Rosalina model plus a scripted FBI: the screen name, and where each key leads."""

    NEXT = {  # (screen, key) -> screen
        (FBI_REMOTE_INSTALL_0, "A"): FBI_RECEIVE_URLS,
        (FBI_MAIN_11, "A"): FBI_REMOTE_INSTALL_0,
        (FBI_INSTALL_PROMPT, "A"): "installing",
        (FBI_MAIN_6, "A"): FBI_TITLES,
        (FBI_TITLES, "A"): FBI_TITLE_ACTION,
        (FBI_TITLE_ACTION, "A"): FBI_LAUNCH_PROMPT,
        (FBI_LAUNCH_PROMPT, "A"): "launching",
    }

    def __init__(self, *args, **kw) -> None:
        super().__init__(*args, **kw)
        self.screen = FBI_MAIN_0
        self.fbi_keys: list[tuple[str, ...]] = []
        self.ups = self.downs = 0
        self.combo_misses = 0  # combos that Rosalina does not see: the macro's A then reaches FBI

    def input(self, buttons, start: float, end: float) -> None:
        pressed = frozenset(buttons)
        if self.state == "closed":
            combo = self.combo <= pressed and end - start >= self.COMBO_POLL_S
            if combo and self.combo_misses == 0:
                super().input(buttons, start, end)
                return
            if combo:
                self.combo_misses -= 1
                return
            if pressed:
                self._to_fbi(pressed)
            return
        super().input(buttons, start, end)

    def _to_fbi(self, pressed) -> None:
        self.fbi_keys.append(tuple(sorted(pressed)))
        if "UP" in pressed:
            self.ups += 1
            if self.screen == FBI_MAIN_0 and self.ups == 2:
                self.screen = FBI_MAIN_11
        if "DOWN" in pressed:
            self.downs += 1
            if self.screen == FBI_MAIN_0 and self.downs == 6:
                self.screen = FBI_MAIN_6
        if "A" in pressed:
            self.screen = self.NEXT.get((self.screen, "A"), self.screen)

    def push(self) -> None:
        """The server's URL push: FBI shows the install prompt."""
        self.screen = FBI_INSTALL_PROMPT


# ---- test tools: the pieces of lane B2's step machine, over the Screens API ------------------------------------------
async def n3ds_t_blind(session, keys: str = "UP,UP"):
    """The blind moves from fbi_main_0 (menu closed required)."""
    session.console.context.require_closed()  # type: ignore[attr-defined]
    await session.play([Step((k,), 120) if i % 2 == 0 else Step((), 150) for i, k in enumerate(sum(([k, ""] for k in keys.split(",")), []))])
    return ok("moved")


async def n3ds_t_shot(session, mode: str = "raise"):
    result = await session.console.screens.capture(session, [Capture("top")], on_missed=mode)  # type: ignore[attr-defined]
    OUT["shot"] = result
    return ok(f"shot {result.outcome.value}")


async def n3ds_t_probe(session):
    result = await session.console.screens.a_probe(session)  # type: ignore[attr-defined]
    return ok(f"probe bmp={result.bmp}")


async def n3ds_t_ask(session):
    return ok("yes" if await session.console.screens.confirm_menu_closed(session, tool="n3ds_t_ask") else "no")  # type: ignore[attr-defined]


async def n3ds_t_tail_b(session):
    session.console.context.arm_tail()  # type: ignore[attr-defined]
    await session.play([Step(("B",), 100)], origin="macro")
    return ok("b")


def tool(name, fn, budget=15.0):
    return ToolSpec(name, fn, Kind.CONSOLE, "", ToolBudget.of(budget))


EXTRA = [
    tool("n3ds_t_blind", n3ds_t_blind), tool("n3ds_t_shot", n3ds_t_shot), tool("n3ds_t_probe", n3ds_t_probe),
    tool("n3ds_t_ask", n3ds_t_ask, 70.0), tool("n3ds_t_tail_b", n3ds_t_tail_b),
]  # fmt: skip


class Driver:
    def __init__(self, rig) -> None:
        self.rig, self.tracker, self.world = rig, rig.screens.context, rig.world

    async def start(self) -> None:
        """Server start, FBI in front at its main menu: the guard question settles the menu (the only confirm)."""
        assert (await self.rig.text("n3ds_context", name="test_app")).startswith("OK")
        for _ in range(3):  # three counted test-app shots narrow the name window
            assert (await self.rig.text("n3ds_screenshot")).startswith("OK")
        self.tracker.note_process_change("app:fbi", True, launched_here=True)
        self.tracker.defer("start")  # a fresh process under an unproven menu
        self.tracker.set(FBI_MAIN_0, "confirm")
        assert (await self.rig.text("n3ds_t_ask")) .startswith("OK: yes")
        assert self.tracker.settle_menu("guard")
        self.confirms_after_start = len(self.rig.guard.confirms)

    async def blind(self, keys: str, expect: str) -> None:
        assert (await self.rig.text("n3ds_t_blind", keys=keys)).startswith("OK")
        self.tracker.expect(expect)

    async def shoot(self, context: str) -> None:
        """A shot of ``context`` and the template match against the scripted screen."""
        text = await self.rig.text("n3ds_t_shot")
        assert text.startswith("OK"), text
        self.tracker.note_template(context, f"tpl_{context}", self.world.screen == context)

    async def press_a(self, next_context: str) -> str:
        text = await self.rig.text("n3ds_t_probe")
        if text.startswith("OK") and is_context_name(next_context):  # "installing"/"launching" are not contexts
            self.tracker.expect(next_context)
        return text


async def make_driver(isolated_env, **world):
    rig = make_screen_rig(
        state_dir(), extra_specs=EXTRA, world_cls=FbiWorld,
        screens_kw={"shot_contexts": lambda: FBI_CONTEXTS, "inert_keys": lambda: INERT},
        **world,
    )  # fmt: skip
    driver = Driver(rig)
    await driver.start()
    return driver


# ---- 1. section 4.2's install path ---------------------------------------------------------------------------------------
async def test_install_path_has_no_guard_confirm_after_the_start_and_ends_closed(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("UP,UP", FBI_MAIN_11)
    await d.shoot(FBI_MAIN_11)
    assert d.tracker.menu().state == "deferred" and d.world.screen == FBI_MAIN_11
    assert (await d.press_a(FBI_REMOTE_INSTALL_0)).startswith("OK")  # A-probe: no BMP
    assert d.world.screen == FBI_REMOTE_INSTALL_0
    await d.shoot(FBI_REMOTE_INSTALL_0)
    assert (await d.press_a(FBI_RECEIVE_URLS)).startswith("OK")
    await d.shoot(FBI_RECEIVE_URLS)  # S2: A is inert here, no A is sent
    d.world.push()
    d.tracker.expect(FBI_INSTALL_PROMPT)
    await d.shoot(FBI_INSTALL_PROMPT)
    assert (await d.press_a("installing")).startswith("OK")  # Yes
    assert d.world.screen == "installing"
    assert d.tracker.menu().state == "deferred"  # nothing settled yet: only E-get does
    assert d.tracker.settle_menu("get") is True  # the GET for this call's token arrived
    assert d.tracker.menu().state == "closed"
    assert len(d.rig.guard.confirms) == d.confirms_after_start  # zero guard confirms after the initial question
    assert d.rig.guard.latch_calls == []
    assert d.world.state == "closed"


async def test_install_path_every_shot_was_a_template_match(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("UP,UP", FBI_MAIN_11)
    await d.shoot(FBI_MAIN_11)
    mark = d.tracker.last_template()
    assert mark.matched and mark.context == FBI_MAIN_11


async def test_install_path_the_blind_moves_need_a_proven_closed_menu(isolated_env):
    d = await make_driver(isolated_env)
    d.tracker.defer("shot")
    text = await d.rig.text("n3ds_t_blind", keys="UP,UP")
    assert text.startswith("REFUSED menu_unproven") and d.world.fbi_keys == []


# ---- 2. route F ------------------------------------------------------------------------------------------------------------
async def test_route_f_happy_path_ends_closed_by_e_launch(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("DOWN,DOWN,DOWN,DOWN,DOWN,DOWN", FBI_MAIN_6)
    assert d.world.screen == FBI_MAIN_6
    await d.shoot(FBI_MAIN_6)
    assert (await d.press_a(FBI_TITLES)).startswith("OK")
    await d.shoot(FBI_TITLES)
    assert (await d.press_a(FBI_TITLE_ACTION)).startswith("OK")  # F2's A
    assert d.world.screen == FBI_TITLE_ACTION
    assert (await d.press_a(FBI_LAUNCH_PROMPT)).startswith("OK")  # (b'): the title action is never shot
    assert d.world.screen == FBI_LAUNCH_PROMPT
    await d.shoot(FBI_LAUNCH_PROMPT)
    assert (await d.press_a("launching")).startswith("OK")  # Yes
    assert d.world.screen == "launching"
    assert d.tracker.settle_menu("launch") is True and d.tracker.menu().state == "closed"
    assert len(d.rig.guard.confirms) == d.confirms_after_start


async def test_route_f_the_a_in_title_action_is_the_only_unshot_a(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("DOWN,DOWN,DOWN,DOWN,DOWN,DOWN", FBI_MAIN_6)
    await d.shoot(FBI_MAIN_6)
    await d.press_a(FBI_TITLES)
    d.tracker.expect(FBI_TITLE_ACTION)  # skipping F2's template: no (b') A is allowed
    assert (await d.rig.text("n3ds_t_probe")).startswith("REFUSED menu_unproven")


# ---- 3. an open menu injected after S1' --------------------------------------------------------------------------------------
async def test_an_open_menu_after_s1_prime_is_found_by_the_a_probe_and_latches(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("UP,UP", FBI_MAIN_11)
    await d.shoot(FBI_MAIN_11)
    d.world.state = "main"  # the menu is open (a physical press, a lost B)
    d.world.pauses.append([d.rig.clock.mono(), None])
    plays = len(d.rig.guard.plays)
    text = await d.rig.text("n3ds_t_probe")
    assert text.startswith("LATCH SET") and "menu_unproven" in text, text
    assert len(d.rig.guard.plays) == plays + 2  # the A, then the B tail; nothing else
    assert d.world.screen == FBI_MAIN_11  # FBI never got the A
    assert d.tracker.menu().state == "deferred" and d.tracker.menu().reason == "latch"
    assert d.tracker.current().name == UNKNOWN
    assert d.rig.guard.latch_calls
    assert d.world.state == "closed"


# ---- 4. route F's second A refused after an intervening input ----------------------------------------------------------------
async def test_route_f_second_a_is_refused_after_an_intervening_input(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("DOWN,DOWN,DOWN,DOWN,DOWN,DOWN", FBI_MAIN_6)
    await d.shoot(FBI_MAIN_6)
    await d.press_a(FBI_TITLES)
    await d.shoot(FBI_TITLES)
    assert (await d.press_a(FBI_TITLE_ACTION)).startswith("OK")
    assert (await d.rig.text("n3ds_t_tail_b")).startswith("OK")  # an intervening input (a B from the macro's side)
    d.tracker.expect(FBI_TITLE_ACTION)
    keys = len(d.world.fbi_keys)
    text = await d.rig.text("n3ds_t_probe")
    assert text.startswith("REFUSED menu_unproven"), text
    assert len(d.world.fbi_keys) == keys and d.rig.guard.latch_calls == []


# ---- 5. S3 MISSED --------------------------------------------------------------------------------------------------------------
async def test_s3_missed_is_returned_the_context_is_unknown_and_the_menu_deferred(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("UP,UP", FBI_MAIN_11)
    await d.shoot(FBI_MAIN_11)
    await d.press_a(FBI_REMOTE_INSTALL_0)
    await d.shoot(FBI_REMOTE_INSTALL_0)
    await d.press_a(FBI_RECEIVE_URLS)
    await d.shoot(FBI_RECEIVE_URLS)
    d.world.push()
    d.tracker.expect(FBI_INSTALL_PROMPT)
    d.world.combo_misses = 1  # the combo is not seen: the macro's A goes to FBI (it may answer Yes)
    d.world.visible = lambda path: None  # type: ignore[method-assign]  # and no BMP appears
    text = await d.rig.text("n3ds_t_shot", mode="return")
    assert text.startswith("OK: shot missed"), text
    assert OUT["shot"].outcome is MacroOutcome.MISSED
    assert d.world.screen == "installing"  # FBI took the A: the install may have started
    assert d.tracker.current().name == UNKNOWN
    assert d.tracker.menu().state == "deferred" and d.tracker.menu().reason == "missed"
    assert d.rig.guard.latch_calls == []  # the tool decides: the install tool keeps the server open, then ends UNKNOWN
    assert d.tracker.settle_menu("get") is False


async def test_s3_missed_raises_without_on_missed_return(isolated_env):
    d = await make_driver(isolated_env)
    await d.blind("UP,UP", FBI_MAIN_11)
    d.world.visible = lambda path: None  # type: ignore[method-assign]
    text = await d.rig.text("n3ds_t_shot", mode="raise")
    assert text.startswith("LATCH SET") and d.rig.guard.latch_calls
    assert d.tracker.menu().state == "deferred" and d.tracker.menu().reason == "latch"


async def test_a_lost_combo_before_the_probe_is_not_a_bmp_and_the_a_reaches_fbi(isolated_env):
    """The reverse of test 3: with the menu closed the lone A of the probe goes to FBI and no BMP appears."""
    d = await make_driver(isolated_env)
    await d.blind("UP,UP", FBI_MAIN_11)
    await d.shoot(FBI_MAIN_11)
    assert (await d.press_a(FBI_REMOTE_INSTALL_0)).startswith("OK")
    assert d.world.fbi_keys[-1] == ("A",) and d.tracker.settle_menu("close") is True


async def test_reason_menu_unproven_is_a_member_of_reason():
    assert Reason.MENU_UNPROVEN.value == "menu_unproven"
