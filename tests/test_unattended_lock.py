"""A look is worth nothing after the lock was away; a refused play is a refusal (brief UN-FB1; review UN-REVIEW-B B-1, B-6, B-8).

Each test names the change that must turn it red. Every id, path and picture here is made up.
"""

from __future__ import annotations

import pytest

from tests.fakes.guard import FakeGuard
from tests.test_guard_server import LiveGuard, raw_request
from tests.test_unattended_gate import FREE
from tests.test_unattended_oneway import HOME, LISTED, ONE_WAY, TOUCH, Bench, arrive, bench, look_first
from threeds_mcp.config import guard_socket_path
from threeds_mcp.input.tools import play_budget
from threeds_mcp.script import Step
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.facade import PlayOutcome
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec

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
