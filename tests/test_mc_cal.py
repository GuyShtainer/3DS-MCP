"""MC-NOW lane 1 (mc-cal): a console other than ``n1`` with no calibration file runs on the defaults with every flag off; a
file that is there but unreadable or refused, and ``n1`` without a file, stay inert. Ids are made up; hosts are 192.0.2.x."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.fence import FakeFence
from tests.fakes.guard import FakeGuard
from threeds_mcp import config
from threeds_mcp.calibration import FLAG_NAMES, calibration_path, default_params, load_console_calibration
from threeds_mcp.server import app
from threeds_mcp.server.calaccept import record_acceptance
from threeds_mcp.server.dispatch import Dispatcher
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.slots import build_slots

pytestmark = pytest.mark.anyio

HOSTS = {"n1": "192.0.2.11", "n2": "192.0.2.12"}
NO_FILE = "no calibration file: the server is inert until RESULTS.md writes one"
CLEARED = 'cleared = "RESULTS.md 2026-10-25"'
N1_FLAGS = f"[flags.gdb_attach]\non = true\n{CLEARED}\n[flags.link_launch_app]\non = true\n{CLEARED}\n"


def configure(console_id: str) -> None:
    """An enabled console: an address and its own link key."""
    path = config.console_toml_path(console_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'host = "{HOSTS[console_id]}"\n', encoding="utf-8")
    config.store_rosalina_key(console_id.encode() * 16, console_id)


def put_file(console_id: str, body: str) -> Path:
    path = calibration_path(console_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


async def started() -> Dispatcher:
    """Both consoles' slots through the server's own start step (calibration + acceptance); no route detection."""
    for console_id in HOSTS:
        configure(console_id)
    dispatcher = build_slots(FakeGuard(), neutral_factory=lambda cid: app.DirectNeutralSender(), fence=FakeFence())
    for slot in dispatcher.slots.values():
        slot.wiring.routes = None
        with config.using_console(slot.console_id):
            await app._prepare_slot(slot)
    return dispatcher


def listed(dispatcher: Dispatcher, console_id: str) -> set[str]:
    return set(dispatcher.slots[console_id].registry.names())


def test_no_file_gives_the_defaults_with_every_flag_off():
    got = load_console_calibration("n2")
    assert not got.inert and got.path == calibration_path("n2")
    assert not any(got.flag(name) for name in FLAG_NAMES)
    assert {name: got.param(name) for name in default_params()} == {n: v.value for n, v in default_params().items()}


async def test_a_new_console_with_an_address_and_no_file_is_live():
    dispatcher = await started()
    console = dispatcher.slots["n2"].wiring.console
    assert not console.calibration.inert and await app.accept_calibration(console, "n2")
    assert "n3ds_screenshot" in listed(dispatcher, "n2")


@pytest.mark.parametrize("body", ["not = [toml", "[flags.no_such_flag]\non = true\n"])
async def test_a_broken_file_stays_inert(body):
    put_file("n2", body)
    dispatcher = await started()
    assert dispatcher.slots["n2"].wiring.console.calibration.inert
    assert "n3ds_screenshot" not in listed(dispatcher, "n2")


@pytest.mark.parametrize("kind", ["folder", "dangling link"])
def test_something_at_the_path_that_cannot_be_read_is_inert(kind, tmp_path):
    path = calibration_path("n2")
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "folder":
        path.mkdir()
    else:
        path.symlink_to(tmp_path / "gone.toml")
    assert load_console_calibration("n2").inert


async def test_a_new_console_with_no_address_stays_inert():
    from threeds_mcp.server.wiring import build_wiring

    with config.using_console("n2"):
        wiring = build_wiring(neutral=app.DirectNeutralSender(), console_id="n2")
    assert wiring.console.calibration.inert and "setup" in wiring.console.calibration.reason


async def test_n1_with_no_file_stays_inert_with_the_same_text():
    dispatcher = await started()
    calibration = dispatcher.slots["n1"].wiring.console.calibration
    assert calibration.inert and calibration.reason == NO_FILE
    assert "n3ds_screenshot" not in listed(dispatcher, "n1")


async def test_no_flag_of_n1_crosses_over_to_a_new_console():
    path = put_file("n1", N1_FLAGS)
    from threeds_mcp.calibration import load_calibration

    record_acceptance(load_calibration(path), config.console_state_dir("n1"))
    dispatcher = await started()
    assert {"n3ds_read", "n3ds_launch"} <= listed(dispatcher, "n1")
    assert "n3ds_screenshot" in listed(dispatcher, "n2")  # live, not merely inert
    assert not {"n3ds_read", "n3ds_launch"} & listed(dispatcher, "n2")
    primary = dispatcher.slots["n1"].registry
    for name in ("n3ds_read", "n3ds_launch"):
        got = await dispatcher.call(primary.spec(name), {}, "n2", f"use-{name}")
        assert got.cls is ResultClass.REFUSED and got.reason is Reason.NOT_REGISTERED, got
