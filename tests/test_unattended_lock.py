"""A look is worth nothing after the lock was away; a refused play is a refusal (brief UN-FB1; review UN-REVIEW-B B-1, B-6, B-8).

Each test names the change that must turn it red. Every id, path and picture here is made up.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

from tests.fakes.guard import FakeGuard
from tests.link.conftest import fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m5_1 import ArmRig, new_link, read_status
from tests.test_guard_server import LiveGuard, raw_request
from tests.test_mc1b2_groups import Rig
from tests.test_unattended_gate import FREE, keeper_guard
from tests.test_unattended_oneway import HOME, LISTED, ONE_WAY, TOUCH, Bench, arrive, bench, look_first
from threeds_mcp.config import guard_socket_path
from threeds_mcp.install import scan
from threeds_mcp.kit import tools as kit_tools
from threeds_mcp.recipes import session as recipe_session
from threeds_mcp.screens.closedcheck import ConfirmCheck, Verdict
from threeds_mcp.input.tools import play_budget
from threeds_mcp.server import app, dispatch
from threeds_mcp.server.answers import UNATTENDED_REASON
from threeds_mcp.server.app import idle_release_tick
from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S
from threeds_mcp.link import client as link
from threeds_mcp.script import Step
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.facade import ConfirmResult, PlayOutcome
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.results import Reason, Refused, ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.wiring import Wiring

pytestmark = pytest.mark.anyio
PRESS_B = [Step(("B",), 100)]  # needs no look
NO_CONSOLE, REFUSAL = "REFUSED guard_no_console", "expired: expires: that day has passed"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def release(b) -> None:
    assert b.h.gate.release_lock().text == "machine lock released"


# ---- B-1: the lock was away -------------------------------------------------------


async def test_another_sessions_home_ends_what_this_one_saw():
    """Two gates on one state folder. Red when ``forget`` is not called: the touch lands on the saved one-way screen."""
    a, b = bench(), bench()
    await arrive(a)
    assert (await a.press()).startswith("OK")
    assert (await b.press(HOME)).startswith("REFUSED lock_held")
    release(a)
    b.console.title = LISTED  # the title stays set behind HOME
    assert (await b.press(HOME)).startswith("OK")
    release(b)
    a.now[0] += 3600
    a.console.lower = ONE_WAY
    reply = await a.press(TOUCH)
    assert (look_first(reply) or reply.startswith("REFUSED one_way_screen")) and a.plays == 1, reply


async def test_the_first_look_after_a_release_serves_the_press():
    """Red when the forget sits in ``check_one_way``: it throws away the picture the agent was just shown."""
    b = bench()
    await b.show()
    release(b)
    await b.show()
    reply = await b.press()
    assert reply.startswith("OK") and (b.plays, b.console.pictures) == (1, 1), reply


@pytest.mark.parametrize("mode", ["unattended", "window"])
async def test_the_screen_context_after_a_new_lock(mode):
    """Brief UN-FC4, N3. Red when a keeper keeps the context, or a person's window loses it."""
    b = bench(Guard(mode=mode))
    b.h.rig.guard.last_mode = mode
    await b.show()
    context = b.h.rig.console.context
    context.expect("test_app")
    release(b)
    assert (await b.h.text("n3ds_launch")).startswith("OK")
    kept = ("unknown", "deferred") if mode == "unattended" else ("test_app", "closed")
    assert (context.current().name, context.menu().state) == kept


# ---- B-6, B-8: nothing was sent ----------------------------------------------------


def said(reply: dict) -> AsyncGuard:
    """The server's real guard client, with ``reply`` as the guard's answer to everything."""
    guard = AsyncGuard()

    async def exchange(request, timeout):
        return reply

    guard._exchange = exchange  # noqa: SLF001
    return guard


class Guard(FakeGuard):
    """A keeper's guard for ``n1``. From the play numbered ``at``: ``unlisted`` drops the console, ``reply`` answers in its place."""

    def __init__(self, *, unlisted: bool = False, reply: dict | None = None, at: int = 1, mode: str = "unattended") -> None:
        lease = None if mode == "unattended" else 3600.0
        super().__init__(mode=mode, lease_s=lease, refused={"n1": ""}, parks={"n1": dict(FREE)})
        self.unlisted, self.reply, self.at, self.asked = unlisted, reply, at, 0

    def lists_console(self, console_id: str) -> bool:
        return not (self.unlisted and self.asked >= self.at - 1)

    async def play(self, script, console_id=None) -> PlayOutcome:
        self.asked += 1
        if self.reply is not None and self.asked >= self.at:
            return await said(self.reply).play(script)
        return await super().play(script)


def latches(b: Bench) -> list[str]:
    """What the server latched: at the guard, or on disk and in memory when the guard is gone."""
    own = b.h.gate.latch_reason()
    return b.h.rig.guard.latch_calls + ([] if own is None else [own])


async def once_or_twice(b: Bench, count: int) -> str:
    """One call that plays ``count`` scripts."""

    async def plays(session: GateSession) -> ToolResult:
        for _ in range(count):
            await session.play(PRESS_B)
        return ok("pressed")

    b.h.registry.add(ToolSpec("n3ds_t_plays", plays, Kind.CONSOLE, "test plays", play_budget([100, 100])))
    b.h.mcp = b.h.registry.build_mcp()
    return await b.h.text("n3ds_t_plays")


async def test_a_console_the_guard_does_not_list_is_refused_with_nothing_sent():
    """Red when the check stays below ``played = True``."""
    b = bench(Guard(unlisted=True))
    reply = await once_or_twice(b, 1)
    assert reply.startswith(NO_CONSOLE) and b.plays == 0 and latches(b) == [], reply


async def test_a_console_dropped_after_a_play_of_the_call_latches():
    """Red when the refusal forgets the earlier play."""
    b = bench(Guard(unlisted=True, at=2))
    reply = await once_or_twice(b, 2)
    assert "UNKNOWN guard_no_console" in reply and b.plays == 1 and len(latches(b)) == 1, reply


KEEPER_NO = {"ok": False, "error": REFUSAL, "started": False}


async def test_a_play_the_keeper_refuses_is_a_refusal_in_its_own_words():
    """Red when ``started`` is ignored."""
    b = bench(Guard(reply=KEEPER_NO))
    reply = await once_or_twice(b, 1)
    assert reply.startswith("REFUSED policy_refused") and REFUSAL in reply and latches(b) == [], reply
    assert "place" not in b.h.rig.run.entries[-1]


async def test_a_refusal_after_a_play_of_the_call_latches():
    """Red when the refusal forgets the earlier play, or ``started`` is ignored."""
    b = bench(Guard(reply=KEEPER_NO, at=2))
    reply = await once_or_twice(b, 2)
    assert "UNKNOWN policy_refused" in reply and b.plays == 1 and len(latches(b)) == 1, reply
    assert len(b.h.rig.run.entries[-1]["place"]) == 1


@pytest.mark.parametrize(
    ("reply", "mode"),
    [({"ok": False, "error": REFUSAL}, "unattended"), (KEEPER_NO, "window")],
    ids=["an older guard under a keeper", "a guard window"],
)
async def test_any_other_failed_play_is_still_a_failed_play(reply, mode):
    """Red when a missing key is read as False (first case), or the mode is not looked at (second)."""
    b = bench(Guard(reply=reply, mode=mode))
    got = await b.press(PRESS_B)  # this tool reports a play that did not play out
    assert got.startswith("FAILED play_failed") and REFUSAL in got and latches(b) == [], got


async def test_the_real_guard_says_that_nothing_started(udp_receiver):
    """Red when the key is missing from a refusal."""
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        replies = [raw_request(live.server.path, line) for line in
                   (b'{"op":"play","script":"not one"}\n', b'{"op":"play","script":[{"buttons":["A"],"ms":100}],"id":7}\n',
                    b'{"op":"play","script":[{"buttons":["A"],"ms":100}]}\n')]  # fmt: skip
    assert [(r["ok"], r.get("started")) for r in replies] == [(False, False)] * 3, replies


# ---- B-2: a lock that is let go -----------------------------------------------------

ON, OFF = (1, False), (1, True)  # the ARM of input and its DISARM, as ``ArmRig`` counts them


def keeper_rig(fake, isolated_env) -> ArmRig:
    """The real gate and link over a fake console, under a keeper, bound by the real ``Wiring.bind_gate``."""
    r = ArmRig(fake, isolated_env)
    guard = keeper_guard()
    guard.last_mode = "unattended"
    r.h.rig.console.guard = r.h.rig.guard = guard
    passes = {"check.return_value": None, "check_switch.return_value": None}
    switches = MagicMock(first_setup=AsyncMock(return_value=None), check_combo=AsyncMock(return_value=None), **passes)
    Wiring(console=r.h.rig.console, link=r.h.gate.link, routes=r.runner.routes, runner=r.runner, arm_link=ArmLink(r.runner),
           switches=switches, oneway=MagicMock(before_play=AsyncMock(return_value=None))).bind_gate(r.h.gate)  # fmt: skip
    return r


async def armed(fake, isolated_env) -> ArmRig:
    """A rig where one press has made the link arm input."""
    r = keeper_rig(fake, isolated_env)
    await r.text("n3ds_t_press5")
    assert r.arms == [ON] and r.byte("input") == 2 and r.h.gate.lock.held
    return r


def slow_disarm(r: ArmRig) -> tuple[threading.Event, threading.Event]:
    """Hold the DISARM until the second event is set; the first says that it has begun."""
    real, begun, go = r.h.gate.disarm, threading.Event(), threading.Event()

    def held_back(budget_s: float):
        begun.set()
        go.wait(10)
        return real(budget_s)

    r.h.gate.disarm = held_back
    return begun, go


async def press_behind_a_let_go(r: ArmRig) -> str:
    """A press that waits for the mutex while a ``let_go`` is at its DISARM; returns the press's reply."""
    begun, go = slow_disarm(r)
    replies: list[str] = []

    async def press() -> None:
        replies.append(await r.text("n3ds_t_press5"))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(r.h.gate.let_go)
        await anyio.to_thread.run_sync(begun.wait, 10)
        tasks.start_soon(press)
        with anyio.fail_after(10):
            while r.h.gate._mutex.statistics().tasks_waiting == 0:  # noqa: SLF001 - no other sign that it is queued
                await anyio.sleep(0.01)
        go.set()
    return replies[0]


async def test_a_latch_stands_then_nothing_is_sent_and_the_lock_is_freed(fake, isolated_env):
    """Red when the latch is not looked at."""
    r = await armed(fake, isolated_env)
    r.h.gate.memory_latch = "lost a play"
    assert (await r.h.gate.let_go()).cls.value == "OK"
    assert r.arms == [ON] and r.byte("input") == 2 and not r.h.gate.lock.held


async def test_under_a_window_nothing_is_sent(fake, isolated_env):
    """Red when the mode is not looked at."""
    r = await armed(fake, isolated_env)
    r.h.rig.guard.mode = "window"
    assert (await r.h.gate.let_go()).text == "machine lock released"
    assert r.arms == [ON] and not r.h.gate.lock.held


def disarm_ends(r: ArmRig, kind: link.ResultKind) -> None:
    """Every link from now on answers a DISARM with ``kind`` and sends nothing."""
    made = r.runner._factory  # noqa: SLF001

    def factory(target):
        lk = made(target)
        real = lk.arm

        def arm(bits, *, disarm=False, budget_s=None):
            return link.Settled(kind, "cut", "none", "made up") if disarm else real(bits, budget_s=budget_s)

        lk.arm = arm
        return lk

    r.runner._factory = factory  # noqa: SLF001


@pytest.mark.parametrize("how", ["fails", "raises"])
async def test_a_disarm_that_does_not_go_still_frees_the_lock(fake, isolated_env, caplog, how):
    """Red when the lock waits for a good DISARM, or the exception is not caught."""
    r = await armed(fake, isolated_env)
    if how == "fails":
        disarm_ends(r, link.ResultKind.FAILED)
    else:
        r.h.gate.disarm = MagicMock(side_effect=RuntimeError("made up"))
    with caplog.at_level(logging.WARNING):
        got = await r.h.gate.let_go()
    assert got.cls.value == "OK" and got.text.startswith("machine lock released; ") and "DISARM not done" in got.text, got.text
    assert "DISARM" in caplog.text and not r.h.gate.lock.held
    assert r.h.gate.latch_reason() is None and r.h.rig.guard.latch_calls == []


async def test_a_disarm_whose_answer_is_lost_latches(fake, isolated_env):
    """Red when the latch is swallowed."""
    r = await armed(fake, isolated_env)
    disarm_ends(r, link.ResultKind.UNKNOWN)
    got = await r.h.gate.let_go()
    latched = r.h.rig.guard.latch_calls
    assert len(latched) == 1 and "DISARM could not be proven" in latched[0] and "DISARM could not be proven" in got.text
    assert not r.h.gate.lock.held


async def test_a_press_soon_after_a_let_go_arms_again(fake, isolated_env):
    """Red when the STATUS after the DISARM is not noted: the press reads "input is on" and sends no ARM."""
    r = await armed(fake, isolated_env)
    r.runner.routes.note_status(read_status(r.fake))  # another link tool's STATUS, seconds old: input is on
    assert (await r.h.gate.let_go()).cls.value == "OK"
    await r.text("n3ds_t_press5")
    assert r.arms == [ON, OFF, ON] and r.byte("input") == 2


async def test_a_queued_call_runs_with_the_lock_and_arms_anew(fake, isolated_env):
    """Red when a queued call does not take the lock again, or the STATUS after the DISARM is not noted."""
    r = await armed(fake, isolated_env)
    r.runner.routes.note_status(read_status(r.fake))
    await press_behind_a_let_go(r)
    assert r.h.gate.lock.held and r.arms == [ON, OFF, ON]
    r.h.gate.oneway.forget.assert_called()  # it looks again


async def test_a_queued_call_is_refused_when_another_process_took_the_lock(fake, isolated_env):
    """Red when a queued call does not take the lock again."""
    r = await armed(fake, isolated_env)
    gate, other = r.h.gate, MachineLock(r.h.gate.lock.path.parent)
    free = gate.lock.release

    def free_and_lose() -> bool:
        done = free()
        assert other.acquire() is None
        return done

    gate.lock.release = free_and_lose
    plays = len(r.h.rig.guard.plays)
    reply = await press_behind_a_let_go(r)
    assert reply.startswith("REFUSED lock_held") and len(r.h.rig.guard.plays) == plays and r.arms == [ON, OFF], reply
    other.release()


@pytest.mark.parametrize("which", ["set_job_probe", "set_catch_probe"], ids=["a folder copy", "a live catch"])
async def test_a_job_or_a_catch_refuses_the_let_go_with_nothing_sent(fake, isolated_env, which):
    """Red when ``let_go`` looks at neither ``busy`` nor the probe."""
    r = await armed(fake, isolated_env)
    getattr(r.h.gate, which)(lambda: "copy-1")
    got = await r.h.gate.let_go()
    assert got.reason.value == "busy" and r.arms == [ON] and r.h.gate.lock.held, got.text


@pytest.mark.parametrize("which", ["set_job_probe", "set_catch_probe"], ids=["a folder copy", "a live catch"])
async def test_one_that_begins_as_the_mutex_is_taken_is_seen(fake, isolated_env, which):
    """Red when the probes are not looked at again inside the guard."""
    r = await armed(fake, isolated_env)
    answers = iter([None, "copy-1"])
    getattr(r.h.gate, which)(lambda: next(answers))
    got = await r.h.gate.let_go()
    assert got.reason.value == "busy" and r.arms == [ON] and r.h.gate.lock.held, got.text


@pytest.mark.parametrize(("seen_free", "sent"), [(1, [ON]), (2, [ON, OFF])], ids=["before the DISARM", "during the DISARM"])
async def test_a_pin_that_appears_keeps_the_lock(fake, isolated_env, seen_free, sent):
    """Red when the pin is not looked at inside the guard (first case) or after the DISARM (second)."""
    r = await armed(fake, isolated_env)
    answers = iter([None] * seen_free)
    r.h.gate.pin = lambda: next(answers, ("group_open", "a group is open"))
    got = await r.h.gate.let_go()
    assert got.reason.value == "group_open" and r.arms == sent and r.h.gate.lock.held, got.text


async def test_a_disarm_the_status_after_it_does_not_prove_makes_the_next_press_look(fake, isolated_env):
    """Red when the remembered STATUS is not forgotten: the press reads "input is on" and sends no ARM."""
    r = await armed(fake, isolated_env)
    r.runner.routes.note_status(read_status(r.fake))  # another link tool's STATUS, seconds old: input is on
    made = r.runner._factory  # noqa: SLF001

    def factory(target):
        lk = made(target)
        arm, read = lk.arm, lk.read_only

        def arm_then_lose_the_status(bits, *, disarm=False, budget_s=None):
            done = arm(bits, disarm=disarm, budget_s=budget_s)
            if disarm:
                lk.read_only = lambda *_: link.Settled(link.ResultKind.FAILED, "cut", "none", "made up")
            return done

        lk.arm = arm_then_lose_the_status
        return lk

    r.runner._factory = factory  # noqa: SLF001
    got = await r.h.gate.let_go()
    assert got.cls.value == "OK" and "DISARM not done" in got.text, got.text
    assert r.runner.routes.recent_input_arm() is None and r.runner.routes.recent_title() is None
    r.runner._factory = made  # noqa: SLF001
    plays = len(r.h.rig.guard.plays)
    assert (await r.text("n3ds_t_press5")).startswith("REFUSED health_due")  # an ARM sends no input: the check comes first
    assert r.arms == [ON, OFF, ON] and r.byte("input") == 2 and len(r.h.rig.guard.plays) == plays


async def test_a_disarm_that_raises_forgets_what_was_remembered(fake, isolated_env):
    """Red when only a returned problem forgets the STATUS."""
    r = await armed(fake, isolated_env)
    r.runner.routes.note_status(read_status(r.fake))
    made = r.runner._factory  # noqa: SLF001

    def factory(target):
        lk = made(target)
        lk.arm = MagicMock(side_effect=RuntimeError("made up"))
        return lk

    r.runner._factory = factory  # noqa: SLF001
    assert (await r.h.gate.let_go()).cls.value == "OK"
    assert r.runner.routes.recent_input_arm() is None


@pytest.mark.parametrize("kind", [link.ResultKind.FAILED, link.ResultKind.UNKNOWN], ids=["failed", "unproven"])
async def test_a_disarm_at_a_release_does_not_say_exit(fake, isolated_env, caplog, kind):
    """Red when the release is handed the exit words."""
    r = await armed(fake, isolated_env)
    disarm_ends(r, kind)
    with caplog.at_level(logging.WARNING):
        got = await r.h.gate.let_go()
    assert "release" in got.text and "exit: " not in got.text and "exit " not in got.text, got.text
    assert "exit" not in caplog.text and not any("exit" in why for why in r.h.rig.guard.latch_calls)


# ---- the three ways a lock is let go ----------------------------------------------


async def test_n3ds_release_under_a_keeper_disarms_and_a_press_arms_again(fake, isolated_env):
    """Red when the tool calls ``release_lock``."""
    r = await armed(fake, isolated_env)
    assert (await r.text("n3ds_release")).startswith("OK")
    assert r.arms == [ON, OFF] and r.byte("input") == 0 and not r.h.gate.lock.held
    plays = len(r.h.rig.guard.plays)
    assert (await r.text("n3ds_t_press5")).startswith("REFUSED health_due")  # an ARM sends no input: the check comes first
    assert r.arms == [ON, OFF, ON] and r.byte("input") == 2 and len(r.h.rig.guard.plays) == plays


@pytest.mark.parametrize(("past_s", "sent", "held"), [(1.0, [ON, OFF], False), (-30.0, [ON], True)], ids=["due", "not due"])
async def test_the_idle_tick_lets_go_only_when_due(fake, isolated_env, caplog, past_s, sent, held):
    """Red when the tick frees the lock without ``let_go``, or does not wait for the idle time."""
    r = await armed(fake, isolated_env)
    r.h.gate.lock._last_used -= LOCK_IDLE_RELEASE_S + past_s  # noqa: SLF001
    with caplog.at_level(logging.WARNING):
        await idle_release_tick(r.h.gate)
    assert r.arms == sent and r.h.gate.lock.held is held
    assert ("min idle" in caplog.text) is not held


async def test_a_refused_idle_release_is_not_logged_as_one(fake, isolated_env, caplog):
    """Red when the tick logs without reading the answer."""
    r = await armed(fake, isolated_env)
    r.h.gate.lock._last_used -= LOCK_IDLE_RELEASE_S + 1  # noqa: SLF001
    answers = iter([None])
    r.h.gate.set_job_probe(lambda: next(answers, "copy-1"))  # a folder copy begins just after the tick looked
    with caplog.at_level(logging.WARNING):
        await idle_release_tick(r.h.gate)
    assert r.h.gate.lock.held and "min idle" not in caplog.text


async def test_a_bad_idle_tick_is_logged_and_the_loop_goes_on(fake, isolated_env, caplog):
    """Red when the tick lets an exception out."""
    r = await armed(fake, isolated_env)
    r.h.gate.pin = MagicMock(side_effect=RuntimeError("made up"))
    await idle_release_tick(r.h.gate)
    assert "idle release failed" in caplog.text and r.h.gate.lock.held


async def test_the_idle_releaser_runs_the_tick(fake, isolated_env, monkeypatch):
    """Red when the loop does not call the tick."""
    r = await armed(fake, isolated_env)
    r.h.gate.lock._last_used -= LOCK_IDLE_RELEASE_S + 1  # noqa: SLF001
    monkeypatch.setattr(app, "IDLE_CHECK_S", 0.01)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(app._idle_releaser, r.h.gate)  # noqa: SLF001
        with anyio.fail_after(10):
            while r.h.gate.lock.held:
                await anyio.sleep(0.01)
        tasks.cancel_scope.cancel()
    assert r.arms == [ON, OFF]


async def test_a_slow_release_holds_back_and_latches_no_console(isolated_env, tmp_path, monkeypatch):
    """Red when the release sits inside the fan's time bound."""
    rig = Rig(tmp_path, ids=("n1", "n2"))
    ended: list[str] = []
    other_done = threading.Event()

    def slow(budget_s: float) -> None:
        other_done.wait(10)
        threading.Event().wait(0.3)  # past the fan's bound
        ended.append("n1")

    def quick(budget_s: float) -> None:
        ended.append("n2")
        other_done.set()

    for cid, disarm in (("n1", slow), ("n2", quick)):
        gate = rig.gates[cid]
        gate.console.guard.mode, gate.disarm = "unattended", disarm
        assert gate.lock.acquire() is None
    release_spec = rig.d.slots["n1"].registry.spec("n3ds_release")
    monkeypatch.setattr(dispatch, "FAN_GRACE_S", 0.1 - release_spec.budget_for({}).deadline_s)  # the bound is 0.1 s
    got = await rig.d.call(release_spec, {}, None, "u1")
    assert got.cls.value == "OK" and ended == ["n2", "n1"], got.text
    assert [rig.gates[c].latch_reason() for c in ("n1", "n2")] == [None, None]
    assert not rig.gates["n1"].lock.held and not rig.gates["n2"].lock.held


async def test_a_release_that_waits_for_a_worker_thread_latches_nothing(isolated_env, tmp_path, monkeypatch):
    """Red when the release sits inside the fan's time bound: the wait for a thread can be cut, and the cut latches."""
    rig = Rig(tmp_path, ids=("n1", "n2"))
    for cid in ("n1", "n2"):
        gate = rig.gates[cid]
        gate.console.guard.mode, gate.disarm = "unattended", lambda budget_s: None
        assert gate.lock.acquire() is None
    release_spec = rig.d.slots["n1"].registry.spec("n3ds_release")
    monkeypatch.setattr(dispatch, "FAN_GRACE_S", 0.1 - release_spec.budget_for({}).deadline_s)  # the bound is 0.1 s
    threads, other, got = anyio.to_thread.current_default_thread_limiter(), object(), []
    monkeypatch.setattr(threads, "total_tokens", 1)
    await threads.acquire_on_behalf_of(other)  # every worker thread is taken

    async def call() -> None:
        got.append(await rig.d.call(release_spec, {}, None, "u1"))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call)
        await anyio.sleep(0.3)  # past the bound
        threads.release_on_behalf_of(other)
    assert got[0].cls.value == "OK", got[0].text
    assert [rig.gates[c].latch_reason() for c in ("n1", "n2")] == [None, None]


# ---- who is there at a release ------------------------------------------------------


def last_mode_follows(guard: FakeGuard) -> None:
    """As ``AsyncGuard``: ``last_mode`` is what the last answered status said."""
    real = guard.status

    async def status():
        said_now = await real()
        if said_now.reachable:
            guard.last_mode = said_now.mode
        return said_now

    guard.status = status


async def armed_under(fake, isolated_env, mode: str) -> ArmRig:
    """``armed`` under ``mode``, with a guard whose ``last_mode`` is that mode after the press."""
    r = keeper_rig(fake, isolated_env)
    guard = r.h.rig.guard
    guard.mode, guard.lease_s = mode, 3600.0
    last_mode_follows(guard)
    await r.text("n3ds_t_press5")
    assert r.arms == [ON] and r.byte("input") == 2 and guard.last_mode == mode
    return r


async def at_exit(r: ArmRig) -> None:
    slot = SimpleNamespace(gate=r.h.gate, console_id="n1", wiring=SimpleNamespace(shutdown_disarm=r.h.gate.disarm))
    await app._disarm_at_exit(r.h.rig.guard, slot, app.EXIT_DISARM_EACH_S)  # noqa: SLF001


async def by_tool(r: ArmRig) -> None:
    assert (await r.text("n3ds_release")).startswith("OK")


async def by_idle_tick(r: ArmRig) -> None:
    r.h.gate.lock._last_used -= LOCK_IDLE_RELEASE_S + 1  # noqa: SLF001
    await idle_release_tick(r.h.gate)


RELEASES = pytest.mark.parametrize("release_by", [by_tool, by_idle_tick, at_exit])


@RELEASES
async def test_a_window_closed_before_the_release_still_disarms(fake, isolated_env, release_by):
    """Red when ``last_mode`` is read in place of the guard's answer."""
    r = await armed_under(fake, isolated_env, "window")
    r.h.rig.guard.mode = "unattended"
    await release_by(r)
    assert r.arms == [ON, OFF] and r.byte("input") == 0


@RELEASES
async def test_a_window_opened_before_the_release_is_sent_nothing(fake, isolated_env, release_by):
    """The keeper gave way. Red when ``last_mode`` is read in place of the guard's answer."""
    r = await armed_under(fake, isolated_env, "unattended")
    r.h.rig.guard.mode = "window"
    await release_by(r)
    assert r.arms == [ON] and r.byte("input") == 2


async def test_a_guard_that_is_gone_is_taken_by_its_last_mode(fake, isolated_env):
    """Red when an unreachable guard reads as a window."""
    r = await armed_under(fake, isolated_env, "unattended")
    r.h.rig.guard.reachable = False
    await by_tool(r)
    assert r.arms == [ON, OFF] and r.byte("input") == 0


@pytest.mark.parametrize(("when", "release_by"), [("status", by_tool), ("mutex", by_tool), ("status", at_exit)])
async def test_a_lock_that_went_during_the_question_is_sent_nothing(fake, isolated_env, when, release_by):
    """Red when the lock is not looked at again: after the status (``status``), or once the mutex is held (``mutex``)."""
    r = await armed_under(fake, isolated_env, "unattended")
    guard, gate = r.h.rig.guard, r.h.gate
    real_status, real_mutex = guard.status, gate.idle_catch_guard

    async def status_then_free():
        answer = await real_status()
        gate.lock.release()
        return answer

    @contextlib.asynccontextmanager
    async def free_then_mutex():
        async with real_mutex() as free:
            gate.lock.release()
            yield free

    if when == "status":
        guard.status = status_then_free
    else:
        gate.idle_catch_guard = free_then_mutex
    await release_by(r)
    assert r.arms == [ON] and not gate.lock.held


async def test_a_press_after_another_session_reads_status_and_arms_anew(fake, isolated_env):
    """Red when a new lock leaves the remembered STATUS: the press would count on an input byte another session cleared."""
    r = await armed_under(fake, isolated_env, "window")
    r.runner.routes.note_status(read_status(r.fake))
    assert r.runner.routes.recent_input_arm() == 2
    await by_tool(r)
    with new_link(r.fake, neutral=r.neutral) as other:  # the other session's DISARM: nothing of it reaches this server's memory
        other.arm(1, disarm=True, budget_s=5.0)
    assert r.arms == [ON] and r.byte("input") == 0
    await r.text("n3ds_t_press5")
    assert r.arms == [ON, ON] and r.byte("input") == 2


# ---- a guard that failed is not a person's no ----------------------------------------


async def kit_words(guard) -> str:
    logged: list[tuple] = []
    deps = SimpleNamespace(guard_of=lambda session: guard, log=SimpleNamespace(append=lambda *line: logged.append(line)))
    with pytest.raises(Refused) as caught:
        await kit_tools._ask_code_ips(None, deps, "app", b"made up")  # noqa: SLF001
    assert caught.value.reason is Reason.KIT_REFUSED
    return f"{caught.value} | {logged[0][-1]}"


async def scan_words(guard) -> str:
    logged: list[tuple] = []
    log = SimpleNamespace(append=lambda *line: logged.append(line))
    assert await scan.approve([scan.Hit("service", "am:u", "made up")], "a.3dsx", guard, log=log) is False
    return logged[0][-1]


async def recipe_words(guard) -> str:
    yes, why = await recipe_session.make_asker(guard)("made up?", 5.0)
    assert yes is False
    return why


async def closed_words(guard) -> str:
    got = await ConfirmCheck(guard, in_macro=True).check("t")  # outside the macro nobody asked is a refusal
    assert got.verdict is Verdict.NO
    return got.detail


@pytest.mark.parametrize("words", [kit_words, scan_words, recipe_words, closed_words])
async def test_a_guard_that_failed_is_not_worded_as_a_no(words):
    """Red when the text of this place does not ask ``guard_error``, or words the keeper's answer as a failure."""
    failed_guard = SimpleNamespace(confirm=AsyncMock(return_value=ConfirmResult(False, "guard unreachable: made up")))
    person = SimpleNamespace(confirm=AsyncMock(return_value=ConfirmResult(False, "no")))
    assert "the guard did not answer" in await words(failed_guard)
    said_no = await words(person)
    assert "no" in said_no and "did not answer" not in said_no
    keeper = SimpleNamespace(confirm=AsyncMock(return_value=ConfirmResult(False, UNATTENDED_REASON)))
    assert "did not answer" not in await words(keeper)
