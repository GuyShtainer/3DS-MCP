"""SPEED-PLAN S4a: a screen's JPEG shot starts at the quality that last fitted, not at the best one again, and tries one step
higher every 20th picture and after a restart of the console."""

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixture
from tests.link.test_s1_3_shots import target_for
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.screens import tools as screen_tools

pytestmark = pytest.mark.anyio


class Routes:
    """The two things the screenshot tool asks of a route table, with a boot count the test sets."""

    last_boot_count = 7

    async def resolve(self, requested, **kw):
        return screen_tools.decide(requested, None, link_only=False, **kw)


async def test_the_next_picture_starts_at_the_quality_that_fitted(fake, monkeypatch, isolated_env):
    """Red on the code before S4a: every picture asks quality 3 first."""
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg").port)
    too_big = next(code for code in range(64) if frames.error_name(code) == "TOO_BIG")
    asked: list[int] = []
    real = link.LinkClient.shot

    def shot(self, screens=3, **kw):
        asked.append(kw.get("quality", 0))
        if kw.get("quality", 0) > 1:
            raise link.ConsoleError(too_big, 0)
        return real(self, screens, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", shot)
    routes = Routes()
    rig = make_screen_rig(isolated_env, spec_kw={"routes": routes})

    async def picture(joint: bool = False) -> list[int]:
        asked.clear()
        mark = screen_tools.jpeg_start.set(screen_tools.JOINT_STEP_QUALITY if joint else None)
        try:
            text = await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")
        finally:
            screen_tools.jpeg_start.reset(mark)
        assert text.startswith("OK"), text
        return list(asked)

    assert await picture(joint=True) == [1]  # a joint step's success at 1 says nothing about 2 and 3
    assert await picture() == [3, 2, 1]
    assert await picture() == [1]
    assert await picture(joint=True) == [1]
    later = [await picture() for _ in range(5, 21)]
    assert later == [[1]] * 15 + [[2, 1]], later  # the 20th picture tries one step higher
    routes.last_boot_count = 8
    assert await picture() == [2, 1]  # and so does the first one after a restart
    assert await picture() == [1]
