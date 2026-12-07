"""Bug 1 (C1-C): ``n3ds_hang_check`` takes its two shots over the link, with no verified context and no clock model.

The stock Rosalina-menu macro is the fallback only when no frame was sent over the link."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_hang_check import picture
from threeds_mcp.gdb.hang import HangDeps, SourceFailed, watch
from threeds_mcp.link import client as link_client
from threeds_mcp.link.frames import SCREEN_TOP
from threeds_mcp.run.clock import ClockStore
from threeds_mcp.screens.image import Pixels, decode_png
from threeds_mcp.screens.service import clock_need_text
from threeds_mcp.server.facade import ShotResult
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.server.wiring import _hang_deps

pytestmark = pytest.mark.anyio

TARGET = link_client.LinkTarget("test.invalid", b"k" * 32)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def pixels_of(png: bytes) -> Pixels:
    return decode_png(png)


class FakeLink:
    """Stands in for ``LinkClient``: ``frames`` are PNGs answered in turn; ``raises`` is raised by the shot instead."""

    frames: list[bytes] = []
    raises: Exception | None = None
    asked: list[int] = []

    def __init__(self, host: str, port: int, key: bytes) -> None:
        pass

    def __enter__(self) -> FakeLink:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def shot_exact(self, screens: int) -> SimpleNamespace:
        FakeLink.asked.append(screens)
        if FakeLink.raises is not None:
            raise FakeLink.raises
        return SimpleNamespace(pixels={"top": pixels_of(FakeLink.frames.pop(0))})


class StockScreens:
    """The stock macro's side: refuses like rows 4l/4n, and records that it was called."""

    def __init__(self) -> None:
        self.calls = 0

    async def shot(self, session: Any, which: str) -> ShotResult:
        self.calls += 1
        raise Refused(Reason.CONTEXT_UNKNOWN, "no verified context: call n3ds_context first")

    def shot_budget(self) -> SimpleNamespace:
        return SimpleNamespace(deadline_s=5.0)


class NoProbe:
    def precheck(self, what: str, name: str) -> None:
        raise Refused(Reason.PROBE_ABSENT, "the app has no probe")


@pytest.fixture
def fake_link(monkeypatch):
    FakeLink.frames, FakeLink.raises, FakeLink.asked = [], None, []
    monkeypatch.setattr(link_client, "LinkClient", FakeLink)
    return FakeLink


def deps_with(screens: StockScreens, target=lambda: TARGET) -> HangDeps:
    import dataclasses

    async def sleep(seconds: float) -> None:
        return None

    return dataclasses.replace(_hang_deps(NoProbe(), screens, link_target=target), sleep=sleep)  # type: ignore[arg-type]


async def test_two_different_link_frames_are_alive_with_no_context_and_no_clock(fake_link) -> None:
    fake_link.frames = [picture(), picture(bar=True)]
    screens = StockScreens()
    verdict = await watch(deps_with(screens), SimpleNamespace(), "app", 5, "auto")
    assert verdict.alive and verdict.source == "shots"
    assert "top shots over the link" in verdict.notes  # LF-9 (C1 row 8): the reply names the link route
    assert fake_link.asked == [SCREEN_TOP, SCREEN_TOP] and screens.calls == 0


async def test_two_identical_link_frames_are_hung(fake_link) -> None:
    fake_link.frames = [picture(), picture()]
    verdict = await watch(deps_with(StockScreens()), SimpleNamespace(), "app", 5, "auto")
    assert not verdict.alive and verdict.source == "shots" and "top shots over the link" in verdict.notes


async def test_the_stock_macro_shots_do_not_claim_the_link(fake_link) -> None:
    class Stock(StockScreens):
        async def shot(self, session: Any, which: str) -> ShotResult:
            self.calls += 1
            return SimpleNamespace(status="ok", images={"top": picture()}, note="")  # type: ignore[return-value]

    verdict = await watch(deps_with(Stock(), target=lambda: None), SimpleNamespace(), "app", 5, "shots")
    assert verdict.source == "shots" and "top shots over the link" not in verdict.notes


async def test_no_link_probe_refused_stock_refused_the_refusal_holds_both_notes(fake_link) -> None:
    screens = StockScreens()
    with pytest.raises(Refused) as why:
        await watch(deps_with(screens, target=lambda: None), SimpleNamespace(), "app", 5, "auto")
    assert why.value.reason is Reason.CONTEXT_UNKNOWN
    assert "probe:" in why.value.text and "shots:" in why.value.text and "n3ds_context" in why.value.text
    assert screens.calls == 1  # no link target: the stock route is the fallback


@pytest.mark.parametrize("error", [link_client.LinkNotPaired, link_client.LinkUnreachable, link_client.LinkInert,
                                   link_client.LinkBadKey, link_client.LinkUnsupported])
async def test_a_link_that_sent_nothing_falls_back_to_the_stock_macro(fake_link, error) -> None:
    fake_link.raises = error("nothing sent")
    screens = StockScreens()
    with pytest.raises(Refused):
        await watch(deps_with(screens), SimpleNamespace(), "app", 5, "auto")
    assert screens.calls == 1


@pytest.mark.parametrize("error", [link_client.LinkLost("gone"), link_client.LinkProtocolError("bad"), link_client.ConsoleError("BUSY", "x", "command")])
async def test_a_link_lost_after_the_send_is_failed_and_never_the_stock_macro(fake_link, error) -> None:
    fake_link.raises = error
    screens = StockScreens()
    with pytest.raises(SourceFailed):
        await watch(deps_with(screens), SimpleNamespace(), "app", 5, "auto")
    assert screens.calls == 0  # the stock macro would press the Rosalina combo during a catch


def test_the_shot_deadline_is_at_least_the_links() -> None:
    low = SimpleNamespace(shot_budget=lambda: SimpleNamespace(deadline_s=1.0))
    high = SimpleNamespace(shot_budget=lambda: SimpleNamespace(deadline_s=99.0))
    assert _hang_deps(None, low).shot_deadline_s() >= link_client.SHOT_DEADLINE_S  # type: ignore[arg-type]
    assert _hang_deps(None, high).shot_deadline_s() == 99.0  # type: ignore[arg-type]


def test_one_clock_sample_says_it_needs_three_and_how_many_more(tmp_path) -> None:
    from threeds_mcp.server.facade import ClockSample

    clock = ClockStore(tmp_path)
    assert "have 0" in clock_need_text(clock)
    clock.add_sample(ClockSample(10.0, "shot", clock.mono()))
    assert clock.sample_count() == 1
    text = clock_need_text(clock)
    assert "needs 3 clock samples (have 1)" in text and "n3ds_clock_refresh 2 more times" in text


def test_a_hung_report_says_never_to_reboot_it() -> None:
    from threeds_mcp.gdb.hang import HUNG_NEXT, Verdict, format_report  # noqa: PLC0415

    lines = format_report(Verdict(False, "probe", "the frame counter stood still"), [])
    assert HUNG_NEXT in lines and "do not n3ds_reboot" in HUNG_NEXT
