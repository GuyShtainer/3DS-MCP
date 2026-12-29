"""One-way screens: a look before each press outside an app (brief UN-U2d; UNATTENDED-PLAN 6.1 row W2).

Each test names the change that must turn it red. Every id, path and picture here is made up.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.guard import FakeGuard
from tests.link.conftest import fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m5_1 import ArmRig, sent_frames  # noqa: F401 - fixture
from tests.server_helpers import CALIBRATED, Harness
from tests.test_gate_run_step import tag
from tests.test_unattended_gate import keeper_guard
from tests.test_unattended_policy import FIXTURE, TITLE_ID, TODAY
from threeds_mcp.config import state_dir
from threeds_mcp.input.tools import play_budget
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.screens.image import Pixels, Region, downscale, encode_png
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.script import Step
from threeds_mcp.server import gate as gate_module
from threeds_mcp.server.app import assemble
from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher
from threeds_mcp.server.gate import ArmOutcome, GateSession, Look, MenuProof, ServerIdentity
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.together import together_spec
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.oneway import OneWay

pytestmark = pytest.mark.anyio
LISTED, UNLISTED = int(TITLE_ID, 16), 0x000400000F3DE701
TOUCH = [Step(ms=100, touch=(160, 120))]
PRESS_A = [Step(("A",), 100)]
TWO_A = [Step(("A",), 100), Step(ms=200), Step(("A",), 100)]
SWIPE = [Step(ms=17, touch=(x, 100)) for x in (20, 60, 100, 140, 180)]
HOME = [Step(("HOME",), 100)]
HOME_AND_A = [*HOME, Step(ms=200), Step(("A",), 100)]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def plain(shade: int, width: int = 320, height: int = 240) -> Pixels:
    return Pixels(width, height, bytes([shade]) * (width * height * 3))


def with_notice(base: Pixels) -> Pixels:
    """``base`` with a 40x40 notice: about 2 of mean difference over the whole screen."""
    rows = bytearray(base.rgb)
    for y in range(100, 140):
        rows[(y * base.width + 100) * 3 : (y * base.width + 140) * 3] = bytes([200]) * 120
    return Pixels(base.width, base.height, bytes(rows))


X = plain(40)
ONE_WAY = plain(160)


@dataclass
class FakeConsole:
    """What the console answers to a look, and the gate's link service around it."""

    title: int | None = 0
    lower: Pixels = X
    gone: bool = False  # the whole link call fails
    no_picture: bool = False  # what ``ArmLink.look`` gives for a torn shot
    looks: int = 0
    pictures: int = 0

    async def arm_input(self, session: GateSession, *, strict: bool = False) -> ArmOutcome:
        return ArmOutcome("none")

    async def prove_menu_closed(self, session: GateSession) -> MenuProof:
        return MenuProof("closed")

    async def look(self, session: GateSession, wants_picture):
        self.looks += 1
        if self.gone:
            return None
        if not wants_picture(self.title):
            return Look(self.title, None)
        self.pictures += 1
        return Look(self.title, None if self.no_picture else {"top": plain(10, 400), "bottom": self.lower})


@dataclass
class Bench:
    h: Harness
    console: FakeConsole
    oneway: OneWay
    saved: Path
    now: list[float]
    script: list[Step]
    shown_as: list[tuple[str, Pixels]]

    async def show(self) -> None:
        assert (await self.h.text("n3ds_screen")).startswith("OK")

    async def press(self, script: list[Step] = TOUCH) -> str:
        self.script[:] = script
        return await self.h.text("n3ds_t_script")

    @property
    def plays(self) -> int:
        return len(self.h.rig.guard.plays)


def bench(guard: FakeGuard | None = None, *, save: bool = True, load=None, console_id: str = "n1") -> Bench:
    """The real gate and a real ``OneWay``; the tools carry our bodies, the switch table lets everything pass."""
    script: list[Step] = []
    console, now = FakeConsole(), [1000.0]
    shown_as: list[tuple[str, Pixels]] = []  # what the screen tool returns instead of the lower screen
    specs: dict[str, ToolSpec] = {}

    async def t_script(session: GateSession) -> ToolResult:
        outcome = await session.play(script)
        return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)

    async def screen(session: GateSession) -> ToolResult:
        name, pixels = shown_as[0] if shown_as else ("bottom", console.lower)
        return ImageResult(ResultClass.OK, None, "shot", {}, None, ((name, encode_png(pixels)),))

    async def launch(session: GateSession) -> ToolResult:
        return ok("launched")

    async def recipe_next(session: GateSession, child: str) -> ToolResult:
        step = await session._gate.run_step(session, specs[child], {}, tag=tag())  # noqa: SLF001 - as the recipe runner does
        return ok(f"step: {step.result.cls.name} {step.result.reason.value if step.result.reason else ''} {step.result.text}")

    for name, body in (("n3ds_t_script", t_script), ("n3ds_screen", screen), ("n3ds_launch", launch), ("n3ds_recipe_next", recipe_next)):
        specs[name] = ToolSpec(name, body, Kind.CONSOLE, f"test {name}", play_budget([100]))
    directory = state_dir() if console_id == "n1" else state_dir() / "consoles" / console_id
    directory.mkdir(parents=True, exist_ok=True)
    saved = directory / "oneway"
    if save:
        TemplateStore(saved).save("update-notice", "bottom", Region(0, 0, 320, 240), ONE_WAY)
    rig = make_rig(loaded(directory, CALIBRATED), fence_allow_all=True)
    rig.console.guard = rig.guard = guard or keeper_guard()
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=list(specs.values()),
                              directory=directory, console_id=console_id)  # fmt: skip
    gate.bind_validator(registry.validate_args)
    passes = {"check.return_value": None, "check_switch.return_value": None}
    gate.switches = MagicMock(first_setup=AsyncMock(return_value=None), check_combo=AsyncMock(return_value=None), **passes)
    gate.arm_link = console
    policy = pol.parse_policy(FIXTURE, today=TODAY, draft=True)
    gate.oneway = OneWay(load or (lambda: policy), TemplateStore(saved), clock=lambda: now[0])
    return Bench(Harness(rig, registry, gate, registry.build_mcp()), console, gate.oneway, saved, now, script, shown_as)


def look_first(reply: str) -> bool:
    return reply.startswith("REFUSED look_first")


async def test_a_look_serves_one_press():
    """Red when the look is not used up."""
    b = bench()
    await b.show()
    assert (await b.press()).startswith("OK") and b.plays == 1
    assert look_first(await b.press()) and b.plays == 1


async def test_w2a_a_saved_one_way_screen_is_never_pressed():
    """Red when the comparison with the saved screens is skipped."""
    b = bench()
    b.console.lower = ONE_WAY
    await b.show()
    reply = await b.press()
    assert reply.startswith("REFUSED one_way_screen") and "update-notice" in reply and b.plays == 0, reply


async def test_w2b_a_screen_that_changed_is_shown_first():
    """Red when a mean over the whole screen is used, or the refusal's picture is not noted."""
    b = bench()
    await b.show()
    b.console.lower = with_notice(X)
    b.script[:] = TOUCH
    result = await b.h.call("n3ds_t_script")
    text = result.content[0].text
    assert look_first(text) and "worst block 160.0" in text and b.plays == 0, text
    assert [block.type for block in result.content].count("image") == 2
    assert (await b.press()).startswith("OK") and b.plays == 1


@pytest.mark.parametrize("how", ["gone", "no_picture"], ids=["the call fails", "no whole picture"])
async def test_w2c_no_picture_is_never_the_same_picture(how):
    """Red when a missing picture reads as "the same"."""
    b = bench()
    await b.show()
    setattr(b.console, how, True)
    reply = await b.press()
    assert look_first(reply) and "could not be read" in reply and b.plays == 0, reply


async def test_w2d_with_no_saved_screen_nothing_is_pressed_and_no_picture_taken():
    """Red when an empty store lets a press through."""
    b = bench(save=False)
    await b.show()
    reply = await b.press()
    assert reply.startswith("REFUSED first_setup_missing") and "OW-1" in reply, reply
    assert (b.plays, b.console.pictures) == (0, 0)


@pytest.mark.parametrize("damage", ["cut", "crop"])
async def test_w2d_a_damaged_saved_screen_is_named_never_skipped(damage):
    """Red when the damaged one is skipped."""
    b = bench()
    if damage == "cut":
        TemplateStore(b.saved).save("zz-format", "bottom", Region(0, 0, 320, 240), plain(90))
        png = b.saved / "zz-format.png"
        png.write_bytes(png.read_bytes()[:40])
    else:
        TemplateStore(b.saved).save("zz-format", "bottom", Region(0, 0, 40, 40), plain(90))
    await b.show()
    reply = await b.press()
    assert reply.startswith("REFUSED first_setup_missing") and "zz-format" in reply and b.plays == 0, reply


@pytest.mark.parametrize(
    ("script", "said"),
    [(TWO_A, "one touch or one A per call"), (SWIPE, ""), (HOME_AND_A, "HOME first")],
    ids=["two presses", "a swipe is one", "HOME then A"],
)
async def test_w2e_one_protected_hold_per_call(script, said):
    """Red when steps are counted instead of holds, or HOME is not seen."""
    b = bench()
    await b.show()
    reply = await b.press(script)
    if said:
        assert reply.startswith("REFUSED bad_argument") and said in reply and b.plays == 0, reply
    else:
        assert reply.startswith("OK") and b.plays == 1, reply


async def test_other_buttons_need_no_picture():
    """Red when every press takes a picture."""
    b = bench()
    assert (await b.press([Step(("DOWN",), 100), Step(ms=200), Step(("B",), 100)])).startswith("OK")
    assert (b.plays, b.console.looks, b.console.pictures) == (1, 1, 0)


# ---- apps the policy does not list ------------------------------------------------------------------------------------------------

DOWN = [Step(("DOWN",), 100)]
CIRCLE = [Step(ms=100, cpad=(1.0, 0.0))]
CSTICK = [Step(ms=100, cstick=(0.0, 1.0))]
HOLD_B = [Step(("B",), 2000), Step(("B",), 2000)]
HOME_AND_DOWN = [*HOME, Step(ms=200), *DOWN]
EVERY_INPUT = [TOUCH, SWIPE, PRESS_A, TWO_A, DOWN, CIRCLE, CSTICK, HOLD_B, HOME_AND_DOWN]
EVERY_NAME = ["touch", "swipe", "A", "two A", "d-pad", "circle", "c-stick", "hold", "HOME then d-pad"]


@pytest.mark.parametrize("script", EVERY_INPUT, ids=EVERY_NAME)
async def test_an_app_the_policy_does_not_list_gets_no_input(script):
    """Red when the list is not asked for that kind of input."""
    b = bench()
    b.console.title = UNLISTED
    await b.show()
    reply = await b.press(script)
    assert reply.startswith("REFUSED app_not_listed") and "only HOME is sent" in reply, reply
    assert (b.plays, b.console.pictures) == (0, 0) and f"{UNLISTED:016X}" not in reply.upper(), reply


@pytest.mark.parametrize("title", [LISTED, 0], ids=["a listed app", "the HOME menu"])
async def test_a_listed_app_and_home_get_input(title):
    """Red when the rule refuses a listed app, or HOME."""
    b = bench()
    b.console.title = title
    assert (await b.press(DOWN)).startswith("OK")
    await b.show()
    reply = await b.press()
    assert reply.startswith("OK") and b.plays == 2, reply


async def test_home_leaves_any_app_and_the_suspended_one_stays_walled():
    """The console keeps naming a suspended app. Red when HOME itself is refused, or when HOME lifts the rule."""
    b = bench()
    b.console.title = UNLISTED
    assert (await b.press(HOME)).startswith("OK") and (b.plays, b.console.looks) == (1, 0)
    b.now[0] += 7
    await b.show()
    for script in (TOUCH, DOWN):
        reply = await b.press(script)
        assert reply.startswith("REFUSED app_not_listed") and b.plays == 1, reply


@pytest.mark.parametrize("how", ["gone", "not said"])
async def test_a_title_that_cannot_be_read_refuses_nothing_new(how):
    """As before the rule: other buttons go out, and a touch needs its look. Red when unknown counts as unlisted."""
    b = bench()
    if how == "gone":
        b.console.gone = True
    else:
        b.console.title = None
    assert (await b.press(DOWN)).startswith("OK") and b.plays == 1
    reply = await b.press(TOUCH)
    assert look_first(reply) and b.plays == 1, reply


async def test_with_a_person_at_the_window_an_unlisted_app_gets_input():
    """Red when the rule reaches a window."""
    b = bench(FakeGuard())
    b.console.title = UNLISTED
    assert (await b.press(DOWN)).startswith("OK") and (await b.press(TOUCH)).startswith("OK")
    assert (b.plays, b.console.looks) == (2, 0)


async def test_with_no_readable_policy_other_buttons_stop_in_an_app():
    """Red when a list that cannot be read lets the press through."""

    def gone() -> pol.Policy:
        raise pol.PolicyError("expired", "expires: that day has passed")

    b = bench(load=gone)
    b.console.title = LISTED
    reply = await b.press(DOWN)
    assert reply.startswith("REFUSED policy_refused") and b.plays == 0, reply
    b.console.title = 0
    assert (await b.press(DOWN)).startswith("OK") and b.plays == 1


# ---- key combinations that are never sent ---------------------------------------------------------------------------------------

OTHER = 0x000400000F3DE702
COMBO = ("UP", "SELECT", "B")
EXACT = [Step(COMBO, 100)]
ONE_MORE = [Step((*COMBO, "L"), 100)]
TWO_STEPS = [Step(("UP", "SELECT"), 100), Step(("B",), 100)]
BY_CIRCLE = [Step(("SELECT", "B"), 100, cpad=(0.0, 1.0))]
B_ALONE = [Step(("B",), 100)]
APART = [Step(("UP", "SELECT"), 100), Step(ms=50), Step(("B",), 100)]
NEVER_TEXT = "holds UP+SELECT+B, which the policy says is never sent"


def guarded(title: int | None = LISTED, *, gone: bool = False) -> Bench:
    """A bench whose listed app never gets UP+SELECT+B; a second listed app has no such row."""
    with_row = pol.Title((f"{LISTED:016X}",), "", (), ("UP+SELECT+B",))
    plain_app = pol.Title((f"{OTHER:016X}",), "", ())
    b = bench(load=lambda: SimpleNamespace(titles={"app": with_row, "other": plain_app}))
    b.console.title, b.console.gone = title, gone
    return b


@pytest.mark.parametrize("script", [EXACT, ONE_MORE, TWO_STEPS, BY_CIRCLE], ids=["exact", "one key more", "over two steps", "circle"])
async def test_a_never_sent_combination_is_refused_whole(script):
    """Red when that way of holding the keys gets through."""
    b = guarded()
    reply = await b.press(script)
    assert reply.startswith("REFUSED never_keys") and NEVER_TEXT in reply and b.plays == 0, reply


@pytest.mark.parametrize("script", [B_ALONE, APART, DOWN], ids=["B alone", "let go first", "another key"])
async def test_part_of_a_combination_is_sent(script):
    """Red when a subset, or keys never down together, is refused."""
    b = guarded()
    reply = await b.press(script)
    assert reply.startswith("OK") and b.plays == 1, reply


@pytest.mark.parametrize("title", [OTHER, 0], ids=["another listed app", "the HOME menu"])
async def test_the_combination_belongs_to_its_own_app(title):
    """Red when one app's row reaches another app, or HOME."""
    b = guarded(title)
    assert (await b.press(EXACT)).startswith("OK") and b.plays == 1


@pytest.mark.parametrize("how", ["gone", "not said", "just after HOME", "just after a launch"])
async def test_with_a_title_that_cannot_be_trusted_every_apps_combinations_count(how):
    """Red when an unread or possibly old title lets the combination through."""
    b = guarded(None if how == "not said" else 0, gone=how == "gone")
    if how == "just after HOME":
        assert (await b.press(HOME)).startswith("OK")
    if how == "just after a launch":
        b.oneway.note_launch()
    plays = b.plays
    reply = await b.press(EXACT)
    assert reply.startswith("REFUSED never_keys") and NEVER_TEXT in reply and b.plays == plays, reply
    assert (await b.press(B_ALONE)).startswith("OK") and b.plays == plays + 1


async def test_a_combination_that_cannot_be_looked_up_is_not_sent():
    """Red when a policy that cannot be read lets keys through while the title is unknown."""

    def gone() -> pol.Policy:
        raise pol.PolicyError("expired", "expires: that day has passed")

    b = bench(load=gone)
    b.console.title = None
    reply = await b.press(EXACT)
    assert reply.startswith("REFUSED policy_refused") and b.plays == 0, reply


async def test_with_a_person_at_the_window_the_combination_is_sent():
    """Red when the rule reaches a window."""
    b = bench(FakeGuard(), load=lambda: SimpleNamespace(titles={"app": pol.Title((f"{LISTED:016X}",), "", (), ("UP+SELECT+B",))}))
    b.console.title = LISTED
    assert (await b.press(EXACT)).startswith("OK") and b.plays == 1


async def arrive(b: Bench) -> None:
    """This server sees the listed app arrive: a reading of 0 (refused, nothing shown yet), then the title."""
    assert look_first(await b.press())
    b.console.title = LISTED


async def test_w2f_a_listed_app_seen_to_arrive_is_pressed_with_no_picture():
    """Red when the rule for a listed app goes."""
    b = bench()
    await arrive(b)
    pictures = b.console.pictures
    for count in (1, 2):
        assert (await b.press(TWO_A)).startswith("OK") and b.plays == count
    assert b.console.pictures == pictures


async def test_the_same_app_behind_home_is_not_in_front():
    """Red when the title alone counts as in front."""
    b = bench()
    await arrive(b)
    assert (await b.press()).startswith("OK")
    assert (await b.press(HOME)).startswith("OK")
    b.now[0] += 7
    assert look_first(await b.press()) and b.plays == 2


async def test_a_title_read_soon_after_home_is_used_for_nothing():
    """Red when the 6 s are not kept."""
    b = bench()
    assert (await b.press(HOME)).startswith("OK")
    b.now[0] += 2
    assert look_first(await b.press())
    b.console.title, b.console.lower = LISTED, with_notice(X)
    b.now[0] += 5
    assert look_first(await b.press()) and b.plays == 1


@pytest.mark.parametrize("from_home", [False, True], ids=["first call", "right after HOME"])
@pytest.mark.parametrize(("title", "plays"), [(LISTED, True), (UNLISTED, False)], ids=["listed", "unlisted"])
async def test_an_app_this_server_launched_is_in_front(from_home, title, plays):
    """Red when the launch counts for any app, or does not end the wait after HOME."""
    b = bench()
    if from_home:
        assert (await b.press(HOME)).startswith("OK")
    assert (await b.h.text("n3ds_launch")).startswith("OK")
    b.console.title = title
    reply = await b.press()
    assert reply.startswith("OK" if plays else "REFUSED app_not_listed"), reply


async def test_a_launch_inside_a_step_counts_too():
    """Red when only the agent's own launch is noted."""
    b = bench()
    assert "step: OK" in await b.h.text("n3ds_recipe_next", child="n3ds_launch")
    b.console.title = LISTED
    assert (await b.press()).startswith("OK")


async def test_a_step_cannot_look():
    """Red when the tag is not read."""
    b = bench()
    await b.show()
    b.script[:] = PRESS_A
    reply = await b.h.text("n3ds_recipe_next", child="n3ds_t_script")
    assert "step: REFUSED look_first" in reply and "call of its own" in reply, reply
    assert (b.plays, b.console.pictures) == (0, 0)


@pytest.mark.parametrize(
    "shown",
    [("bottom", downscale(X, 2)), ("top", plain(40, 400)), None],
    ids=["a smaller copy", "the upper screen alone", "a group member's picture"],
)
async def test_what_does_not_count_as_a_look(shown):
    """Red when any image is noted."""
    b = bench()
    if shown is None:
        assert "step: OK" in await b.h.text("n3ds_recipe_next", child="n3ds_screen")
    else:
        b.shown_as.append(shown)
        await b.show()
    reply = await b.press()
    assert look_first(reply) and "was shown yet" in reply and b.plays == 0, reply


async def test_a_window_press_never_looks_and_forgets():
    """Red when the mode is not read."""
    b = bench(FakeGuard(), save=False)
    b.oneway.note_shown(X)
    assert (await b.press()).startswith("OK")
    assert (b.plays, b.console.looks, b.oneway._shown) == (1, 0, None)  # noqa: SLF001


async def test_an_unreadable_policy_refuses_before_any_look():
    """Red when the press goes on without the list of apps."""

    def gone() -> pol.Policy:
        raise pol.PolicyError("expired", "expires: that day has passed")

    b = bench(load=gone)
    reply = await b.press()
    assert reply.startswith("REFUSED policy_refused") and "expired" in reply, reply
    assert (b.plays, b.console.looks) == (0, 0)


@pytest.mark.parametrize(("tool", "goes"), [("n3ds_screen", False), ("n3ds_t_script", True)], ids=["a real tool", "a test tool"])
async def test_with_no_record_a_real_tool_may_not_press(tool, goes):
    """Red when a server with no ``OneWay`` lets a listed tool press."""
    b = bench()
    b.h.gate.oneway = None

    async def presses(session: GateSession) -> ToolResult:
        await session.play(PRESS_A)
        return ok("pressed")

    if tool == "n3ds_screen":
        b.h.registry._specs[tool] = ToolSpec(tool, presses, Kind.CONSOLE, "test", play_budget([100]))  # noqa: SLF001
        b.h.mcp = b.h.registry.build_mcp()
    b.script[:] = PRESS_A
    reply = await b.h.text(tool)
    assert reply.startswith("OK" if goes else "REFUSED policy_refused") and b.plays == int(goes), reply


@pytest.mark.parametrize("latch", ["update", "memory"])
async def test_a_keepers_latch_texts_name_the_persons_step(latch, monkeypatch):
    """Red when a keeper is told to press c in a guard window."""
    b = bench()
    if latch == "update":
        monkeypatch.setattr(gate_module, "module_update_latch", lambda _d: "a module update is open")
    else:
        b.h.gate.memory_latch = "lost"
    reply = await b.press()
    assert reply.startswith("REFUSED latch_set") or "LATCH SET" in reply, reply
    assert "person" in reply and "c in the guard" not in reply and b.plays == 0, reply


# ---- the real link ---------------------------------------------------------------


@pytest.mark.parametrize("case", ["wanted", "not wanted", "torn late", "torn header"])
async def test_the_look_over_the_link(fake, isolated_env, sent_frames, monkeypatch, case):
    """Red when the shot is always taken, the title is another field, or a torn picture is handed on."""
    r = ArmRig(fake, isolated_env, "--running-title", TITLE_ID)
    if case.startswith("torn"):
        real = link.LinkClient.shot_exact

        def torn(self, *args, **kwargs):
            got = real(self, *args, **kwargs)
            if case == "torn late":
                return dataclasses.replace(got, late_torn=True)
            return dataclasses.replace(got, headers={**got.headers, "bottom": MagicMock(torn=True)})

        monkeypatch.setattr(link.LinkClient, "shot_exact", torn)
    seen: list[tuple[int | None, Look | None]] = []

    async def body(session: GateSession) -> ToolResult:
        asked: list[int | None] = []
        got = await session._gate.arm_link.look(session, lambda title: asked.append(title) or case != "not wanted")  # noqa: SLF001
        seen.append((asked[0], got))
        return ok("looked")

    r.h.registry.add(ToolSpec("n3ds_t_look", body, Kind.CONSOLE, "test look", play_budget([100])))
    r.h.mcp = r.h.registry.build_mcp()
    assert (await r.text("n3ds_t_look")).startswith("OK")
    title, got = seen[0]
    assert title == got.title == LISTED
    assert (frames.T_SHOT in sent_frames) is (case != "not wanted")
    if case == "wanted":
        assert {name: (p.width, p.height) for name, p in got.pixels.items()} == {"top": (400, 240), "bottom": (320, 240)}
    else:
        assert got.pixels is None


def test_the_built_server_holds_a_record_of_the_one_way_screens():
    """Red when the wiring hands no ``OneWay`` to the gate."""
    from tests.test_tool_groups import IDENT, no_neutral  # noqa: PLC0415
    from threeds_mcp.config import ConsoleConfig, write_console_config  # noqa: PLC0415
    from threeds_mcp.server import app  # noqa: PLC0415
    from threeds_mcp.server.wiring import build_wiring  # noqa: PLC0415

    write_console_config(ConsoleConfig("127.0.0.1", "L+Down+Select", tools=None))
    wiring = build_wiring(neutral=no_neutral)
    _, gate = app.assemble_wiring(wiring, identity=IDENT)
    assert isinstance(gate.oneway, OneWay) and gate.oneway is wiring.oneway


@pytest.mark.parametrize(("files", "pressed"), [
    (("update notice.json", "update notice.png"), False),
    (("system-update.png",), False),
    ((".DS_Store", "._update-notice.json"), True),
], ids=["a name with a space", "a picture alone", "hidden files"])  # fmt: skip
async def test_a_stray_screen_file_stops_every_press(files, pressed):
    """Red when the strays are not asked for: a screen a person saved badly is then pressed like any other."""
    b = bench()
    for name in files:
        (b.saved / name).write_bytes(b"made up")
    for count in (1, 2):
        await b.show()
        reply = await b.press()
        if pressed:
            assert reply.startswith("OK") and b.plays == count, reply
        else:
            assert reply.startswith("REFUSED") and "cannot be used" in reply and b.plays == 0, reply


def one_block_off(base: Pixels, extra: int) -> Pixels:
    """``base`` with one whole block 12 brighter in every value, and its first value ``extra`` more than that."""
    rows = bytearray(base.rgb)
    for y in range(40, 60):
        start = (y * base.width + 40) * 3
        rows[start : start + 60] = bytes(value + 12 for value in rows[start : start + 60])
    rows[(40 * base.width + 40) * 3] += extra
    return Pixels(base.width, base.height, bytes(rows))


@pytest.mark.parametrize(("extra", "same"), [(-1, True), (1, False)], ids=["just under 12", "just over 12"])
async def test_the_shown_screen_is_the_same_screen_up_to_the_limit_in_its_worst_block(extra, same):
    """Red when the limit moves, or when a mean over the whole screen stands in for the worst block."""
    b = bench()
    await b.show()
    b.console.lower = one_block_off(X, extra)
    reply = await b.press()
    if same:
        assert reply.startswith("OK") and b.plays == 1, reply
    else:
        assert look_first(reply) and "changed since it was shown" in reply and b.plays == 0, reply


# ---- a person was at the window (a new hello) ---------------------------------------


def window_came_and_went(guard: FakeGuard) -> None:
    """The window took over and closed again, with no call in between: the keeper that returns knows no client."""
    guard.mode = "window"
    guard.mode, guard.bound = "unattended", False


async def test_a_window_that_came_and_went_ends_what_was_seen():
    """Red when a new hello does not make ``oneway`` forget."""
    b = bench()
    await arrive(b)
    assert (await b.press()).startswith("OK") and b.plays == 1
    window_came_and_went(b.h.rig.guard)
    b.console.lower = ONE_WAY
    reply = await b.press(TOUCH)
    assert reply.startswith("REFUSED one_way_screen") and b.plays == 1, reply


async def test_a_hello_made_for_one_console_ends_what_the_other_saw():
    """One guard, two consoles. Red when the forget stands at the hello: ``n1`` makes it, and ``o3`` still believes its app."""
    guard = keeper_guard(refused={"n1": "", "o3": ""})
    guard.parks["o3"] = dict(guard.parks["n1"])
    n1, o3 = bench(guard), bench(guard, console_id="o3")
    await arrive(o3)
    assert (await o3.press()).startswith("OK") and o3.plays == 1
    window_came_and_went(guard)
    await n1.show()
    assert guard.bound and guard.hello_count == 1
    o3.console.lower = ONE_WAY
    reply = await o3.press(TOUCH)
    assert reply.startswith("REFUSED one_way_screen") and o3.plays == 1, reply


async def test_a_look_after_the_window_serves_the_press():
    """Red when every call forgets: it throws away the picture the agent was just shown."""
    b = bench()
    await arrive(b)
    assert (await b.press()).startswith("OK")
    window_came_and_went(b.h.rig.guard)
    b.console.title = 0  # no app is proven in front: only the look can serve the press
    await b.show()
    reply = await b.press()
    assert reply.startswith("OK") and b.plays == 2, reply


# ---- n3ds_together: its screenshot is not a look ------------------------------------------------------------------------------------
async def joint_look_and_press(b: Bench) -> ToolResult:
    """One ``n3ds_together`` call, [screenshot, press A]: the agent gets the picture only in the reply, after the press."""

    async def n3ds_screenshot(session: GateSession, route: str = "link") -> ToolResult:
        return ImageResult(ResultClass.OK, None, "shot", {}, None, (("bottom", encode_png(b.console.lower)),))

    async def n3ds_press(session: GateSession, buttons: list[str]) -> ToolResult:
        outcome = await session.play([Step(tuple(buttons), 100)])
        return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)

    b.h.registry.add(ToolSpec("n3ds_screenshot", n3ds_screenshot, Kind.CONSOLE, "stand-in", play_budget([100])),
                     ToolSpec("n3ds_press", n3ds_press, Kind.CONSOLE, "stand-in", play_budget([100])))  # fmt: skip
    slot = ConsoleSlot("n1", SimpleNamespace(console=b.h.rig.console, routes=None), b.h.registry, b.h.gate)
    steps = [{"tool": "n3ds_screenshot"}, {"tool": "n3ds_press", "args": {"buttons": ["A"]}}]
    return await Dispatcher([slot]).call(together_spec(), {"plans": [{"console": "n1", "steps": steps}]}, None, "u-joint")


async def test_a_joint_screenshot_does_not_let_the_next_step_press():
    b = bench()
    got = await joint_look_and_press(b)
    assert b.plays == 0, got.text
    assert got.data["consoles"]["n1"]["results"][1]["reason"] == "look_first", got.text
    assert b.oneway._shown is None  # noqa: SLF001 - nor is it kept as a look for a later press


async def test_a_joint_press_inside_a_listed_app_plays():
    b = bench()
    await arrive(b)
    before = b.plays
    got = await joint_look_and_press(b)
    assert got.cls is ResultClass.OK and b.plays == before + 1, got.text
