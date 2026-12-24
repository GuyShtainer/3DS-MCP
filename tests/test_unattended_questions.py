"""UN-U2b (mcp-354): with nobody at the guard window a question is a plain refusal, and the room microphone, the second screen
and tones follow the policy's switch and quiet hours instead of a flag. Fake guard, fake runners, fake clock: no console."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from tests.fakes.guard import FakeGuard
from tests.fakes.screens import make_screen_rig
from tests.recipe_rf_support import MINI
from tests.server_helpers import state_dir
from tests.test_audio_capture import CABLE, Runner as AudioRunner, sine
from tests.test_manifests_accept import make as make_manifests
from tests.test_recipe_runner import FakeExec
from tests.test_recipe_runner_ask import ASK, FIN_CLOSE, Rig as AskRig
from tests.test_sitting_consent import rig as consent_rig
from tests.test_stimuli import Console, Runner as PlayRunner, Ticker, which_of
from tests.test_unattended_policy import TITLE_ID
from tests.test_unattended_switches import FakeArm
from threeds_mcp.files.grants import build_grant_tools
from threeds_mcp.manifests.tools import build_manifest_tools
from threeds_mcp.run import RunStore
from threeds_mcp.screens import audio, consent
from threeds_mcp.screens.audio import build_audio_tools
from threeds_mcp.screens.stimuli import build_stimuli_tools
from threeds_mcp.server import answers
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.results import Reason, Refused, ResultClass, ok, refused
from threeds_mcp.unattended.policy import PolicyError, parse_policy
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio
MODES = ("window", "unattended")
TODAY = dt.date(2026, 12, 23)

POLICY_TOML = """
enabled = true
expires = 2027-03-01
consoles = "every-paired"
projects = ["/tmp/fake-project"]
notify_command = []
[titles."fake-app"]
title_ids = ["000400000F3DE7E0"]
save_folder = "sdmc:/3ds/fake-app"
scan_ok = ["service cfg:s", "service ptm:sysm"]
[tools]
input = true
screens = true
files_own = true
install_own = true
sound = true
stereo = true
debugger_own = false
wireless_off = false
room_mic = false
stimuli = false
[quiet_hours]
start = "23:00"
end = "08:00"
[network]
private_only = true
gateway_salt = ""
gateway_hash = ""
[latch]
mode = "recover"
max_recoveries_per_day = 6
reboot_open_app = false
[proofs]
consoles = ["n1"]
[proofs.rows]
"""


def policy_with(**on: bool):
    """The example policy of UN-U0a, with the named switches on; a draft, so the two router lines may stay empty."""
    text = POLICY_TOML
    for switch in on:
        text = text.replace(f"{switch} = false", f"{switch} = true")
    return lambda: parse_policy(text, today=TODAY, draft=True)


def at(hour: int, minute: int, second: int = 0):
    return lambda: dt.datetime.combine(TODAY, dt.time(hour, minute, second))


class KeeperGuard(FakeGuard):
    """A guard in unattended mode: every question is answered "unattended" (nobody was asked)."""

    def __init__(self) -> None:
        super().__init__(mode="unattended", lease_s=None, refused={"n1": ""}, parks={})

    async def confirm(self, question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
        self.log.append("confirm")
        self.confirms.append((question, tool))
        return ConfirmResult(False, "unattended")


def guard_for(mode: str) -> FakeGuard:
    return KeeperGuard() if mode == "unattended" else FakeGuard()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def call(fn, *args, **kw):
    return anyio.run(lambda: fn(*args, **kw))


# ---- the two helpers ----------------------------------------------------------------------------------------------------------
class OnlyConfirm:
    async def confirm(self, question: str, tool: str) -> ConfirmResult:
        return ConfirmResult(True)


def test_who_is_at_the_window():
    guards = [None, OnlyConfirm(), FakeGuard(reachable=False, mode="unattended"), FakeGuard(), KeeperGuard(), FakeGuard(mode="something-else")]
    assert [call(answers.under_keeper, g) for g in guards] == [False, False, False, False, True, True]
    assert answers.is_unattended(ConfirmResult(False, "unattended")) and not answers.is_unattended(ConfirmResult(True))
    assert not answers.is_unattended(ConfirmResult(False, "no"))


# ---- C5: a question nobody can answer -------------------------------------------------------------------------------------------
async def screen_rig(isolated_env, mode):
    rig = make_screen_rig(state_dir(), flags=("gdb_attach", "home_navigation"))
    rig.harness.gate.switches = SwitchBoard(policy_with(), {"fake-app": TITLE_ID}.get)  # the real server's switch table
    rig.harness.gate.arm_link = FakeArm()
    return rig


def switch_to(guard, mode: str) -> None:
    guard.mode = mode
    if mode == "unattended":
        guard.lease_s, guard.refused, guard.parks = None, {"n1": ""}, {}

        async def confirm(question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
            guard.log.append("confirm")
            guard.confirms.append((question, tool))
            return ConfirmResult(False, "unattended")

        guard.confirm = confirm


@pytest.mark.parametrize("mode", MODES)
async def test_c5a_asking_home_needs_a_human(isolated_env, mode):
    rig = await screen_rig(isolated_env, mode)
    switch_to(rig.guard, mode)
    text = await rig.text("n3ds_context", name="home")
    if mode == "window":
        assert text.startswith("OK") and rig.screens.context.current().name == "home", text
    else:
        assert text.startswith("REFUSED needs_human") and "nobody is at the guard window" in text, text
        assert getattr(rig.screens.context.current(), "name", None) != "home"


@pytest.mark.parametrize("mode", MODES)
async def test_c5b_the_screenshot_macro_is_not_used_unattended(isolated_env, mode):
    rig = await screen_rig(isolated_env, mode)
    switch_to(rig.guard, mode)
    text = await rig.text("n3ds_screenshot")  # no context was set: a window keeps today's context refusal
    if mode == "window":
        assert text.startswith("REFUSED") and "needs_human" not in text, text
    else:
        assert text.startswith("REFUSED needs_human") and "n3ds_screen takes the picture through the link" in text, text
    assert rig.guard.plays == [] and rig.guard.confirms == []


@pytest.mark.parametrize("mode", MODES)
async def test_c5b_the_a_probe_is_not_used_unattended(isolated_env, mode):
    rig = await screen_rig(isolated_env, mode)
    switch_to(rig.guard, mode)
    with pytest.raises(Refused) as raised:  # the service itself: the gate refuses a test-only tool name under a keeper
        await rig.screens.a_probe(SimpleNamespace(spec=SimpleNamespace(name="n3ds_ir_health")))
    assert (raised.value.reason is Reason.NEEDS_HUMAN) is (mode == "unattended"), str(raised.value)
    assert rig.guard.plays == [] and rig.guard.confirms == []


@pytest.mark.parametrize("mode", MODES)
def test_c5c_the_sitting_consent_needs_a_human(tmp_path, mode):
    spec, console, _, state = consent_rig(tmp_path, guard_for(mode))
    res = call(spec.fn, what="stimuli")
    flag = state / consent.STIMULI_FLAG
    if mode == "window":
        assert res.cls is ResultClass.OK and flag.exists(), res.text
    else:
        assert res.reason is Reason.NEEDS_HUMAN and res.cls is ResultClass.REFUSED and not flag.exists(), res.text


# ---- T12 and C6: the policy decides tones, the second screen and the room mic -----------------------------------------------------
def stimuli_rig(tmp_path: Path, mode: str, *, policy, now=at(12, 0), flag=False):
    run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    run.start("sit")
    state = tmp_path / "state"
    console = Console(run, 2)
    console.guard = guard_for(mode)
    if flag:
        consent.write_flag(state, consent.STIMULI_FLAG, Path(str(run.current().folder)).name)
    runner = PlayRunner()
    specs = {s.name: s for s in build_stimuli_tools(console, runner=runner, which=which_of(), directory=lambda: state, sources=lambda: (),
                                                    clock=lambda: 1_700_000_000.0, monotonic=Ticker(), policy=policy, now=now)}
    return specs, runner


def tone(specs, **kw):
    return call(specs["n3ds_play_sound"].fn, tone_hz=440, **kw)


@pytest.mark.parametrize("mode", MODES)
def test_t12a_tones_follow_the_policy_switch(tmp_path, mode):
    specs, runner = stimuli_rig(tmp_path, mode, policy=policy_with(stimuli=True))
    res = tone(specs)
    if mode == "window":
        assert res.reason is Reason.BAD_ARGUMENT and "say yes first" in res.text and runner.calls == [], res.text  # no flag written
    else:
        assert res.cls is ResultClass.OK and len(runner.calls) == 1, res.text


@pytest.mark.parametrize("mode", MODES)
def test_t12a_the_switch_off_is_refused(tmp_path, mode):
    specs, runner = stimuli_rig(tmp_path, mode, policy=policy_with(), flag=True)
    res = tone(specs)
    if mode == "window":
        assert res.cls is ResultClass.OK, res.text  # the flag decides at a window, the policy is not read
    else:
        assert res.reason is Reason.SWITCHED_OFF and "stimuli" in res.text and runner.calls == [], res.text


def test_t12a_the_picture_tool_follows_the_policy_too(tmp_path):
    specs, _ = stimuli_rig(tmp_path, "unattended", policy=policy_with())
    res = call(specs["n3ds_show_picture"].fn, qr_text="x")
    assert res.reason is Reason.SWITCHED_OFF, res.text


def audio_rig(tmp_path: Path, mode: str, *, policy, now=at(12, 0)):
    runner = AudioRunner(sine(), listing=CABLE)
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None), guard=guard_for(mode), console_id="n1")
    spec = build_audio_tools(console, runner=runner, platform="darwin", directory=lambda: tmp_path, policy=policy, now=now)[0]
    return spec, runner


@pytest.fixture
def cable(monkeypatch):
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, "USB Audio Device")
    monkeypatch.setattr(audio, "subprocess", SimpleNamespace(DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError))


@pytest.mark.parametrize("mode", MODES)
def test_t12b_the_room_mic_follows_the_policy_switch(tmp_path, cable, mode):
    spec, runner = audio_rig(tmp_path, mode, policy=policy_with(room_mic=True))
    res = call(spec.fn, SimpleNamespace(), input="room", seconds=2)
    if mode == "window":
        assert res.reason is Reason.ROOM_MIC_NOT_ALLOWED and runner.commands == [], res.text
    else:
        assert res.cls is ResultClass.OK and res.data["room_sound"] is True, res.text


def test_t12b_the_room_mic_switch_off_is_refused(tmp_path, cable):
    spec, runner = audio_rig(tmp_path, "unattended", policy=policy_with(stimuli=True))
    res = call(spec.fn, SimpleNamespace(), input="room", seconds=2)
    assert res.reason is Reason.SWITCHED_OFF and "room_mic" in res.text and runner.commands == [], res.text


@pytest.mark.parametrize("start, seconds, quiet", [((22, 58, 0), 10, False), ((23, 0, 0), 10, True), ((22, 59, 30), 60, True)])
def test_c6_quiet_hours_count_the_start_and_the_end(tmp_path, start, seconds, quiet):
    specs, runner = stimuli_rig(tmp_path, "unattended", policy=policy_with(stimuli=True), now=at(*start))
    res = tone(specs, seconds=seconds)
    if quiet:
        assert res.reason is Reason.QUIET_HOURS and "23:00 to 08:00" in res.text and runner.calls == [], res.text
    else:
        assert res.cls is ResultClass.OK and len(runner.calls) == 1, res.text


def test_pol_an_unusable_policy_is_policy_refused(tmp_path):
    def expired():
        raise PolicyError("expired", "the policy expired")

    specs, runner = stimuli_rig(tmp_path, "unattended", policy=expired, flag=True)
    res = tone(specs)
    assert res.reason is Reason.POLICY_REFUSED and "expired" in res.text and runner.calls == [], res.text


# ---- T13: a recipe never asks ---------------------------------------------------------------------------------------------------
class KeptParent:
    """The ask rig's parent whose lease read says who is at the window."""

    def __init__(self, inner, unattended: bool) -> None:
        self.inner, self.unattended = inner, unattended

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def recheck(self, required=None):
        res = await self.inner.recheck(required)
        res.unattended = self.unattended
        return res


def ask_rig(text: str, mode: str, *, catch: str = "none", ex: FakeExec | None = None, **kw):
    rig = AskRig(text, catch=catch, ex=ex, **kw)
    rig.parent = KeptParent(rig.parent, mode == "unattended")
    return rig


ASK_LINK = ASK + "drops_link = true\n"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("text, catch", [(ASK, "none"), (ASK_LINK, "running")])
async def test_t13a_ask_human_is_needs_human_before_anything(text, catch, mode):
    preflight = FakeExec(n3ds_preflight=lambda: ok("preflight", boot_count=7))
    rig = ask_rig(text + FIN_CLOSE, mode, catch=catch, ex=preflight)
    await rig.drive()
    record = rig.rec()
    if mode == "window":
        assert rig.asked and record.reason is not Reason.NEEDS_HUMAN
    else:
        assert (record.cls, record.reason) == (ResultClass.REFUSED, Reason.NEEDS_HUMAN) and not record.sent_state
        assert rig.asked == [] and rig.run.verdict()[0] != "PASS"
        first_close = next(i for i, c in enumerate(rig.ex.calls) if c[0] == "n3ds_kill")
        assert all(c[0] != "n3ds_catch_end" for c in rig.ex.calls[:first_close])
        assert "n3ds_preflight" not in rig.ex.tools


async def test_t13b_an_unattended_answer_after_a_changeover_is_needs_human():
    rig = ask_rig(ASK + FIN_CLOSE, "window")

    async def ask(question: str, timeout: float) -> tuple[bool, str]:
        return False, "unattended"

    rig.run._ask = ask
    await rig.drive()
    assert rig.rec().reason is Reason.NEEDS_HUMAN


@pytest.mark.parametrize("mode", MODES)
async def test_t13c_the_close_by_hand_question_is_not_asked(mode):
    ex = FakeExec(n3ds_kill=lambda: refused(Reason.CLOSE_FROM_HOME, "still listed"))
    rig = ask_rig(FIN_CLOSE.replace("[[finally]]", "[[step]]") + FIN_CLOSE, mode, ex=ex, yes=False)
    await rig.drive()
    record = rig.rec("close")
    assert record.reason is Reason.CLOSE_FROM_HOME and "n3ds_kill" in rig.ex.tools
    if mode == "window":
        assert len(rig.asked) == 1
    else:
        assert rig.asked == [] and "nobody is at the guard window" in record.text


# ---- C4: a manifest accept --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", MODES)
def test_c4_a_manifest_accept_needs_a_human_and_is_not_spent(tmp_path, mode):
    registry = make_manifests(tmp_path)
    spec = build_manifest_tools(registry)[0]
    session = SimpleNamespace(console=SimpleNamespace(guard=guard_for(mode)))
    first = call(spec.fn, session, name="myapp")
    if mode == "window":
        assert first.cls is ResultClass.OK, first.text
        return
    second = call(spec.fn, session, name="myapp")
    for res in (first, second):
        assert res.reason is Reason.NEEDS_HUMAN and "ask again" not in res.text, res.text
    session.console.guard = FakeGuard()  # a person later says yes at the window
    later = call(spec.fn, session, name="myapp")
    assert later.cls is ResultClass.OK, later.text


# ---- C8: a folder grant ---------------------------------------------------------------------------------------------------------
class Reached(Exception):
    pass


class LinkSpy:
    def __init__(self) -> None:
        self.calls = 0

    async def decide(self, *args, **kw):
        self.calls += 1
        raise Reached

    def __getattr__(self, name):
        raise Reached


@pytest.mark.parametrize("mode", MODES)
def test_c8_a_grant_needs_a_human_and_a_revoke_does_not(mode):
    link = LinkSpy()
    specs = {s.name: s for s in build_grant_tools(link, SimpleNamespace(), SimpleNamespace())}
    session = SimpleNamespace(console=SimpleNamespace(guard=guard_for(mode)))
    if mode == "unattended":
        res = call(specs["n3ds_grant_folder"].fn, session, folders=["sdmc:/myfolder"], user_words="let me write there")
        assert res.reason is Reason.NEEDS_HUMAN and link.calls == 0, res.text
    else:
        with pytest.raises(Reached):
            call(specs["n3ds_grant_folder"].fn, session, folders=["sdmc:/myfolder"], user_words="let me write there")
    with pytest.raises(Reached):
        call(specs["n3ds_grant_revoke"].fn, session, folder="sdmc:/myfolder", user_words="take it back")
