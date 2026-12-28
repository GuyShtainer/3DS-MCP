"""GAPS T2 (item 359): the link never installs while an app is open on the console. Asked before the person is asked and again
right before the first byte, on the rig of ``test_unattended_installs.py`` (``fakeconsole --titles``)."""

from __future__ import annotations

import pytest

from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.test_unattended_installs import TID, TID_TEXT, fake, fakeconsole, make, refused, sent  # noqa: F401 - fixtures
from threeds_mcp.install import link_tools
from threeds_mcp.link import client as link

pytestmark = pytest.mark.anyio

RUNNING = 0x0004000000ABCDEF  # made up; its digits must never be served
SECRET = "abcdef"


def reports(monkeypatch, *values: int | None) -> list[int]:
    """STATUS says ``values`` in turn about the running title (the last one stays); returns the list of reads made."""
    reads: list[int] = []

    def read(lk: link.Link) -> link.Settled:
        reads.append(1)
        return link.Settled(link.ResultKind.OK, "ok", "console_reply", "", value=values[min(len(reads), len(values)) - 1])

    monkeypatch.setattr(link_tools, "_read_running", read)
    return reads


@pytest.mark.parametrize("unattended", [True, False], ids=["unattended", "at the window"])
async def test_an_open_app_is_refused_before_anyone_is_asked(make, sent, unattended):
    """Red without the check: the install is sent (or the person asked) with an app open."""
    t = make("--running-title", f"{RUNNING:016X}", unattended=unattended)
    text = await t.install(t.build())
    assert refused(text, "app_running") and "close it first" in text and SECRET not in text.lower() and TID_TEXT not in text, text
    assert sent.calls == [] and t.rig.guard.confirms == [] and t.lines() == [] and t.installed() is None


async def test_apps_closed_never_overrides_a_reported_open_app(make, sent):
    """Red when the flag works as a force."""
    t = make("--running-title", f"{RUNNING:016X}")
    text = await t.install(t.build(), apps_closed=True)
    assert refused(text, "app_running") and sent.calls == [], text


async def test_an_app_opened_after_the_first_check_stops_the_install_before_the_first_byte(make, sent, monkeypatch):
    """Red when only the first check is there."""
    reads = reports(monkeypatch, 0, RUNNING)
    t = make()
    text = await t.install(t.build())
    assert refused(text, "app_running") and "not sent" in text and SECRET not in text.lower(), text
    assert len(reads) == 2 and sent.calls == [] and t.installed() is None


async def test_a_console_that_does_not_report_needs_apps_closed(make, sent, monkeypatch):
    """Red when "not reported" reads as "no app"."""
    reports(monkeypatch, None)
    t = make()
    path = t.build()
    text = await t.install(path)
    assert refused(text, "app_running") and "n3ds_screenshot" in text and "apps_closed=true" in text, text
    assert sent.calls == []
    text = await t.install(path, apps_closed=True)
    assert text.startswith("OK") and t.installed() is not None, text


async def test_after_a_disarm_the_late_refusal_is_failed_and_says_what_was_stopped(make, sent, monkeypatch):
    """Red when a call that already stopped the link's input is classed REFUSED (REFUSED means nothing changed)."""
    reports(monkeypatch, 0, RUNNING)
    monkeypatch.setattr(link_tools, "release_link_armed_bits", lambda *_a, **_k: (None, 1))  # it stopped the link's input
    t = make()
    text = await t.install(t.build())
    assert text.startswith("FAILED") and "app_running" in text.splitlines()[0] and "DISARM" in text and sent.calls == [], text
