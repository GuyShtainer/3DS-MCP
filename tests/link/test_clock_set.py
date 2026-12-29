"""n3ds_clock_set over the scripted console: what is sent, what is reported, and what a lost or odd reply becomes."""

import struct
import time

import pytest

from tests.fakes.clock import FakeClock
from tests.link.scripted import Conn, status_payload
from tests.link.test_routing import CAPS_ALL, anyio_backend, det, make, rig_for  # noqa: F401 - fixtures
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_CLOCK_SET
from threeds_mcp.server import askwords, linktools
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio

CAPS = CAPS_ALL | 1 << CAP_CLOCK_SET
SENT = 800_000_000_000  # 2025-05-08 06:13:20
OLD = 100_000_000_000  # 2003-03-03 09:46:40
RTC = 700_000_000_000


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr(linktools, "mac_local_ms", lambda: SENT)


def status(clock_s: int) -> bytes:
    out = bytearray(status_payload(boot=5))
    struct.pack_into("<I", out, 12, clock_s)
    return bytes(out)


def console_of(seen: list, *, reply: bytes | None = None, err: int | None = None, lose: bool = False, clock_s: int = SENT // 1000):
    def clock_set(conn: Conn, frame):
        seen.append(frame.payload)
        if lose:
            raise ConnectionError
        conn.err(err) if err is not None else conn.ok(reply)

    table = {frames.T_CLOCK_SET: clock_set, frames.T_STATUS: lambda c, f: c.ok(status(clock_s)),
             frames.T_OP_QUERY: lambda c, f: c.ok(bytes([int(frames.OpState.DONE_OK)]))}  # fmt: skip
    return lambda conn: conn.serve(table)


async def run(make, isolated_env, scenario, caps=CAPS) -> str:
    return await rig_for(make(scenario), isolated_env, det(caps=caps)).text("n3ds_clock_set")


def reply(new: int = SENT + 200) -> bytes:
    return struct.pack("<QQQ", OLD, new, RTC)


async def test_ok_sends_the_mac_time_and_reports_all_three(make, isolated_env):
    seen: list = []
    text = await run(make, isolated_env, console_of(seen, reply=reply()))
    assert text.startswith("OK"), text
    assert len(seen) == 1 and len(seen[0]) == 24 and seen[0][16:] == struct.pack("<Q", SENT)
    assert "old 2003-03-03 09:46:40, sent 2025-05-08 06:13:20, read back 2025-05-08 06:13:20, hardware clock 2022-03-07 20:26:40" in text, text


async def test_a_read_back_far_from_the_asked_time_is_failed(make, isolated_env):
    text = await run(make, isolated_env, console_of([], reply=reply(new=OLD)))
    assert text.startswith("FAILED") and "clock_not_set" in text and "read back 2003-03-03" in text, text


async def test_a_running_app_refusal_is_failed_with_the_word(make, isolated_env):
    text = await run(make, isolated_env, console_of([], err=frames.ErrorCode.RUNNING_TITLE))
    assert text.startswith("FAILED") and "running_title" in text, text


async def test_a_short_reply_is_unknown(make, isolated_env):
    text = await run(make, isolated_env, console_of([], reply=b"\0" * 16))
    assert "UNKNOWN link_unsettled" in text and "LATCH SET" in text, text


async def test_a_console_without_the_bit_is_refused_and_nothing_is_sent(make, isolated_env):
    seen: list = []
    text = await run(make, isolated_env, console_of(seen, reply=reply()), caps=CAPS_ALL)
    assert text.startswith("REFUSED") and seen == [], text


@pytest.mark.parametrize(("clock_s", "word"), [(SENT // 1000, "OK"), (OLD // 1000, "FAILED")])
async def test_a_lost_reply_is_proven_by_the_clock_in_status(make, isolated_env, clock_s, word):
    seen: list = []
    text = await run(make, isolated_env, console_of(seen, lose=True, clock_s=clock_s))
    assert text.startswith(word) and len(seen) == 1, text  # never sent twice
    assert "old not read" in text, text


@pytest.mark.parametrize("lose", [False, True], ids=["the-error-arrives", "the-reply-is-lost"])
async def test_a_failed_set_says_what_the_clock_reads_now(make, isolated_env, lose):
    """Red when a half done set (the clock moved, then the error) reads as nothing changed."""
    def clock_set(conn: Conn, frame):
        if lose:
            raise ConnectionError
        conn.err(frames.ErrorCode.IO, 2)

    table = {frames.T_CLOCK_SET: clock_set, frames.T_STATUS: lambda c, f: c.ok(status(SENT // 1000)),
             frames.T_OP_QUERY: lambda c, f: c.ok(bytes([int(frames.OpState.DONE_ERROR)]) + struct.pack("<H", frames.ErrorCode.IO))}  # fmt: skip
    text = await run(make, isolated_env, lambda conn: conn.serve(table))
    assert text.startswith("FAILED") and "may have changed" in text and "read back 2025-05-08 06:13:20" in text, text


async def test_a_failed_set_with_no_clock_to_read_is_unknown(make, isolated_env):
    failed = []  # outlives a reconnect

    def scenario(conn: Conn):
        def clock_set(conn: Conn, frame):
            failed.append(True)
            conn.err(frames.ErrorCode.IO, 2)

        def read(conn: Conn, frame):
            if failed:
                raise ConnectionError
            conn.ok(status(SENT // 1000))

        conn.serve({frames.T_CLOCK_SET: clock_set, frames.T_STATUS: read})

    text = await run(make, isolated_env, scenario)
    assert "UNKNOWN link_unsettled" in text and "could not be read" in text and "LATCH SET" in text, text


@pytest.mark.parametrize(("err", "forgets"), [(None, 1), (frames.ErrorCode.IO, 1), (frames.ErrorCode.RUNNING_TITLE, 0)],
                         ids=["set", "failed-maybe-half-way", "refused-by-the-console"])  # fmt: skip
async def test_the_stored_clock_samples_are_dropped_when_the_clock_may_have_moved(make, isolated_env, monkeypatch, err, forgets):
    calls: list = []
    monkeypatch.setattr(FakeClock, "forget", lambda self: calls.append(True))
    await run(make, isolated_env, console_of([], reply=reply(), err=err))
    assert len(calls) == forgets


def test_the_tool_text_and_the_question_warn_about_games_with_timed_events():
    """Red when whoever says yes to a set, the chat or the person, is not told a game can notice the jump."""
    doc = " ".join(next(spec for spec in linktools.build_link_tools(RouteTable(det, lambda: 0.0)) if spec.name == "n3ds_clock_set").description.split())
    for text in (doc, askwords.WANTS["clock_set"]):
        assert "game with timed events can notice the jump" in text, text


@pytest.mark.parametrize("sent", [0, 3_000_000_000_000], ids=["2000", "2095"])
async def test_a_mac_clock_that_is_plainly_wrong_is_never_sent(make, isolated_env, monkeypatch, sent):
    seen: list = []
    monkeypatch.setattr(linktools, "mac_local_ms", lambda: sent)
    text = await run(make, isolated_env, console_of(seen, reply=reply()))
    assert text.startswith("REFUSED") and "before 2024 or after 2049" in text and seen == [], text


def test_frames():
    op_id = bytes(range(16))
    assert frames.encode_clock_set(op_id, SENT) == op_id + struct.pack("<Q", SENT)
    for bad in (-1, frames.CLOCK_MAX_MS):
        with pytest.raises(frames.FrameError):
            frames.encode_clock_set(op_id, bad)
    assert frames.decode_clock_reply(reply()) == (OLD, SENT + 200, RTC)


@pytest.mark.parametrize(("zone", "moment", "hours"), [("UTC0", 1_800_000_000, 0), ("AAA-3", 1_800_000_000, 3),
                                                       ("AAA-2BBB,M3.4.0,M10.5.0", 1_782_900_000, 3)])  # fmt: skip
def test_the_time_is_the_macs_local_time_with_summer_time(monkeypatch, zone, moment, hours):
    monkeypatch.undo()  # the autouse stand-in
    monkeypatch.setenv("TZ", zone)
    monkeypatch.setattr(time, "time", lambda: float(moment))
    time.tzset()
    try:
        assert linktools.mac_local_ms() == (moment - 946_684_800 + hours * 3600) * 1000
    finally:
        monkeypatch.undo()
        time.tzset()
