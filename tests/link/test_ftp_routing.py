"""FTP-F2a step 1: the FTP half of the route choice (FTP-PLAN 3.1, 3.3, 3.4; test rows T5 and the memory half of T1).

Pure functions and a fake clock: no socket, no thread."""

import anyio
import pytest

from threeds_mcp.link.detect import Detection
from threeds_mcp.server.linkrun import LinkRunner
from threeds_mcp.server.routing import (
    FTP_REDETECT_S, NOT_PROVEN_NOTE, ROUTES, FtpLook, RouteTable, check_requested, decide, ftp_standing,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def stock(code: str, at: float = 0.0) -> Detection:
    return Detection("stock", code, f"note {code}", at)


def link_up(at: float = 0.0) -> Detection:
    return Detection("link", "", "", at)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def test_ftp_is_a_named_road():
    assert "ftp" in ROUTES and check_requested("ftp") == "ftp"
    with pytest.raises(ValueError):
        check_requested("ftps")


@pytest.mark.parametrize("detection", [None, stock("unreachable"), link_up(), stock("bad_key")])
@pytest.mark.parametrize("link_only", [False, True])
def test_decide_answers_ftp_for_every_tool(detection, link_only):
    got = decide("ftp", detection, bit=None, link_only=link_only, tool="n3ds_x")
    assert (got.route, got.requested, got.refusal) == ("ftp", "ftp", None) and got.try_ftp


def test_try_ftp_only_when_the_link_is_not_the_road():
    assert not decide("auto", link_up(), bit=None, link_only=False, tool="t").try_ftp
    assert decide("auto", stock("unreachable"), bit=None, link_only=False, tool="t").try_ftp
    assert decide("auto", stock("no_route"), bit=None, link_only=True, tool="t").try_ftp  # a link-only tool: the link's refusal stays the fallback
    assert not decide("link", stock("unreachable"), bit=None, link_only=False, tool="t").try_ftp
    assert not decide("stock", stock("unreachable"), bit=None, link_only=False, tool="t").try_ftp


# T5: every row of the table in 3.1, for reads and for changes
@pytest.mark.parametrize(("detection", "holds_key", "changes", "read_note"), [
    (link_up(), True, True, False),
    (stock("unreachable"), False, True, False),
    (stock("no_route"), True, True, False),
    (stock("lost"), True, True, False),
    (stock("inert"), True, True, False),
    (stock("not_paired"), False, True, False),
    (stock("not_paired"), True, False, True),
    (stock("bad_key"), False, False, True),
    (stock("busy"), False, False, True),
    (stock("version"), True, False, True),
    (stock("protocol"), True, False, True),
    (stock("refused"), True, False, True),
])
def test_t5_table_of_3_1(detection, holds_key, changes, read_note):
    got = ftp_standing(detection, holds_key=holds_key)
    assert got.look is True and got.changes is changes
    assert (got.read_note == NOT_PROVEN_NOTE) is read_note
    assert bool(got.why) is (not changes)


def test_t5_no_address_and_not_known_look_at_nothing():
    assert not ftp_standing(stock("no_host"), holds_key=False).look
    assert not ftp_standing(None, holds_key=False).look


def test_t5_two_consoles_need_the_card_tag_and_note_reads():
    got = ftp_standing(stock("unreachable"), holds_key=False, consoles=2)
    assert got.look and got.needs_tag and got.read_note == NOT_PROVEN_NOTE
    assert not ftp_standing(stock("unreachable"), holds_key=False, consoles=1).needs_tag
    assert not ftp_standing(stock("bad_key"), holds_key=False, consoles=2).changes
    assert ftp_standing(link_up(), holds_key=True, consoles=2).changes
    stale = ftp_standing(link_up(), holds_key=True, consoles=2, link_fresh=False)
    assert not stale.changes and not stale.needs_tag and "older than 30 s" in stale.why


# T1 memory half and T5's "a no is remembered 10 s"
def test_a_no_is_remembered_ten_seconds():
    clock = Clock()
    look = FtpLook(clock)
    assert look.may_look(False)
    look.record("unreachable")
    assert not look.may_look(False)
    clock.t += 9.9
    assert not look.may_look(False)
    clock.t += 0.2
    assert look.may_look(False)
    look.record("not_ftpd")
    assert not look.may_look(False) and look.may_look(True)  # route="ftp" looks again
    look.record("found")
    assert look.may_look(False)


def test_a_silent_listener_gets_one_look_until_an_answer_changes():
    clock, answer = Clock(), ["a"]
    look = FtpLook(clock, answers=lambda: answer[0])
    look.record("silent")
    assert look.silent
    clock.t += 3600
    assert not look.may_look(False)  # no time limit
    assert look.may_look(True)
    answer[0] = "b"
    assert look.may_look(False)


def test_no_look_while_a_push_is_open_not_even_a_named_one():
    pushing = [True]
    look = FtpLook(Clock(), pushing=lambda: pushing[0])
    assert not look.may_look(False) and not look.may_look(True)
    pushing[0] = False
    assert look.may_look(False)


# T5: the repeated detection of 3.1, in resolve, with the fake clock
@pytest.mark.anyio
@pytest.mark.parametrize(("age", "again"), [(29.0, False), (31.0, True)])
@pytest.mark.parametrize("code", ["inert", "refused"])
async def test_t5_inert_and_refused_are_detected_again_after_thirty_seconds(age, again, code):
    clock = Clock()
    seen: list[int] = []

    def detector() -> Detection:
        seen.append(1)
        return link_up(clock())

    table = RouteTable(detector, clock)
    table._detection = stock(code, clock() - age)
    got = await table.resolve("auto", tool="t")
    assert bool(seen) is again
    assert (got.route == "link") is again
    assert FTP_REDETECT_S == 30.0


@pytest.mark.anyio
async def test_nothing_detected_yet_is_detected_first_for_auto_and_ftp():
    for requested in ("auto", "ftp"):
        seen: list[int] = []
        table = RouteTable(lambda: (seen.append(1), stock("unreachable"))[1], Clock())
        got = await table.resolve(requested, tool="t")
        assert seen and got.try_ftp


@pytest.mark.anyio
async def test_stock_and_link_requests_do_not_trigger_the_ftp_detection():
    seen: list[int] = []
    table = RouteTable(lambda: (seen.append(1), stock("inert"))[1], Clock())
    await table.resolve("stock", tool="t")
    assert not seen


@pytest.mark.anyio
async def test_the_runner_decide_takes_the_requested_road():
    table = RouteTable(lambda: stock("unreachable"), Clock())
    runner = LinkRunner.__new__(LinkRunner)
    runner.routes = table
    got = await runner.decide("n3ds_exists", requested="ftp")
    assert got.route == "ftp"
    assert (await runner.decide("n3ds_exists")).requested == "auto"
