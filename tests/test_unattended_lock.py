"""A look is worth nothing after the lock was away; a refused play is a refusal (brief UN-FB1; review UN-REVIEW-B B-1, B-6, B-8).

Each test names the change that must turn it red. Every id, path and picture here is made up.
"""

from __future__ import annotations

import pytest

from tests.test_unattended_oneway import HOME, LISTED, ONE_WAY, TOUCH, arrive, bench, look_first

pytestmark = pytest.mark.anyio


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
