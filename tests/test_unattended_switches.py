"""The server obeys the unattended policy's switches (brief UN-U1b-1b; UNATTENDED-PLAN 6.1 rows G3, G5, G6, G7).

Each test names the change that must turn it red. Every id, path and address here is made up.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.fakes.guard import FakeGuard
from tests.link.conftest import fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m5_1 import ArmRig
from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.server_helpers import CALIBRATED, PRESS, Harness, build
from tests.test_gate_run_step import tag
from tests.test_tool_groups import wired
from tests.test_unattended_gate import keeper_guard
from tests.test_unattended_policy import FIXTURE, TITLE_ID, TODAY, edit
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.input.tools import play_budget
from threeds_mcp.link import client as link
from threeds_mcp.server import linkarm
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ArmOutcome, GateSession, ServerIdentity
from threeds_mcp.server.results import Reason, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.toolswitch import KEEP_S, LUMA_CONFIG, TOOL_SWITCH, SwitchBoard

pytestmark = pytest.mark.anyio
COMBO = "L+Down+Select"
SWITCHES = ("input", "screens", "files_own", "install_own", "sound", "stereo", "debugger_own", "wireless_off", "room_mic", "stimuli")
MANIFESTS = ("fake-app", "other-app")  # the policy lists only the first
ALL_ROWS = "".join(f'"{row}" = {{ date = 2027-01-10, build = 5004 }}\n' for rows in pol.REQUIRED_ROWS.values() for row in rows)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def policy(**off: bool) -> pol.Policy:
    """Every switch on, proven for ``n1`` only; ``name=False`` switches one off."""
    text = edit('"W-H1" = { date = 2027-01-10, build = 5004 }\n', ALL_ROWS)
    head, tail = text.split("[tools]", 1)
    lines = "".join(f"{name} = {'true' if off.get(name, True) else 'false'}\n" for name in SWITCHES)
    text = f"{head}[tools]\n{lines}[quiet_hours]{tail.split('[quiet_hours]', 1)[1]}"
    return pol.parse_policy(text, today=TODAY, draft=True)


class Loader:
    """``load`` of the board: counts the calls and may refuse as a policy file does."""

    def __init__(self, value: pol.Policy | pol.PolicyError) -> None:
        self.value, self.calls = value, 0

    def __call__(self) -> pol.Policy:
        self.calls += 1
        if isinstance(self.value, pol.PolicyError):
            raise self.value
        return self.value


@dataclass
class FakeArm:
    """The gate's link service: each console answer is a plain attribute, every read is counted."""

    setting: str | None = "own"
    config: str | None = f"[rosalina]\nrosalina_menu_combo = {COMBO}\n"
    arms: int = 0
    setting_reads: int = 0
    config_reads: int = 0

    async def arm_input(self, session: GateSession, *, strict: bool = False) -> ArmOutcome:
        self.arms += 1
        return ArmOutcome("none")

    async def delete_setting(self, session: GateSession) -> str | None:
        self.setting_reads += 1
        return self.setting

    async def menu_config(self, session: GateSession) -> str | None:
        self.config_reads += 1
        return self.config


@dataclass
class Bench:
    h: Harness
    load: Loader
    arm: FakeArm
    ran: list[str] = field(default_factory=list)  # the tool bodies that started

    async def text(self, tool: str, **arguments: object) -> str:
        return await self.h.text(tool, **arguments)

    def untouched(self) -> bool:
        return not self.ran and not self.h.rig.guard.plays and not (self.arm.arms or self.arm.setting_reads or self.arm.config_reads)


def bench(guard: FakeGuard | None = None, *, value: pol.Policy | pol.PolicyError | None = None, console_id: str = "n1") -> Bench:
    """The real gate with a board; the tools carry real names (that is what the table is read by) and bodies of our own."""
    write_console_config(ConsoleConfig("127.0.0.1", COMBO, tools=None))
    ran: list[str] = []
    specs: dict[str, ToolSpec] = {}

    def spec(name: str, body: object, **kw: object) -> None:
        specs[name] = ToolSpec(name, body, Kind.CONSOLE, f"test {name}", budget, **kw)

    def noted(name: str):
        async def body(session: GateSession, app: str = "", input: str = "") -> ToolResult:  # noqa: A002
            ran.append(name)
            return ok("ran")

        return body

    def pressing(name: str):
        async def body(session: GateSession) -> ToolResult:
            ran.append(name)
            outcome = await session.play(PRESS)
            return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)

        return body

    async def recipe_next(session: GateSession, child: str) -> ToolResult:
        step = await session._gate.run_step(session, specs[child], {}, tag=tag())  # noqa: SLF001 - as the recipe runner does
        return ok(f"step: {step.result.cls.name} {step.result.reason.value if step.result.reason else ''} {step.result.text}")

    budget = play_budget([100])
    for name in ("n3ds_screenshot", "n3ds_reboot", "n3ds_made_up", "n3ds_launch", "n3ds_audio_capture", "n3ds_title_install"):
        spec(name, noted(name))
    spec("n3ds_read", noted("n3ds_read"), needs_gdb=True)
    spec("n3ds_press", pressing("n3ds_press"))
    spec("n3ds_ir_health", pressing("n3ds_ir_health"))  # a ``screens`` tool that presses
    spec("n3ds_recipe_next", recipe_next)
    guard = guard or keeper_guard(refused={console_id: ""}, parks={})
    directory = state_dir() / console_id
    directory.mkdir(parents=True, exist_ok=True)
    rig = make_rig(loaded(directory, CALIBRATED), fence_allow_all=True)
    rig.console.guard = rig.guard = guard
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=list(specs.values()),
                              directory=directory, console_id=console_id)  # fmt: skip
    gate.bind_validator(registry.validate_args)  # what ``run_step`` needs; the wiring does it in the real server
    load, arm = Loader(value if value is not None else policy()), FakeArm()
    gate.switches = SwitchBoard(load, dict.fromkeys(MANIFESTS, TITLE_ID).get)
    gate.arm_link = arm
    gate.oneway = MagicMock(before_play=AsyncMock())  # every press passes
    return Bench(Harness(rig, registry, gate, registry.build_mcp()), load, arm, ran)


# ---- the table ------------------------------------------------------------------


def test_every_console_tool_of_the_built_server_is_in_the_table_and_nothing_else():
    """Red when an entry goes, or one names no tool."""
    built = {name for name, spec in wired()._specs.items() if spec.kind is Kind.CONSOLE}  # noqa: SLF001
    assert sorted(built - set(TOOL_SWITCH)) == [] and sorted(set(TOOL_SWITCH) - built) == []


def test_the_built_server_holds_a_board_that_reads_the_installed_policy():
    """Red when the wiring hands no board to the gate."""
    from tests.test_tool_groups import IDENT, no_neutral  # noqa: PLC0415
    from threeds_mcp.server import app  # noqa: PLC0415
    from threeds_mcp.server.wiring import build_wiring  # noqa: PLC0415

    write_console_config(ConsoleConfig("127.0.0.1", COMBO, tools=None))
    wiring = build_wiring(neutral=no_neutral)
    _, gate = app.assemble_wiring(wiring, identity=IDENT)
    assert gate.switches is wiring.switches and isinstance(gate.switches, SwitchBoard)


# ---- G5: a switch, a person, no policy, unknown ----------------------------------

EXPIRED = pol.PolicyError("expired", "expires: that day has passed")


@pytest.mark.parametrize(
    ("tool", "value", "reason", "said"),
    [
        ("n3ds_screenshot", policy(screens=False), "switched_off", "screens"),
        ("n3ds_reboot", None, "needs_human", "n3ds_reboot needs a person"),
        ("n3ds_screenshot", EXPIRED, "policy_refused", "expired: expires"),
        ("n3ds_made_up", None, "needs_human", "n3ds_made_up needs a person"),
    ],
    ids=["switched off", "a person", "no policy", "unknown tool"],
)
async def test_g5_the_policy_refuses_before_the_body(tool, value, reason, said):
    """Red when that branch of ``check`` returns None."""
    b = bench(value=value)
    reply = await b.text(tool)
    assert reply.startswith(f"REFUSED {reason}") and said in reply, reply
    assert b.untouched()


@pytest.mark.parametrize(
    ("tool", "value"),
    [("n3ds_screenshot", policy(screens=False)), ("n3ds_reboot", None), ("n3ds_screenshot", EXPIRED), ("n3ds_made_up", None)],
    ids=["switched off", "a person", "no policy", "unknown tool"],
)
async def test_g5b_under_a_window_the_policy_is_never_loaded(tool, value):
    """Red when the mode is not read."""
    b = bench(FakeGuard(), value=value)
    assert (await b.text(tool)).startswith("OK")
    assert b.ran == [tool] and b.load.calls == 0


async def test_a_window_press_reads_no_policy_and_no_combo():
    """Red when ``play`` asks in window mode."""
    b = bench(FakeGuard(), value=EXPIRED)
    assert (await b.text("n3ds_press")).startswith("OK")
    assert (b.load.calls, b.arm.config_reads, len(b.h.rig.guard.plays)) == (0, 0, 1)


async def test_g5c_a_screens_tool_cannot_press_with_input_off():
    """Red when the check sits after ``ensure_input_armed``."""
    b = bench(value=policy(input=False))
    reply = await b.text("n3ds_ir_health")
    assert reply.startswith("REFUSED switched_off") and "input" in reply, reply
    assert b.ran == ["n3ds_ir_health"] and (b.arm.arms, b.h.rig.guard.plays) == (0, [])


async def test_g5d_a_recipe_step_is_checked_too():
    """Red when only top-level calls are checked."""
    b = bench(value=policy(screens=False))
    reply = await b.text("n3ds_recipe_next", child="n3ds_screenshot")
    assert "step: REFUSED switched_off" in reply, reply
    assert b.ran == [] and b.load.calls == 3  # the free parent's table; the step's switches and its table


async def test_a_listed_tool_with_no_board_is_refused_under_a_keeper():
    """Red when a server with no board lets a listed tool run."""
    b = bench()
    b.h.gate.switches = None
    reply = await b.text("n3ds_screenshot")
    assert reply.startswith("REFUSED policy_refused") and "no switch table" in reply, reply
    assert b.untouched()


# ---- G6: the debugger ------------------------------------------------------------


@pytest.mark.parametrize(
    ("console_id", "off", "reason", "said"),
    [
        ("n1", {"debugger_own": False}, "switched_off", "debugger_own"),
        ("o3", {}, "not_proven_yet", ", ".join(pol.REQUIRED_ROWS["debugger_own"])),
        ("n1", {}, "", ""),
    ],
    ids=["off", "no proof for this console", "proven"],
)
async def test_g6_the_debugger_needs_its_switch_and_this_consoles_proof(console_id, off, reason, said):
    """Red when the switch or the proof's consoles are not read."""
    b = bench(value=policy(**off), console_id=console_id)
    checks: list[int] = []
    real = b.h.rig.gdb.check

    async def counted():
        checks.append(1)
        return await real()

    b.h.rig.gdb.check = counted
    reply = await b.text("n3ds_read")
    if reason:
        assert reply.startswith(f"REFUSED {reason}") and said in reply, reply
        assert b.ran == [] and checks == []  # the debugger's port is not even probed
    else:
        assert reply.startswith("OK") and b.ran == ["n3ds_read"] and checks == [1], reply


# ---- apps and the microphone ------------------------------------------------------


@pytest.mark.parametrize(("app", "goes"), [("fake-app", True), ("other-app", False)], ids=["listed", "accepted but unlisted"])
async def test_only_an_app_of_the_policy_is_opened(app, goes):
    """Red when the title check goes."""
    b = bench()
    reply = await b.text("n3ds_launch", app=app)
    if goes:
        assert reply.startswith("OK"), reply
    else:
        assert reply.startswith("REFUSED needs_human") and "this app is not in the policy" in reply and b.ran == [], reply


async def test_the_room_microphone_has_its_own_switch():
    """Red when only ``sound`` is read."""
    b = bench(value=policy(room_mic=False))
    reply = await b.text("n3ds_audio_capture", input="room")
    assert reply.startswith("REFUSED switched_off") and "room_mic" in reply and b.ran == [], reply


# ---- G3: the first setup ----------------------------------------------------------


async def test_g3_an_install_needs_the_delete_setting_own_and_own_is_kept():
    """Red when the read is skipped, or ``any`` is kept."""
    b = bench()
    b.arm.setting = "any"
    reply = await b.text("n3ds_title_install")
    assert reply.startswith("REFUSED first_setup_missing") and "files, install, delete own" in reply, reply
    assert b.ran == [] and b.arm.setting_reads == 1
    b.arm.setting = "own"
    for reads in (2, 2):
        assert (await b.text("n3ds_title_install")).startswith("OK") and b.arm.setting_reads == reads
    b.h.rig.clock.advance(KEEP_S + 1)
    b.arm.setting = "off"
    assert "is off" in await b.text("n3ds_title_install") and b.arm.setting_reads == 3


@pytest.mark.parametrize("linked", [True, False], ids=["the read fails", "no link at all"])
async def test_g3b_a_setting_that_cannot_be_read_is_not_own(linked):
    """Red when None reads as ``own``."""
    b = bench()
    b.arm.setting = None
    if not linked:
        b.h.gate.arm_link = None
    reply = await b.text("n3ds_title_install")
    assert reply.startswith("REFUSED first_setup_missing") and "cannot be read" in reply and b.ran == [], reply


# ---- G7: the console's own menu combo ---------------------------------------------


async def test_g7_the_same_combo_plays_and_is_read_once_in_ten_minutes():
    """Red when the read is skipped or nothing is kept, or names are compared as text."""
    b = bench()
    b.arm.config = "; rosalina_menu_combo = L+B\n[rosalina]\n  rosalina_menu_combo =  select+DOWN+l \r\n"
    for _ in range(2):
        assert (await b.text("n3ds_press")).startswith("OK")
    assert (b.arm.config_reads, len(b.h.rig.guard.plays)) == (1, 2)
    b.h.rig.clock.advance(KEEP_S + 1)
    assert (await b.text("n3ds_press")).startswith("OK") and b.arm.config_reads == 2


@pytest.mark.parametrize(
    ("config", "said"),
    [
        ("rosalina_menu_combo = L+Start+Select\n", "this console's menu combo is L+Start+Select: put it in console.toml"),
        (f"rosalina_menu_combo = {COMBO}\nrosalina_menu_combo = L+B\n", "this console's menu combo is L+B"),
        (None, f"{LUMA_CONFIG} could not be read"),
        ("[rosalina]\n", f"{LUMA_CONFIG} names none"),
        ("rosalina_menu_combo = L+Banana\n", "holds one that cannot be read"),
    ],
    ids=["another combo", "a second line differs", "the read fails", "no key", "an unknown name"],
)
async def test_g7_no_input_unless_the_console_is_known_to_hold_the_same_combo(config, said):
    """Red when the read is skipped, a failed read counts as equal, or a refusal is kept."""
    b = bench()
    b.arm.config = config
    reply = await b.text("n3ds_press")
    assert reply.startswith("REFUSED first_setup_missing") and said in reply, reply
    assert (b.arm.arms, b.h.rig.guard.plays) == (0, [])
    b.arm.config = f"rosalina_menu_combo = {COMBO}\n"
    assert (await b.text("n3ds_press")).startswith("OK") and b.arm.config_reads == 2


# ---- the two reads over the real link ----------------------------------------------


@pytest.mark.parametrize(("option", "word"), [("1", "own"), ("2", "any"), ("0", "off")])
async def test_the_delete_setting_is_read_from_the_consoles_status(fake, isolated_env, option, word):
    """Red when another STATUS field is read, or nothing is."""
    r = ArmRig(fake, isolated_env, "--titles", "--delete-setting", option)
    assert await _ask(r, "delete_setting") == repr(word)


async def test_a_menu_config_that_is_not_on_the_card_reads_as_nothing(fake, isolated_env):
    """Red when a failed read is handed on as text."""
    assert await _ask(ArmRig(fake, isolated_env), "menu_config") == repr(None)


async def test_the_menu_config_is_the_text_of_lumas_file(fake, isolated_env, monkeypatch):
    """Red when another path or cap is asked for, or the bytes are not decoded. The fake console lets no test write /luma, so the
    file command is a stub; the route and the call are the real ones."""
    asked: list[tuple[str, int]] = []
    text = f"[rosalina]\nrosalina_menu_combo = {COMBO}\n"

    class Card:
        def __init__(self, lk: object) -> None:
            pass

        def get(self, path: str, cap: int, budget_s: float | None = None) -> link.Settled:
            asked.append((path, cap))
            return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=text.encode())

    monkeypatch.setattr(linkarm, "FsOps", Card)
    assert await _ask(ArmRig(fake, isolated_env), "menu_config") == repr(text)
    assert asked == [("/luma/config.ini", 65536)]


async def _ask(r: ArmRig, what: str) -> str:
    """One read of the real ``ArmLink``, from inside a console call of the real gate."""
    seen: list[str] = []

    async def body(session: GateSession) -> ToolResult:
        seen.append(repr(await getattr(session._gate.arm_link, what)(session)))  # noqa: SLF001
        return ok("asked")

    name = f"n3ds_t_{what}_{len(r.h.registry.names())}"
    r.h.registry.add(ToolSpec(name, body, Kind.CONSOLE, "test ask", play_budget([100])))
    r.h.mcp = r.h.registry.build_mcp()
    reply = await r.text(name)
    assert reply.startswith("OK"), reply
    return seen[0]


# ---- a keeper that did not take us, with no words of its own -----------------------


class GoneAtHello(FakeGuard):
    async def hello(self, *, pid: int, name: str, code: str) -> bool:
        self.reachable = False  # it took the hello and died before the next status
        return True


@pytest.mark.parametrize(
    ("kind", "reason", "said"),
    [(FakeGuard, "policy_refused", "the guard did not admit this server"), (GoneAtHello, "guard_unreachable", "guard unreachable")],
    ids=["refused without a text", "gone at the hello"],
)
async def test_an_unbound_keeper_never_says_press_b(kind, reason, said):
    """Red when either branch of the keeper check goes, or falls through to the window's words."""
    guard = kind(mode="unattended", lease_s=None, bound=False, refused={"n1": ""}, parks={})
    guard.hello_binds = False
    b = bench(guard)
    reply = await b.text("n3ds_press")
    assert reply.startswith(f"REFUSED {reason}") and said in reply and "press b" not in reply.lower(), reply
    assert b.untouched()
