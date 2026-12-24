"""KIT-PLAN K2: ``parse_errdisp``, ``n3ds_errf_check`` and the Mac wall's one extra file.

Fails on today's main: ``files/errdisp.py`` and ``n3ds_errf_check`` do not exist, and ``/luma/errdisp.txt`` is outside the
Mac's read list. All of it runs against ``tests/fakes/errflink.py`` (no socket)."""

from __future__ import annotations

import pytest

from tests.fakes.crashfiles import errdisp_text
from tests.fakes.errflink import ERRDISP, NORMAL, Rig
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixture
from tests.test_unattended_policy import TITLE_ID
from tests.test_unattended_switches import MANIFESTS, Loader, policy
from threeds_mcp.files.errdisp import parse_errdisp
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.link import client as link
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio


def entry(**kw) -> bytes:
    return errdisp_text(**kw).encode()


# ---- the parser -----------------------------------------------------------------------------------------------------
def test_errdisp_parse_exception_entry():
    report = parse_errdisp(errdisp_text(kind="exception (data abort)", process="kittest", pc=0x00100ABC))
    assert (report.error_type, report.process, report.pc, report.process_id) == ("exception (data abort)", "kittest", 0x100ABC, 31)
    assert report.title_id == "0004000000FF3500" and report.registers["pc"] == 0x100ABC


def test_errdisp_parse_result_failure_and_newest_entry():
    old = errdisp_text(kind="generic", pc=0x1111, process="old")
    new = errdisp_text(kind="result failure", code=0xC8804464, reason="3ds-mcp kit test", process="kittest", pc=None)
    report = parse_errdisp(old + new)
    assert report.process == "kittest" and report.result_code == 0xC8804464 and report.message == "3ds-mcp kit test"
    assert report.entries == 2


def test_errdisp_parse_keeps_the_newest_entry_of_a_long_text():
    old = errdisp_text(kind="generic", pc=0x1111, process="old") * 3000  # far over the parser's cap
    report = parse_errdisp(old + errdisp_text(kind="generic", pc=0x2222, process="newest"))
    assert report.process == "newest" and report.pc == 0x2222


def test_errdisp_parse_never_raises_on_odd_text():
    assert parse_errdisp("").error_type is None and parse_errdisp("\x00garbage\n-----").pc is None


# ---- n3ds_errf_check --------------------------------------------------------------------------------------------------
@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path, run_folder=_run(tmp_path))


def _run(tmp_path):
    folder = tmp_path / "state" / "run1"
    folder.mkdir(parents=True)
    return folder


async def test_no_error_screen(rig):
    rig.world.screen = NORMAL
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("OK: no error screen") and rig.world.reboots == [] and rig.world.presses == []


async def test_screen_then_reboot_then_the_file_is_read_and_kept(rig):
    rig.world.armed = 0
    rig.world.file_on_reboot = entry(kind="result failure", code=0xC8804464, reason="3ds-mcp kit test", pc=None)
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("OK: error screen: result failure in kittest") and "3ds-mcp kit test" in text and "recovered by reboot" in text
    assert rig.world.reboots == [True] and rig.world.presses == []  # force; input off: no press
    assert len(list((rig.run_folder / "crash").glob("errdisp-*.txt"))) == 1
    assert len(list((rig.run_folder / "shot").glob("errf-*-top.png"))) == 1  # the shot is kept on every match, not only without a new entry


async def test_press_a_then_the_file_appears_before_the_reboot(rig):
    rig.world.armed = 2
    rig.world.file_on_press = entry(kind="exception (data abort)", pc=0x100ABC)
    text = await rig.text("n3ds_errf_check")
    assert rig.world.presses == [("A",)] and rig.world.reboots == [True]
    assert text.startswith("OK: error screen: exception (data abort) in kittest") and "at 0x00100abc" in text


async def test_the_press_reboots_the_console_by_itself_so_no_reboot_is_forced(rig):
    rig.world.armed = 2
    rig.world.press_reboots = True
    rig.world.file_on_press = entry(kind="exception (data abort)", pc=0x100ABC)
    text = await rig.text("n3ds_errf_check")
    assert rig.world.presses == [("A",)] and rig.world.reboots == []  # the higher boot count after the press is the reboot
    assert text.startswith("OK: error screen: exception (data abort) in kittest") and "recovered by reboot" in text
    assert rig.world.boot_count == 8


async def test_a_press_that_did_not_reboot_is_followed_by_the_forced_reboot(rig):
    rig.world.armed = 2
    rig.world.file_on_press = entry(kind="exception (data abort)", pc=0x100ABC)
    await rig.text("n3ds_errf_check")
    assert rig.world.reboots == [True] and rig.world.boot_count == 8  # the count did not move: forced exactly once


async def test_press_a_waits_five_seconds_for_a_file_that_never_comes(rig):
    rig.world.armed = 1
    text = await rig.text("n3ds_errf_check")
    assert "no errdisp file" in text and rig.world.presses == [("A",)]
    assert 4.5 <= rig.clock.t <= 7.0


async def test_no_file_after_reboot_is_ok_with_the_shot_kept(rig):
    rig.world.armed = 0
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("OK: error screen: no errdisp file; recovered by reboot")
    shots = list((rig.run_folder / "shot").glob("errf-*-top.png"))
    assert len(shots) == 1 and shots[0].read_bytes()[:4] == b"\x89PNG"


async def test_input_not_armed_goes_straight_to_the_reboot(rig):
    rig.world.armed = 0
    await rig.text("n3ds_errf_check")
    assert rig.world.presses == [] and rig.world.reboots == [True] and rig.clock.t == 0.0


async def test_lost_reboot_is_failed_link_lost(rig):
    rig.world.armed = 0
    rig.world.reboot_result = link._failed("link_lost", "op_query", "the console did not come back")
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("FAILED link_lost")


async def test_unreadable_boot_count_is_unknown_and_latches(rig):
    rig.world.armed = 0
    rig.world.reboot_result = link._unknown("no_reconnect", "the boot count could not be read")
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("LATCH SET") and "UNKNOWN" in text


async def test_a_file_that_did_not_grow_since_the_last_check_is_not_reported_as_new(rig):
    rig.world.armed = 0
    rig.world.file_on_reboot = entry(pc=0x100ABC)
    first = await rig.text("n3ds_errf_check")
    assert "may be an old one" in first
    second = await rig.text("n3ds_errf_check")  # the same file again: Rosalina wrote nothing new
    assert "no new errdisp entry" in second


async def test_a_300_kib_log_is_read_by_its_tail(rig):
    rig.world.armed = 0
    old = entry(kind="generic", pc=0x1111, process="old")
    rig.world.file_on_reboot = old * (300 * 1024 // len(old) + 1) + entry(kind="generic", pc=0x2222, process="newest")
    assert len(rig.world.file_on_reboot) > 300 * 1024
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("OK: error screen: generic in newest") and "at 0x00002222" in text
    assert len(rig.world.ranges) == 1 and rig.world.ranges[0][1] <= 64 * 1024 and rig.world.ranges[0][0] > 0


async def test_the_no_screen_path_takes_the_baseline_so_the_first_hit_is_not_called_old(rig):
    from tests.fakes.errflink import ERROR_SCREEN

    rig.world.files[ERRDISP] = entry(kind="generic", pc=0x1111, process="old")
    rig.world.screen = NORMAL
    assert (await rig.text("n3ds_errf_check")).startswith("OK: no error screen")
    rig.world.screen, rig.world.armed = ERROR_SCREEN, 0
    rig.world.file_on_reboot = rig.world.files[ERRDISP] + entry(kind="generic", pc=0x2222, process="fresh")
    text = await rig.text("n3ds_errf_check")
    assert "in fresh" in text and "may be an old one" not in text


async def test_a_long_hex_run_in_the_apps_own_message_never_reaches_the_reply(rig):
    rig.world.armed = 0
    rig.world.file_on_reboot = entry(kind="result failure", code=0xC8804464, reason=" ".join(["deadbeef"] * 8), pc=None)
    text = await rig.text("n3ds_errf_check")
    assert "[hex run removed]" in text and "deadbeef deadbeef deadbeef deadbeef deadbeef" not in text


def test_scrub_hex_counts_digits_across_0x_and_separators():
    from threeds_mcp.files.errfcheck import scrub_hex

    assert scrub_hex(" ".join(["0x01020304"] * 8)) == "[hex run removed]"
    assert scrub_hex("code 0xC8804464 at 0x00100abc") == "code 0xC8804464 at 0x00100abc"


async def test_the_template_is_needed(monkeypatch, tmp_path):
    bare = Rig(monkeypatch, tmp_path, with_template=False)
    text = await bare.text("n3ds_errf_check")
    assert text.startswith("REFUSED bad_argument") and "errdisp-top" in text and bare.world.shots == 0


# ---- nobody there (UN-U3b step 7) -----------------------------------------------------------------------------------
def _nobody_there(rig) -> None:
    """A keeper's guard and the policy's switch board, every switch on: the gate lets the tool start."""
    rig.rig.guard.mode, rig.rig.guard.refused, rig.rig.guard.parks = "unattended", {"n1": ""}, {}
    rig.rig.harness.gate.switches = SwitchBoard(Loader(policy()), dict.fromkeys(MANIFESTS, TITLE_ID).get)


async def test_nobody_there_and_the_screen_is_up_means_no_press_and_no_reboot(rig):
    """Red when the check stands after the press."""
    _nobody_there(rig)
    rig.world.armed = 2
    text = await rig.text("n3ds_errf_check")
    assert text.startswith("REFUSED needs_human") and "nothing was pressed and the console was not restarted" in text
    assert rig.world.presses == [] and rig.world.reboots == []
    assert len(list((rig.run_folder / "shot").glob("errf-*-top.png"))) == 1


async def test_nobody_there_and_no_error_screen_is_still_ok(rig):
    """Red when the whole tool is refused."""
    _nobody_there(rig)
    rig.world.screen = NORMAL
    assert (await rig.text("n3ds_errf_check")).startswith("OK: no error screen")
    assert rig.world.presses == [] and rig.world.reboots == []


# ---- the Mac's wall -------------------------------------------------------------------------------------------------
def test_errdisp_file_is_readable_on_the_mac_wall_but_nothing_else_in_luma():
    files = LinkFiles(LinkRunner(RouteTable(lambda: det(), lambda: 0.0), GrantView()))  # the wall never touches the route table
    for kind in ("stat", "read"):
        assert files.read_refusal(kind, ERRDISP) is None
        assert files.read_refusal(kind, "/LUMA/ErrDisp.txt") is None
        assert files.read_refusal(kind, "/luma/errdisp2.txt") is not None
        assert files.read_refusal(kind, "/luma") is not None
        assert files.read_refusal(kind, "/luma/mcp/grants.txt") is not None
    assert files.read_refusal("list", "/luma") is not None
