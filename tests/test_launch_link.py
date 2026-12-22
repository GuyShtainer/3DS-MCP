"""LF-4: the host launch route through the link: ``LaunchArming.launch`` on APP_LAUNCH, the hooks ``install/link_launch.py`` builds, the
rule that the route is off without the ``link_launch_app`` flag and for a title that is not an application."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.fakes.gdb import StubProcess
from tests.next_app_support import TITLE, next_app_rig
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.client import AppStart
from threeds_mcp.gdb.tools import LinkHooks
from threeds_mcp.install.link_launch import CLOSE_FROM_HOME_TEXT, build_link_hooks
from threeds_mcp.link import frames
from threeds_mcp.link import client as link
from threeds_mcp.server.results import MODULE_CLOSE_OFF_TEXT, Failed, Reason, Refused, Unknown

pytestmark = pytest.mark.anyio


class Man:
    name, process_name, title_id = "testapp", "0MCPTEST", TITLE


def hooks(rig, counts, *, frame_error=None, caught=True, pid=77):
    async def owned(s, t):
        return True

    async def arm(s):
        counts["arm"] += 1
        return True

    async def disarm(s):
        counts["disarm"] += 1
        return ""

    async def launch_app(s, title, catch):
        counts["launch"].append((title, catch))
        return await rig.frame(caught=caught, pid=pid, error=frame_error)()

    async def close_app(s, title):
        counts["close"].append(title)
        await rig.close_app()()

    return LinkHooks(owned, arm, disarm, launch_app, close_app)


def counts():
    return {"arm": 0, "disarm": 0, "launch": [], "close": []}


async def test_link_route_catch_arms_once_launches_and_catches(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c))
        assert arming.link_route(Man()) is True
        proc = await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        assert proc.pid == 77 and c["arm"] == 1 and c["launch"] == [(TITLE, True)] and arming.bits() == 1
        assert rig.client.catch_session is not None and rig.client.catch_session.mode == "next_app"
        assert rig.g.stub.sent("vRun") == [] and rig.g.stub.sent("vAttach") == []  # never the vRun route
        assert await arming.owe_disarm(None, "testapp") == ""  # type: ignore[arg-type]
        assert c["disarm"] == 1


async def test_uncaught_launch_does_not_arm_the_debugger(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, caught=False))
        proc = await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        assert proc.pid == 77 and c["arm"] == 0 and c["launch"] == [(TITLE, False)] and arming.bits() == 0
        assert rig.next.connections == 0


async def test_route_is_off_without_the_flag(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch, flag=False) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c))
        assert arming.link_route(Man()) is False
        with pytest.raises(Refused) as caught:  # the old vRun route's own flag is off in this rig: nothing was sent to the link
            await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        assert caught.value.reason is Reason.FLAG_OFF and c["launch"] == [] and c["close"] == []


async def test_route_is_off_for_a_non_application_and_without_hooks(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        system = SimpleNamespace(name="x", process_name="x", title_id="0004013000001002")  # a system module, not an application
        assert LaunchArming(rig.client, hooks(rig, c)).link_route(system) is False  # type: ignore[arg-type]
        old = LinkHooks(hooks(rig, c).owned, hooks(rig, c).arm, hooks(rig, c).disarm)  # the three old hooks only
        assert LaunchArming(rig.client, old).link_route(Man()) is False  # type: ignore[arg-type]
        assert LaunchArming(rig.client, None).link_route(Man()) is False  # type: ignore[arg-type]


async def test_failed_frame_with_the_app_listed_is_unknown(isolated_env, tmp_path, monkeypatch) -> None:  # m4
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        h = hooks(rig, c)

        async def launch_listed(s, title, catch):  # the frame fails, yet the app is on the console's list afterwards
            rig.g.stub.processes.append(StubProcess(77, "0MCPTEST"))
            raise Failed(Reason.LINK_ERROR, "APP_LAUNCH: ns")

        arming = LaunchArming(rig.client, LinkHooks(h.owned, h.arm, h.disarm, launch_listed, h.close_app))
        with pytest.raises(Unknown):
            await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        assert c["disarm"] == 0 and arming.bits() == 1  # UNKNOWN keeps the arm owed


async def test_failed_frame_with_the_app_not_listed_stays_failed_and_disarms(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, frame_error=Failed(Reason.LINK_ERROR, "APP_LAUNCH: ns")))
        with pytest.raises(Failed):
            await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        assert c["arm"] == 1 and c["disarm"] == 1 and arming.bits() == 0 and rig.next.connections == 0


async def test_refused_frame_disarms(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, frame_error=Refused(Reason.BAD_ARGUMENT, "busy")))
        with pytest.raises(Refused):
            await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        assert c["disarm"] == 1 and arming.bits() == 0


async def test_unknown_frame_keeps_the_arm_owed(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, frame_error=Unknown(Reason.LINK_UNSETTLED, "lost")))
        with pytest.raises(Unknown):
            await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        assert c["disarm"] == 0 and arming.bits() == 1


async def test_already_running_is_refused_before_any_frame(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        rig.g.stub.processes.append(StubProcess(55, "0MCPTEST"))
        arming = LaunchArming(rig.client, hooks(rig, c))
        with pytest.raises(Refused):
            await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        assert c["launch"] == []


# ---- the hooks ``install/link_launch.py`` builds: Settled kinds -> tool outcomes -------------------------------------------
class FakeLink:
    last_status = None

    def __init__(self, got: link.Settled) -> None:
        self.got, self.calls = got, []

    def app_launch(self, title, **kw):
        self.calls.append(("launch", title, kw))
        return self.got

    def app_close(self, title, **kw):
        self.calls.append(("close", title, kw))
        return self.got


class FakeRunner:
    def __init__(self, got: link.Settled | None, route: str = "link") -> None:
        self.lk = FakeLink(got) if got is not None else None
        self.route, self.decided = route, []

    async def decide(self, tool, *, bit, link_only):
        self.decided.append((tool, bit))
        return SimpleNamespace(refusal=None, route=self.route)

    async def run(self, session, tool, name, with_box, **kw):
        with_box(self.lk, 5.0)


def settled(kind, code="x", value=None):
    return link.Settled(kind, code, "test", "", b"", value)


async def test_hook_launch_ok_returns_caught_and_pid() -> None:
    runner = FakeRunner(settled(link.ResultKind.OK, value=SimpleNamespace(caught=True, pid=77)))
    got = await build_link_hooks(runner).launch_app(None, TITLE, True)  # type: ignore[arg-type,misc]
    assert got == AppStart(True, 78)  # the module's kernel pid 77 is GDB pid 78 (LF-7 1.1)
    kind, title, kw = runner.lk.calls[0]
    assert title == int(TITLE, 16) and kw["catch"] is True and kw["budget_s"] == 5.0 and runner.decided[0][0] == "n3ds_launch"


async def test_hook_done_ok_catch_is_caught_with_the_pid_unknown_never_catch_off() -> None:
    """LF-6a step 1: OP_QUERY done-ok returns OK with value None; for a catch that is "held, pid unknown", not "not caught"."""
    runner = FakeRunner(settled(link.ResultKind.OK, "ok", value=None))
    assert await build_link_hooks(runner).launch_app(None, TITLE, True) == AppStart(True, 0)  # type: ignore[arg-type,misc]
    assert await build_link_hooks(runner).launch_app(None, TITLE, False) == AppStart(False, 0)  # type: ignore[arg-type,misc]


@pytest.mark.parametrize(("kind", "exc"), [(link.ResultKind.REFUSED, Refused), (link.ResultKind.FAILED, Failed), (link.ResultKind.UNKNOWN, Unknown)])
async def test_hook_maps_each_kind(kind, exc) -> None:
    runner = FakeRunner(settled(kind, "no_catch"))
    with pytest.raises(exc):
        await build_link_hooks(runner).launch_app(None, TITLE, True)  # type: ignore[arg-type,misc]


async def test_hook_no_link_route_is_link_unsupported() -> None:
    with pytest.raises(Refused) as caught:
        await build_link_hooks(FakeRunner(None, route="gdb")).launch_app(None, TITLE, False)  # type: ignore[arg-type,misc]
    assert caught.value.reason is Reason.LINK_UNSUPPORTED


async def test_flag_is_off_by_default_and_no_default_turns_it_on(isolated_env) -> None:
    """LF-5: the flag exists, is off in the defaults and in a calibration without it; only a cleared ledger entry sets it."""
    from threeds_mcp.calibration import FLAG_NAMES, default_flags

    assert "link_launch_app" in FLAG_NAMES and default_flags()["link_launch_app"].on is False
    assert "gdb_launch_vrun" in FLAG_NAMES  # kept for old ledgers


async def test_the_link_route_stays_off_with_every_other_flag_and_vrun_has_its_own_flag(isolated_env, tmp_path) -> None:
    """LF-6a: the retired vRun flag opens the vRun route (a non-application, here by the conftest rule) and nothing of the link route; the
    link flag alone opens no vRun (tests/test_application_rules.py)."""
    from tests.catch_support import catch_client

    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "gdb_launch_vrun")) as rig:
        client = rig.g.client
        assert client.link_launch_enabled is False
        c = counts()
        arming = LaunchArming(client, hooks(SimpleNamespace(), c))
        assert arming.link_route(Man()) is False
        await client.launch("0MCPTEST")
        assert c["launch"] == [] and rig.g.stub.sent("vRun") != []


async def test_uncaught_link_launch_records_an_arm_that_check_7_made_in_this_call(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-6a step 5 (review finding 6): the gate's check 7 started the debugger in this call; the uncaught launch arms nothing itself,
    but the DISARM it owes is recorded, so the kill sends it. Without a check-7 arm nothing is recorded."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, caught=False))
        session = SimpleNamespace(debugger_started_by_link=True)
        await arming.launch(session, Man(), catch=False)  # type: ignore[arg-type]
        assert c["arm"] == 0 and arming.armed == frozenset({"testapp"}) and arming.bits() == 1
        assert await arming.owe_disarm(session, "testapp") == ""  # type: ignore[arg-type]
        assert c["disarm"] == 1


async def test_uncaught_link_launch_that_fails_disarms_what_check_7_armed(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, frame_error=Refused(Reason.BAD_ARGUMENT, "no")))
        with pytest.raises(Refused):
            await arming.launch(SimpleNamespace(debugger_started_by_link=True), Man(), catch=False)  # type: ignore[arg-type]
        assert c["disarm"] == 1 and arming.bits() == 0


@pytest.mark.parametrize(("kind", "code", "reason"), [(link.ResultKind.REFUSED, "perm_off", Reason.FLAG_OFF), (link.ResultKind.FAILED, "perm_off", Reason.FLAG_OFF),
                                                    (link.ResultKind.REFUSED, "not_owned", Reason.NOT_OWNED), (link.ResultKind.FAILED, "not_owned", Reason.NOT_OWNED)])
async def test_hook_keeps_the_modules_refusal_code_not_bad_argument(kind, code, reason) -> None:
    """LF-6a minor 9: PERM_OFF and NOT_OWNED are a refused kind with their own reason, never BAD_ARGUMENT or a bare link error."""
    runner = FakeRunner(settled(kind, code))
    with pytest.raises(Refused) as caught:
        await build_link_hooks(runner).launch_app(None, TITLE, True)  # type: ignore[arg-type,misc]
    assert caught.value.reason is reason and code in caught.value.text


# ---- LF-7b1: the GDB pid is the kernel pid + 1; close = APP_CLOSE, HOME and one retry on a refusal --------------------------
async def test_hook_reply_pid_zero_stays_zero_for_the_osdata_match() -> None:
    runner = FakeRunner(settled(link.ResultKind.OK, value=SimpleNamespace(caught=True, pid=0)))
    assert await build_link_hooks(runner).launch_app(None, TITLE, True) == AppStart(True, 0)  # type: ignore[arg-type,misc]


async def test_kernel_pid_41_attaches_gdb_pid_42(isolated_env, tmp_path, monkeypatch) -> None:
    """Fail-first: without GDB_PID_OFFSET the BASE+3 stop (pid 42) is UNKNOWN "not the module's pid 41"."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        rig.next.app_pid = 42
        rig.next.processes[:] = [StubProcess(42, "0MCPTEST")]
        runner = FakeRunner(settled(link.ResultKind.OK, value=SimpleNamespace(caught=True, pid=41)))
        real_hooks = build_link_hooks(runner)

        class real:  # the module starts the app (it is listed under GDB pid 42), then the real hook maps its kernel pid 41
            @staticmethod
            async def launch_app(s, title, catch):
                rig.g.stub.processes.append(StubProcess(42, "0MCPTEST"))
                return await real_hooks.launch_app(s, title, catch)

        h = hooks(rig, counts())
        arming = LaunchArming(rig.client, LinkHooks(h.owned, h.arm, h.disarm, real.launch_app, h.close_app))
        proc = await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        assert proc.pid == 42 and rig.client.catch_session is not None and rig.client.catch_session.pid == 42


async def test_close_sends_no_frame_presses_no_home_and_is_refused() -> None:
    """LF-CLOSE: the hook sends nothing and presses nothing; its refusal names HOME, Close and confirm; ``close_refusal`` is that text."""
    runner = FakeRunner(settled(link.ResultKind.OK, value=SimpleNamespace(gone_ms=900)))
    session = HomeSession()
    built = build_link_hooks(runner)
    with pytest.raises(Refused) as caught:
        await built.close_app(session, TITLE)  # type: ignore[arg-type,misc]
    assert caught.value.reason is Reason.CLOSE_FROM_HOME
    assert runner.lk.calls == [] and runner.decided == [] and session.plays == 0
    text = str(caught.value)
    assert "HOME" in text and "Close" in text and "confirm" in text
    assert built.close_refusal == CLOSE_FROM_HOME_TEXT and CLOSE_FROM_HOME_TEXT in text


class HomeSession:
    """A session that counts plays: the refusal must press nothing."""

    def __init__(self) -> None:
        self.plays = 0

    async def play(self, script, *a, **kw):
        self.plays += 1


# ---- CLOSE-SWITCH part B: ``hand_close``, the one close that is sent (only a direct n3ds_kill with ``app_close = true`` uses it) ----------
class SeqLink:
    """A link whose APP_CLOSE answers come from a list, one per frame."""

    last_status = None

    def __init__(self, answers: list[link.Settled]) -> None:
        self.answers, self.calls = list(answers), []

    def app_close(self, title, **kw):
        self.calls.append("close")
        return self.answers.pop(0)


class SeqRunner(FakeRunner):
    def __init__(self, answers: list[link.Settled]) -> None:
        super().__init__(None)
        self.lk = SeqLink(answers)


class HomeCalls:
    """A session that records plays in the same list as the close frames, so the order of frames and HOME presses is one list."""

    def __init__(self, calls: list[str], *, fail: bool = False) -> None:
        self.calls, self.fail = calls, fail
        self.scripts: list = []
        self.console = SimpleNamespace(calibration=SimpleNamespace(param=lambda name: {"press_hold_ms": 120, "press_gap_ms": 60}[name]))

    async def play(self, script, *a, **kw):
        self.calls.append("home")
        self.scripts.append(script)
        return SimpleNamespace(ok=not self.fail, error="the guard said no")


APT_REFUSED = 0xC8A0CFF0  # an APT-module (RM_APPLET 51) failure result: the order refused because the app is in front


def failed_close(code: str, detail: int = 0) -> link.Settled:
    return link.Settled(link.ResultKind.FAILED, code, "test", "the console said no", b"", None, detail)


def home_unproven() -> link.Settled:
    """What ``Link.app_close`` returns for an accepted order: never OK, UNKNOWN ``home_unproven`` (see tests/link/test_app_frames.py)."""
    return link.Settled(link.ResultKind.UNKNOWN, "home_unproven", "console_reply", "HOME unproven", b"", SimpleNamespace(gone_ms=900))


@pytest.fixture
def home_fast(monkeypatch):
    from threeds_mcp.input.tools import home_script as real
    from threeds_mcp.install import link_launch

    monkeypatch.setattr(link_launch, "CLOSE_HOME_SETTLE_S", 0.0)
    monkeypatch.setattr(link_launch, "home_script", lambda session: real(session, lambda: "L+Y"))


def hand(runner):
    return build_link_hooks(runner, app_close=True).hand_close


def test_the_switch_off_builds_no_hand_close_and_the_automatic_close_is_unchanged() -> None:
    off = build_link_hooks(FakeRunner(None))
    assert off.hand_close is None and off.close_refusal == CLOSE_FROM_HOME_TEXT
    assert build_link_hooks(FakeRunner(None), app_close=True).hand_close is not None


async def test_hand_close_of_a_module_without_the_switch_is_refused_with_one_frame_and_no_home(home_fast) -> None:
    runner = SeqRunner([failed_close("policy", frames.APP_REFUSE_HOME)])
    order: list[str] = []
    runner.lk.calls = order
    with pytest.raises(Refused) as caught:
        await hand(runner)(HomeCalls(order), TITLE)  # type: ignore[arg-type,misc]
    assert caught.value.reason is Reason.CLOSE_FROM_HOME and MODULE_CLOSE_OFF_TEXT in str(caught.value)
    assert order == ["close"]  # one frame, no HOME, no second frame


async def test_hand_close_with_the_app_in_front_is_close_home_close_and_then_returns(home_fast) -> None:
    runner = SeqRunner([failed_close("ns", APT_REFUSED), home_unproven()])
    order: list[str] = []
    runner.lk.calls = order
    session = HomeCalls(order)
    assert await hand(runner)(session, TITLE) is None  # type: ignore[arg-type,misc]  # the order was accepted: HOME's card is not claimed
    assert order == ["close", "home", "close"]
    assert [step.buttons for step in session.scripts[0]][0] == ("HOME",)


async def test_hand_close_stays_in_front_after_home_is_failed_with_one_home_and_two_frames(home_fast) -> None:
    runner = SeqRunner([failed_close("ns", APT_REFUSED), failed_close("ns", APT_REFUSED)])
    order: list[str] = []
    runner.lk.calls = order
    with pytest.raises(Failed, match="stayed in front after HOME; close it from HOME"):
        await hand(runner)(HomeCalls(order), TITLE)  # type: ignore[arg-type,misc]
    assert order == ["close", "home", "close"]


async def test_hand_close_not_gone_in_five_seconds_is_failed_still_running_with_no_home(home_fast) -> None:
    runner = SeqRunner([failed_close("io", 0x4503)])
    order: list[str] = []
    runner.lk.calls = order
    with pytest.raises(Failed, match="told to close and is still running: close it from HOME, or hold POWER"):
        await hand(runner)(HomeCalls(order), TITLE)  # type: ignore[arg-type,misc]
    assert order == ["close"]


async def test_hand_close_does_not_take_another_unknown_for_gone(home_fast) -> None:
    """Only ``home_unproven`` goes on to the process list; any other UNKNOWN (here a link restart) is raised, so the gate latches."""
    other = link.Settled(link.ResultKind.UNKNOWN, "started_new_boot", "test", "the link restarted", b"", None)
    runner = SeqRunner([other])
    order: list[str] = []
    runner.lk.calls = order
    with pytest.raises(Unknown):
        await hand(runner)(HomeCalls(order), TITLE)  # type: ignore[arg-type,misc]
    assert order == ["close"]
