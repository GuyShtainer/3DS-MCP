"""Every app tool asks the policy, under a keeper (brief UN-FB2; UN-REVIEW-B B-3, B-7, B-12, B-13).

Each test names the change that must turn it red. Every id, path and address here is made up.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.server_helpers import CALIBRATED, Harness
from tests.test_tool_groups import wired
from tests.test_unattended_gate import keeper_guard
from tests.test_unattended_policy import TITLE_ID
from tests.test_unattended_switches import MANIFESTS, FakeArm, Loader, policy
from threeds_mcp.config import state_dir
from threeds_mcp.input.tools import play_budget
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import GateSession, ServerIdentity
from threeds_mcp.server.results import Reason, ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.toolswitch import APP_TOOLS, SwitchBoard

pytestmark = pytest.mark.anyio
PROBES_THAT_WRITE = ("n3ds_probe_record", "n3ds_probe_record_get", "n3ds_probe_ring")
# Written out, not read from ``APP_TOOLS``: a name taken out of the set must leave its row behind.
EVERY_APP_TOOL = (
    "n3ds_launch", "n3ds_restart", "n3ds_home_and_back", "n3ds_hold", "n3ds_catch_attach", "n3ds_audio_capture",
    "n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log", "n3ds_probe_frame", "n3ds_probe_mem", "n3ds_probe_hush",
    "n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", *PROBES_THAT_WRITE,
)  # fmt: skip
# Tools with an ``app`` argument that do not ask for a listed app, each with its reason.
_DEBUGGER = "behind debugger_own at gate check 7; whether it also asks for a listed app is decided later"
NOT_APP_TOOLS = {f"n3ds_{name}": _DEBUGGER for name in (
    "kill break continue step_over_break watchpoint var regs read peek threads backtrace memmap hang_check catch_end "
    "catch_log clock_refresh wait_for_global wait_value").split()}  # fmt: skip
NOT_APP_TOOLS |= {f"n3ds_{name}": "under a keeper always a person" for name in ("3dsx_run", "mod_run", "plugin_run", "reset_to")}
NOT_APP_TOOLS |= {
    "n3ds_explore": "opens its app only by launch and catch steps, and each of those asks",
    "n3ds_save_copy": "opens nothing: it reads the app's save files under files_own",
    "n3ds_title_install": "the install policy itself compares the app and the CIA's title id with the policy's",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Bench:
    """The real gate and a real ``SwitchBoard``; the one tool carries a real name and a body of our own."""

    def __init__(self, tool: str, board: SwitchBoard) -> None:
        self.tool, self.ran = tool, []

        async def body(session: GateSession, app: str = "") -> ToolResult:
            self.ran.append(app)
            return ok("ran")

        spec = ToolSpec(tool, body, Kind.CONSOLE, f"test {tool}", play_budget([100]))
        directory = state_dir() / "n1"
        directory.mkdir(parents=True, exist_ok=True)
        rig = make_rig(loaded(directory, CALIBRATED), fence_allow_all=True)
        rig.console.guard = rig.guard = keeper_guard()
        registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=[spec],
                                  directory=directory, console_id="n1")  # fmt: skip
        gate.switches, self.arm = board, FakeArm()
        gate.arm_link = self.arm
        self.harness = Harness(rig, registry, gate, registry.build_mcp())

    async def text(self, app: str) -> str:
        return await self.harness.text(self.tool, app=app)

    def untouched(self) -> bool:
        return not (self.ran or self.harness.rig.guard.plays or self.arm.arms or self.arm.setting_reads or self.arm.config_reads)


def board(value: pol.Policy | None = None, title_ids: dict[str, str] | None = None) -> SwitchBoard:
    """A board over the example policy, which lists ``fake-app`` only; by default both app files hold its title id."""
    ids = dict.fromkeys(MANIFESTS, TITLE_ID) if title_ids is None else title_ids
    return SwitchBoard(Loader(value or policy()), ids.get)


@pytest.mark.parametrize("tool", EVERY_APP_TOOL)
async def test_an_app_the_policy_does_not_list_is_refused(isolated_env, tool):
    """Red when that name is taken out of ``APP_TOOLS``."""
    bench = Bench(tool, board())
    reply = await bench.text("other-app")
    assert reply.startswith("REFUSED needs_human") and "not in the policy" in reply, reply
    assert bench.untouched()


def test_no_tool_that_takes_an_app_is_forgotten(isolated_env):
    """Red when a probe tool is left out of ``APP_TOOLS``, or a new tool with ``app`` is in neither list."""
    specs = wired()._specs  # noqa: SLF001
    takes_app = {name for name, spec in specs.items() if "app" in inspect.signature(spec.fn).parameters and spec.kind is Kind.CONSOLE}
    probes = {name for name in takes_app if name.startswith("n3ds_probe_")}
    assert probes and probes <= APP_TOOLS, sorted(probes - APP_TOOLS)
    assert sorted(takes_app - APP_TOOLS - set(NOT_APP_TOOLS)) == []
    assert sorted(set(EVERY_APP_TOOL) ^ APP_TOOLS) == []


@pytest.mark.parametrize("tool", PROBES_THAT_WRITE)
async def test_a_probe_tool_that_writes_to_the_card_needs_files_own(isolated_env, tool):
    """Red when the tool stays ``covered``."""
    bench = Bench(tool, board(policy(files_own=False)))
    reply = await bench.text("fake-app")
    assert reply.startswith("REFUSED switched_off") and "files_own" in reply, reply
    assert bench.untouched()


OTHER_ID = "000400000F3DE701"
NOT_THE_LISTED = "the accepted app file of this name is not the title the policy lists"


@pytest.mark.parametrize(
    ("title_ids", "said"),
    [
        ({"fake-app": TITLE_ID}, None),
        ({"fake-app": TITLE_ID.lower()}, None),
        ({"fake-app": OTHER_ID}, NOT_THE_LISTED),
        ({"fake-app": ""}, NOT_THE_LISTED),
        ({}, "no accepted app file of this name on this console"),
    ],
    ids=["the listed id", "in lower case", "another id", "no title id", "no accepted app file"],
)
async def test_an_app_file_must_hold_a_title_id_the_policy_lists(isolated_env, title_ids, said):
    """Red when the compare is dropped, or an app file without a title id (or none at all) passes."""
    bench = Bench("n3ds_launch", board(title_ids=title_ids))
    reply = await bench.text("fake-app")
    if said is None:
        assert reply.startswith("OK") and bench.ran == ["fake-app"], reply
        return
    assert reply.startswith("REFUSED needs_human") and said in reply, reply
    assert TITLE_ID not in reply and OTHER_ID not in reply and bench.untouched()


def test_the_built_server_reads_the_title_id_from_the_accepted_app_file(isolated_env, monkeypatch):
    """Red when the wiring hands the board anything but the app file's own title id."""
    from tests.test_tool_groups import IDENT, no_neutral  # noqa: PLC0415
    from threeds_mcp.config import ConsoleConfig, write_console_config  # noqa: PLC0415
    from threeds_mcp.manifests.registry import ManifestRegistry  # noqa: PLC0415
    from threeds_mcp.server import app  # noqa: PLC0415
    from threeds_mcp.server.wiring import build_wiring  # noqa: PLC0415

    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    wiring = build_wiring(neutral=no_neutral)
    app.assemble_wiring(wiring, identity=IDENT)
    accepted = {"fake-app": SimpleNamespace(title_id=OTHER_ID)}
    monkeypatch.setattr(ManifestRegistry, "get", lambda self, name: accepted.get(name))
    read = wiring.switches._title_id_of  # noqa: SLF001 - the seam itself: a policy file would have to be installed
    assert read("fake-app") == OTHER_ID and read("no-such-app") is None
    assert wiring.oneway.keep_copy is not None  # red when an app opened from HOME gets no copy (full control)


async def test_a_second_console_keeps_both_grant_logs_of_its_own(isolated_env, monkeypatch):
    """Red when the homebrew tools or the run tools are given a bare ``GrantLog()``."""
    from tests.test_kit_wiring import KIT_MANIFEST, Manifests, build  # noqa: PLC0415
    from tests.test_tool_groups import IDENT, no_neutral  # noqa: PLC0415
    from threeds_mcp.config import ConsoleConfig, config_dir, console_config_dir, using_console, write_console_config  # noqa: PLC0415
    from threeds_mcp.files.grants import LOG_NAME  # noqa: PLC0415
    from threeds_mcp.server import app, wiring  # noqa: PLC0415

    kit = build(Manifests(KIT_MANIFEST), frozenset({"a" * 64}), monkeypatch)
    monkeypatch.setattr(wiring, "_kit_client", lambda *a, **kw: kit)
    seen: dict[str, object] = {}
    real_hb, real_kit = wiring.build_hb_tools, wiring.build_kit_tools
    monkeypatch.setattr(wiring, "build_hb_tools", lambda *a, **kw: seen.update(hb=kw.get("log")) or real_hb(*a, **kw))
    monkeypatch.setattr(wiring, "build_kit_tools", lambda client, deps=None: seen.update(run=deps) or real_kit(client, deps))
    with using_console("o3"):
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    app.assemble_wiring(wiring.build_wiring(neutral=no_neutral, console_id="o3"), identity=IDENT)
    deps = seen["run"]
    assert deps.console_id == "o3"  # type: ignore[attr-defined]
    seen["hb"].append("grant", "/3ds/by-homebrew", "yes", "OK")  # type: ignore[union-attr]
    deps.log.append("grant", "/3ds/by-run", "yes", "OK")  # type: ignore[attr-defined]
    text = (console_config_dir("o3") / LOG_NAME).read_text()
    assert "/3ds/by-homebrew" in text and "/3ds/by-run" in text
    assert not (config_dir() / LOG_NAME).exists()


def test_the_built_server_tells_the_sound_and_picture_tools_which_console_it_drives(isolated_env, monkeypatch):
    """Red when the wiring leaves either builder on the default id."""
    from tests.test_tool_groups import IDENT, no_neutral  # noqa: PLC0415
    from threeds_mcp.config import ConsoleConfig, using_console, write_console_config  # noqa: PLC0415
    from threeds_mcp.server import app, wiring  # noqa: PLC0415

    seen: dict[str, str] = {}
    for name in ("build_audio_tools", "build_stimuli_tools"):
        real = getattr(wiring, name)
        monkeypatch.setattr(wiring, name, lambda *a, _name=name, _real=real, **kw: seen.update({_name: kw.get("console_id")}) or _real(*a, **kw))
    with using_console("o3"):
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    app.assemble_wiring(wiring.build_wiring(neutral=no_neutral, console_id="o3"), identity=IDENT)
    assert seen == {"build_audio_tools": "o3", "build_stimuli_tools": "o3"}


def test_sound_picture_and_room_microphone_on_a_second_console_ask_about_it(tmp_path, monkeypatch):
    """Red when one of them asks the policy, or names its lock, with the default ``n1``."""
    from dataclasses import replace  # noqa: PLC0415

    from tests.test_audio_capture import CABLE, Runner as AudioRunner, sine  # noqa: PLC0415
    from tests.test_stimuli import Console, Runner as PlayRunner, Ticker, which_of  # noqa: PLC0415
    from tests.test_unattended_questions import at, call, guard_for, policy_with  # noqa: PLC0415
    from tests.fakes.clock import FakeClock  # noqa: PLC0415
    from threeds_mcp.run import RunStore  # noqa: PLC0415
    from threeds_mcp.screens import audio, consent, stimuli  # noqa: PLC0415

    base = policy_with(stimuli=True, room_mic=True)()
    only_o3 = replace(base, proofs=replace(base.proofs, consoles=("o3",)))
    asked: list[str] = []
    locked: list[str] = []
    real_allows, real_capture, real_stimulus = consent.allows, audio.capture_locks, stimuli.stimulus_lock
    monkeypatch.setattr(consent, "allows", lambda rules, cid, switch: asked.append(cid) or real_allows(rules, cid, switch))
    monkeypatch.setattr(audio, "capture_locks", lambda folder, cid="n1", **kw: locked.append(cid) or real_capture(folder, cid, **kw))
    monkeypatch.setattr(stimuli, "stimulus_lock", lambda folder, tool, cid="n1": locked.append(cid) or real_stimulus(folder, tool, cid))
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, "USB Audio Device")
    monkeypatch.setattr(audio, "subprocess", SimpleNamespace(DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError))
    run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    run.start("sit")
    console = Console(run, 2)
    del console.console_id  # the real console object has none
    console.guard = guard_for("unattended")
    shown = {s.name: s for s in stimuli.build_stimuli_tools(
        console, runner=PlayRunner(), which=which_of(), directory=lambda: tmp_path / "state", sources=lambda: (),
        clock=lambda: 1_700_000_000.0, monotonic=Ticker(), policy=lambda: only_o3, now=at(12, 0), console_id="o3")}  # fmt: skip
    heard = audio.build_audio_tools(console, runner=AudioRunner(sine(), listing=CABLE), platform="darwin",
                                    directory=lambda: tmp_path, policy=lambda: only_o3, now=at(12, 0), console_id="o3")[0]  # fmt: skip
    results = [call(shown["n3ds_play_sound"].fn, tone_hz=440), call(shown["n3ds_show_picture"].fn, qr_text="x"),
               call(heard.fn, SimpleNamespace(), input="room", seconds=2)]  # fmt: skip
    assert [r.reason for r in (results[0], results[2])] == [None, None], [r.text for r in results]
    assert results[1].reason not in (Reason.SWITCHED_OFF, Reason.POLICY_REFUSED), results[1].text
    assert asked == ["o3"] * 3 and locked == ["o3"] * 3
