"""Save page (guardapp/pages.py): five outcomes with their words, a file only for a good picture. The link is a fake."""

from __future__ import annotations

import pytest

from tests.test_oneway_save import FakeLink, picture
from threeds_mcp.config import console_config_dir, console_state_dir
from threeds_mcp.guardapp import pages
from threeds_mcp.link.client import LinkError
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.unattended.oneway import STORE_FOLDER


@pytest.fixture(autouse=True)
def console() -> None:
    folder = console_config_dir("n1")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    (folder / "console.toml").write_text('[link]\nhost = "192.0.2.10"\n', encoding="utf-8")


def saved():
    return console_state_dir("n1") / STORE_FOLDER / "wireless.png"


def waiting():
    return console_state_dir("n1") / pages.PENDING_FOLDER / "wireless.png"


def silent(console_id: str):
    raise LinkError("silent")


def busy(console_id: str):
    error = LinkError("busy")
    error.name = "BUSY"
    raise error


def test_a_picture_is_used_only_after_its_yes() -> None:
    first = pages.save("n1", connect=FakeLink(picture(10)), wall=lambda: 5.0)
    assert (first.ok, first.code, first.picture, first.at) == (True, "saved", waiting(), 5.0)
    assert not saved().exists()
    assert pages.keep("n1") and not waiting().exists() and not pages.keep("n1")
    kept = saved().read_bytes()
    second = pages.save("n1", connect=FakeLink(picture(90)))
    assert (second.code, second.picture) == ("exists", saved()) and saved().read_bytes() == kept
    again = pages.save("n1", replace=True, connect=FakeLink(picture(90)))
    assert again.picture == waiting() and saved().read_bytes() == kept  # the old one stays in use
    assert pages.drop("n1", True) and not waiting().exists() and saved().read_bytes() == kept
    card = pages.view("n1", second)
    assert card["picture"] == str(saved()) and "n3dsxl" in card["title"]
    assert [(b.id, b.label, b.yes) for b in card["buttons"]] == [
        ("page_ok", "Yes, it is", True), ("save_again", "Save again", True), ("page_no", "No, delete it", True)]  # fmt: skip
    assert pages.drop("n1", False) and not saved().exists() and not pages.drop("n1", False)


@pytest.mark.parametrize(
    "connect, code",
    [(FakeLink(picture(10), torn=True), "torn"), (FakeLink(picture(10), late_torn=True), "torn"),
     (silent, "none"), (busy, "busy")],  # fmt: skip
)
def test_no_file_for_a_bad_picture(connect, code: str) -> None:
    outcome = pages.save("n1", connect=connect)
    assert (outcome.ok, outcome.code, outcome.picture) == (False, code, None)
    assert not saved().exists()
    assert pages.view("n1", outcome)["picture"] is None


def test_a_held_console_is_busy_and_not_asked() -> None:
    held = MachineLock(console_state_dir("n1"))
    assert held.acquire() is None
    link = FakeLink(picture(10))
    try:
        assert pages.save("n1", connect=link).code == "busy"
    finally:
        held.release()
    assert link.opened == []


def test_the_hold_is_let_go_and_the_texts_differ() -> None:
    texts = {pages.save("n1", connect=c).text for c in (silent, busy, FakeLink(picture(10), torn=True),
                                                        FakeLink(picture(10)))}  # fmt: skip
    assert pages.keep("n1")
    texts.add(pages.save("n1", connect=FakeLink(picture(10))).text)
    assert len(texts) == 5
    assert MachineLock(console_state_dir("n1")).acquire() is None


def test_an_unknown_console_is_refused() -> None:
    assert pages.save("zz", connect=FakeLink(picture(10))).code == "failed"
