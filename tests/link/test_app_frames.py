"""LF-3 (mcp-337): APP_LAUNCH 0x44 and APP_CLOSE 0x45 on the Mac side: the byte layouts against PROTOCOL.md v3.8 and v3.9 (written by hand,
not from the C), every console code the real core (``fakeconsole``) can produce, and the PROTOCOL.md 11 settle rows for a
reply that never arrives (scripted console). Throwaway keys, loopback only."""

from __future__ import annotations

import struct
import time

import pytest

from tests.link._shared import KEY
from tests.link import scripted as scripted_nc
from tests.link.scripted import Conn, ScriptedConsole, status_payload
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind

TEST_APP = 0x000400000F3DE700  # the test app (tools/own_title_ids.txt)
OTHER_APP = 0x000400000F3DE7E0  # a made-up SD application (tools/r14_fake_ids.txt)
SYSTEM = 0x0004001000F00001
SCALE = 200.0
OP = bytes(range(1, 17))
FAST = 100
CATCH_OPTS = ("--app", "--launch-setting", "2")  # LF-CLOSE: the fake refuses every APP_CLOSE (POLICY 0x4504), as the module does


def opts(*extra: str) -> tuple[str, ...]:
    """The fakeconsole options with the launcher on and allow_launch ``any``; the fake refuses a boolean --app-* switch given as the
    LAST argument (a parse quirk found by LF-3), so ``--launch-setting 2`` always closes the list."""
    return ("--app", *extra, "--launch-setting", "2")


# ------------------------------------------------------------------------------------------------ byte layouts
def test_launch_frame_layout_is_the_36_bytes_of_protocol_3_8():
    body = frames.encode_app_launch(OP, TEST_APP, mode=0, catch=True, wait_ms=5000, ns_flags=0x1234)
    assert len(body) == 36 == frames.APP_LAUNCH_LEN
    assert body[:16] == OP
    assert body[16:24] == TEST_APP.to_bytes(8, "little")
    assert body[24:28] == bytes([1, 0, 1, 0])  # media SD, mode 0, flags catch, pad
    assert body[28:32] == (0x1234).to_bytes(4, "little")
    assert body[32:34] == (5000).to_bytes(2, "little") and body[34:36] == b"\0\0"


def test_launch_frame_mode_1_without_catch():
    body = frames.encode_app_launch(OP, TEST_APP, mode=1, catch=False, wait_ms=1000)
    assert body[24:28] == bytes([1, 1, 0, 0]) and body[28:32] == bytes(4) and body[32:34] == (1000).to_bytes(2, "little")


@pytest.mark.parametrize("kwargs", [
    {"wait_ms": 999}, {"wait_ms": 30001}, {"mode": 2}, {"mode": -1}, {"ns_flags": 2**32}, {"ns_flags": 4, "mode": 1}, {"media": 256},
])
def test_launch_encoder_refuses_what_the_console_would_refuse(kwargs):
    args = {"mode": 0, "catch": False, "wait_ms": 5000} | kwargs
    with pytest.raises(frames.FrameError):
        frames.encode_app_launch(OP, TEST_APP, **args)


@pytest.mark.parametrize("tid", [SYSTEM, 0, 2**64, 0x0004800000F3DE00])
def test_encoders_refuse_a_title_that_is_not_an_sd_application(tid):
    with pytest.raises(frames.FrameError):
        frames.encode_app_launch(OP, tid, mode=0, catch=False, wait_ms=5000)
    with pytest.raises(frames.FrameError):
        frames.encode_app_close(OP, tid)


def test_close_frame_layout_is_24_bytes():
    body = frames.encode_app_close(OP, TEST_APP)
    assert body == OP + TEST_APP.to_bytes(8, "little") and len(body) == frames.APP_CLOSE_LEN


def test_op_id_must_be_16_bytes():
    with pytest.raises(frames.FrameError):
        frames.encode_app_launch(b"short", TEST_APP, mode=0, catch=False, wait_ms=5000)


def test_launch_reply_decodes_the_15_bytes():
    raw = struct.pack("<BIIIH", 1, 0x42, 0xA5, 0xD8E007F7, 300)
    assert len(raw) == 15
    reply = frames.decode_app_launch_reply(raw)
    assert (reply.caught, reply.pid, reply.pm_flags, reply.ns_result, reply.waited_ms) == (True, 0x42, 0xA5, 0xD8E007F7, 300)
    assert not frames.decode_app_launch_reply(struct.pack("<BIIIH", 0, 1, 2, 3, 4)).caught


@pytest.mark.parametrize("raw", [b"", bytes(14), bytes(16), struct.pack("<BIIIH", 2, 0, 0, 0, 0)])
def test_launch_reply_with_a_wrong_length_or_caught_byte_is_a_frame_error(raw):
    with pytest.raises(frames.FrameError):
        frames.decode_app_launch_reply(raw)


def test_close_reply_decodes_the_10_bytes():
    reply = frames.decode_app_close_reply(struct.pack("<IIH", 7, 0, 1200))
    assert (reply.ns_result, reply.pm_result, reply.gone_ms) == (7, 0, 1200)
    for raw in (b"", bytes(9), bytes(11)):
        with pytest.raises(frames.FrameError):
            frames.decode_app_close_reply(raw)


def test_new_types_and_codes_are_the_protocol_values():
    assert (frames.T_APP_LAUNCH, frames.T_APP_CLOSE) == (0x44, 0x45)
    assert frames.APP_REFUSE_HOME == 0x4504  # PROTOCOL.md v3.9: the POLICY detail of every close
    assert (frames.ErrorCode.NO_CATCH, frames.ErrorCode.NS) == (30, 31)
    assert frames.error_name(30) == "NO_CATCH" and frames.error_name(31) == "NS" and frames.error_name(32) == "UNKNOWN_32"
    assert frames.max_len(frames.T_APP_LAUNCH) == frames.MAX_LEN_CMD


# ------------------------------------------------------------------------------------------------ over fakeconsole
def open_link(fake, scale: float = FAST) -> link.Link:
    return link.Link(link.LinkTarget("127.0.0.1", KEY, fake.port), clock=link.Clock(scale), io_timeout=10.0, neutral_step=lambda: 3)


@pytest.fixture
def lk_for(fake):
    opened: list[link.Link] = []

    def make(*options: str, scale: float = FAST):
        f = fake(*options)
        lk = open_link(f, scale)
        opened.append(lk)
        return f, lk

    yield make
    for lk in opened:
        lk.close()


def test_launch_with_catch_is_ok_and_reads_the_reply(lk_for):
    _, lk = lk_for(*CATCH_OPTS)
    result = lk.app_launch(TEST_APP, mode=0, catch=True, wait_ms=5000, ns_flags=4)
    assert result.kind is ResultKind.OK and result.proof == "console_reply", result
    assert result.value.caught is True and result.value.pid == 0x42 and result.value.pm_flags == 0xA5 and result.value.waited_ms == 300


def test_launch_without_catch_and_wait_mode(lk_for):
    _, lk = lk_for(*CATCH_OPTS)
    result = lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000)
    assert result.kind is ResultKind.OK and result.value.caught is False
    failed(lk.app_close(TEST_APP), "policy", 0x4504)  # LF-CLOSE: the close meets the refusal; the app still runs
    again = lk.app_launch(TEST_APP, mode=1, catch=True, wait_ms=3000)  # so a second launch meets the running app
    failed(again, "running_title", 1)


def test_a_close_answered_ok_is_unknown_home_unproven_with_the_reply_kept():
    """An old build that still closes: a scripted OK reply of 10 bytes. The process ended, HOME's card is unproven (R3C-DIAGNOSIS)."""
    console = AppConsole(KEY, lambda conn: conn.serve({
        frames.T_APP_CLOSE: lambda c, _f: c.ok(struct.pack("<IIH", 0, 0, 120)),
        frames.T_STATUS: lambda c, _f: c.ok(status_payload(boot=5, tail={"running_title": 0})),
    }))
    try:
        closed = close(console)
    finally:
        console.stop()
    assert (closed.kind, closed.code) == (ResultKind.UNKNOWN, "home_unproven") and closed.latches, closed
    assert closed.value.gone_ms == 120 and closed.value.pm_result == 0 and "HOME" in closed.message, closed


def test_a_console_without_capability_bit_15_is_refused_before_anything_is_sent(lk_for):
    _, lk = lk_for("--launch-setting", "2")
    result = lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000)
    assert (result.kind, result.code, result.proof) == (ResultKind.REFUSED, "unsupported", "nothing_sent"), result
    assert lk.app_close(TEST_APP).code == "unsupported"


def test_bad_requests_are_refused_without_a_connection(lk_for):
    _, lk = lk_for(*CATCH_OPTS)
    for result in (lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=500), lk.app_launch(SYSTEM, mode=0, catch=False, wait_ms=5000), lk.app_close(SYSTEM)):
        assert (result.kind, result.code) == (ResultKind.REFUSED, "bad_request"), result


def test_no_budget_is_refused(lk_for):
    _, lk = lk_for(*CATCH_OPTS)
    assert lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000, budget_s=0).code == "no_budget"
    assert lk.app_close(TEST_APP, budget_s=-1).code == "no_budget"


def failed(result, code: str, detail: int | None = None):
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, code, "console_reply"), result
    if detail is not None:
        assert result.detail == detail, result.detail


def test_every_console_code_of_app_launch(lk_for):
    # PERM_OFF: the ini's allow_launch is off (fakeconsole default 0)
    _, lk = lk_for("--app", "--launch-setting", "0")
    failed(lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000), "perm_off")
    # NOT_OWNED: own, a title the link did not install
    _, lk = lk_for("--app", "--launch-setting", "1")
    failed(lk.app_launch(OTHER_APP, mode=0, catch=False, wait_ms=5000), "not_owned")
    # PROTECTED
    _, lk = lk_for(*opts("--titles", "--protect", f"{OTHER_APP:016X}", "--running-title", f"{OTHER_APP:016X}"))
    failed(lk.app_launch(OTHER_APP, mode=0, catch=False, wait_ms=5000), "protected")
    # RUNNING_TITLE detail 1: an application already runs
    _, lk = lk_for(*opts("--running-title", f"{OTHER_APP:016X}"))
    failed(lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000), "running_title", 1)
    # NS with the NS result as detail
    _, lk = lk_for(*opts("--app-ns-err", "D8E007F7"))
    failed(lk.app_launch(TEST_APP, mode=0, catch=True, wait_ms=5000), "ns", 0xD8E007F7)
    # NO_CATCH 1 (no launch seen), 3 (another title), 4 (debugger off)
    _, lk = lk_for(*opts("--app-no-launch"))
    failed(lk.app_launch(TEST_APP, mode=1, catch=True, wait_ms=1000), "no_catch", 1)
    _, lk = lk_for(*opts("--app-other-title", f"{OTHER_APP:016X}"))
    failed(lk.app_launch(TEST_APP, mode=0, catch=True, wait_ms=5000), "no_catch", 3)
    _, lk = lk_for(*opts("--app-no-debugger"))
    failed(lk.app_launch(TEST_APP, mode=0, catch=True, wait_ms=5000), "no_catch", 4)


def test_the_console_answers_too_big_for_a_wait_the_encoder_never_sends(lk_for):
    _, lk = lk_for(*CATCH_OPTS)
    op_id = lk.new_op_id()
    raw = op_id + struct.pack("<QBBBBIHH", TEST_APP, 1, 0, 0, 0, 0, 500, 0)
    with pytest.raises(link.ConsoleError) as err:
        lk.client().call_s(frames.T_APP_LAUNCH, raw)
    assert err.value.code == frames.ErrorCode.TOO_BIG and err.value.detail == 500


def test_every_console_code_of_app_close(lk_for):
    _, lk = lk_for(*CATCH_OPTS)
    failed(lk.app_close(TEST_APP), "not_found")  # nothing runs: NOT_FOUND 0x4501
    _, lk = lk_for("--app", "--launch-setting", "0")
    failed(lk.app_close(TEST_APP), "perm_off")
    _, lk = lk_for(*opts("--titles", "--protect", f"{OTHER_APP:016X}"))
    failed(lk.app_close(OTHER_APP), "protected")


def test_close_of_the_running_app_is_refused_policy_0x4504_and_the_app_stays(lk_for):
    """LF-CLOSE: the module refuses every close after its usual refusals, before `begin`: nothing runs differently afterwards."""
    _, lk = lk_for(*CATCH_OPTS)
    assert lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000).kind is ResultKind.OK
    failed(lk.app_close(TEST_APP), "policy", 0x4504)
    failed(lk.app_close(TEST_APP), "policy", 0x4504)  # nothing changed: the app still runs and still refuses
    assert lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info()).value.running_title == TEST_APP  # STATUS still names the app


def test_a_close_of_the_c_module_with_the_switch_on_is_unknown_home_unproven_on_the_host(fakeconsole_close):
    """CLOSE-SWITCH part B: the C core built with MCP_APP_CLOSE (HOME in front: ``--app-home-route``) accepts the close; the host reads
    it as UNKNOWN home_unproven, never OK: the module's OK proves nothing about HOME's card, so the caller proves "gone" by a list."""
    from tests.link.conftest import Fake  # noqa: PLC0415

    started = Fake(fakeconsole_close, *opts("--app-home-route"))
    lk = open_link(started)
    try:
        assert lk.app_launch(TEST_APP, mode=0, catch=False, wait_ms=5000).kind is ResultKind.OK
        closed = lk.app_close(TEST_APP)
        assert (closed.kind, closed.code) == (ResultKind.UNKNOWN, "home_unproven") and closed.latches, closed
    finally:
        lk.close()
        started.stop()


def test_a_failed_launch_leaves_the_next_one_free_after_the_disarm(lk_for):
    """R6 on the fake: a failed catch drops the arm, so the next catch is not BUSY 0x4401 but fails on its own merits."""
    _, lk = lk_for(*opts("--app-no-launch"))
    failed(lk.app_launch(TEST_APP, mode=1, catch=True, wait_ms=1000), "no_catch", 1)
    failed(lk.app_launch(TEST_APP, mode=1, catch=True, wait_ms=1000), "no_catch", 1)


def test_a_reply_lost_after_the_launch_ran_is_done_ok_in_the_real_journal(lk_for):
    """APP_LAUNCH sent raw, the reply never read, then OP_QUERY on a new connection: the real core journalled done ok."""
    _, lk = lk_for(*CATCH_OPTS)
    client = lk.client()
    op_id = lk.new_op_id()
    client._send(frames.T_APP_LAUNCH, frames.encode_app_launch(op_id, TEST_APP, mode=0, catch=True, wait_ms=5000))
    time.sleep(0.5)  # real time: the fake's worker journals the call on its own thread
    op = link.Op(op_id, "APP_LAUNCH", frames.T_APP_LAUNCH)
    result = lk.settle(op)
    assert (result.kind, result.proof) == (ResultKind.OK, "op_query:done_ok"), result


def test_a_failed_launch_is_journalled_done_error_with_its_code(lk_for):
    _, lk = lk_for(*opts("--app-ns-err", "D8E007F7"))
    client = lk.client()
    op_id = lk.new_op_id()
    client._send(frames.T_APP_LAUNCH, frames.encode_app_launch(op_id, TEST_APP, mode=0, catch=True, wait_ms=5000))
    time.sleep(0.5)
    result = lk.settle(link.Op(op_id, "APP_LAUNCH", frames.T_APP_LAUNCH))
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "ns", "op_query:done_error"), result


# ------------------------------------------------------------------------------------------------ the section 11 rows
class AppConsole(ScriptedConsole):
    """The scripted console with capability bit 15 set."""

    def _hello(self, conn: Conn) -> None:
        flags = (1 if self.key else 0) | (8 if self.code else 0)
        hello = frames.HelloR(3, 1, 13, 4, b"\0\0\0\0", flags, 3 | link.CAP_APP_LAUNCH, scripted_nc.NC)
        conn.send(frames.T_HELLO_R, frames.encode_hello_r(hello))


@pytest.fixture
def lossy():
    """``lossy(states, ...)``: a console that reads the first APP_LAUNCH or APP_CLOSE and drops the connection without a reply,
    then answers STATUS (boot 5 on the first connection, ``boot_later`` after) and OP_QUERY with ``states`` in turn (the last
    one repeats). Returns ``(console, asked)``."""
    made: list[ScriptedConsole] = []

    def build(states, *, boot_later: int = 5, running: int | None = 0):
        asked: list[int] = []
        sent: list[int] = []

        def query(conn: Conn, _frame) -> None:
            state = states[min(len(asked), len(states) - 1)]
            asked.append(state[0] if isinstance(state, tuple) else state)
            if isinstance(state, tuple):  # (DONE_ERROR, code)
                conn.ok(bytes([state[0]]) + struct.pack("<H", state[1]))
            else:
                conn.ok(bytes([state]))

        def lose(_conn: Conn, frame) -> None:
            sent.append(frame.type)
            raise ConnectionError

        def status(conn: Conn, _frame) -> None:
            boot = 5 if conn.index == 0 else boot_later
            tail = None if running is None else {"running_title": running}
            conn.ok(status_payload(boot=boot, tail=tail))

        def scenario(conn: Conn) -> None:
            conn.serve({frames.T_STATUS: status, frames.T_OP_QUERY: query, frames.T_APP_LAUNCH: lose, frames.T_APP_CLOSE: lose})

        console = AppConsole(KEY, scenario)
        made.append(console)
        return console, asked, sent

    yield build
    for console in made:
        console.stop()


def a_link(console, scale: float = SCALE) -> link.Link:
    return link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=link.Clock(scale), io_timeout=10.0, neutral_step=lambda: 3)


NOT_SEEN, STARTED, DONE_OK = int(frames.OpState.NOT_SEEN), int(frames.OpState.STARTED), int(frames.OpState.DONE_OK)
DONE_ERROR = int(frames.OpState.DONE_ERROR)


def launch(console, *, catch: bool, wait_ms: int = 3000):
    with a_link(console) as lk:
        return lk.app_launch(TEST_APP, mode=0, catch=catch, wait_ms=wait_ms)


def close(console):
    with a_link(console) as lk:
        return lk.app_close(TEST_APP)


def test_launch_not_seen_is_failed_not_received(lossy):
    console, _asked, sent = lossy([NOT_SEEN])
    result = launch(console, catch=True)
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "not_received", "op_query:not_seen"), result
    assert sent == [frames.T_APP_LAUNCH]  # sent once, never again


def test_launch_started_same_boot_is_asked_again_until_wait_plus_10_s_then_unknown(lossy):
    console, asked, _ = lossy([STARTED])
    result = launch(console, catch=True, wait_ms=3000)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "started_timeout") and result.latches, result
    assert "13 s" in result.message and len(asked) >= 10, (result.message, len(asked))
    console, asked, _ = lossy([STARTED])
    began = time.monotonic()
    launch(console, catch=True, wait_ms=3000)
    assert 13 <= (time.monotonic() - began) * SCALE < 20  # the clock proves the window is wait_ms + 10 s, not the default 60 s
    console, asked, _ = lossy([STARTED])
    assert "40 s" in launch(console, catch=False, wait_ms=30000).message  # the window follows wait_ms


def test_launch_started_then_done_ok_without_catch_needs_the_title_running(lossy):
    console, asked, _ = lossy([STARTED, STARTED, DONE_OK], running=TEST_APP)
    result = launch(console, catch=False)
    assert (result.kind, result.proof) == (ResultKind.OK, "op_query:done_ok+status") and len(asked) == 3, result
    console, _, _ = lossy([DONE_OK], running=0)
    assert launch(console, catch=False).code == "not_running" and launch(console, catch=False).kind is ResultKind.FAILED
    console, _, _ = lossy([DONE_OK], running=OTHER_APP)
    assert launch(console, catch=False).kind is ResultKind.FAILED
    console, _, _ = lossy([DONE_OK], running=None)  # a STATUS that does not carry the running title proves nothing
    unread = launch(console, catch=False)
    assert (unread.kind, unread.code) == (ResultKind.UNKNOWN, "running_title_unreadable") and unread.latches


def test_launch_done_ok_with_catch_is_ok_and_leaves_the_pid_check_to_the_caller(lossy):
    console, _, _ = lossy([DONE_OK], running=0)
    result = launch(console, catch=True)
    assert (result.kind, result.proof, result.value) == (ResultKind.OK, "op_query:done_ok", None), result
    assert "pid" in result.message


def test_launch_started_on_a_newer_boot_is_failed_rebooted(lossy):
    console, _, _ = lossy([STARTED], boot_later=6)
    result = launch(console, catch=True)
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "rebooted", "boot_count:newer+status"), result


def test_launch_started_on_a_newer_boot_needs_status_byte_94(lossy):
    """LF-6a step 4: a newer boot count is a link restart too; the title running (or unreadable) is never FAILED rebooted."""
    console, _, _ = lossy([STARTED], boot_later=6, running=None)
    unread = launch(console, catch=False)
    assert (unread.kind, unread.code) == (ResultKind.UNKNOWN, "running_title_unreadable") and unread.latches, unread
    console, _, _ = lossy([STARTED], boot_later=6, running=TEST_APP)
    held = launch(console, catch=True)
    assert (held.kind, held.code) == (ResultKind.UNKNOWN, "started_new_boot"), held
    console, _, _ = lossy([STARTED], boot_later=6, running=TEST_APP)
    assert launch(console, catch=False).kind is ResultKind.OK  # STATUS names the title: the launch happened


@pytest.mark.parametrize(("code", "name"), [(30, "no_catch"), (31, "ns"), (7, "not_found"), (6, "perm_off")])
def test_launch_done_with_error_is_failed_with_the_journals_code(lossy, code, name):
    console, _, _ = lossy([(DONE_ERROR, code)])
    result = launch(console, catch=True)
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, name, "op_query:done_error"), result


def test_launch_with_no_reconnect_is_unknown(lossy):
    console, _, _ = lossy([DONE_OK])
    with a_link(console) as lk:
        lk.client()  # the first connection (the one the command is lost on) is open
        console.busy_auths = 10**6  # every AUTH after it is BUSY: the settle can never ask
        result = lk.app_launch(TEST_APP, mode=0, catch=True, wait_ms=3000)
    assert result.kind is ResultKind.UNKNOWN and result.code in ("no_reconnect", "no_reconnect_in_budget") and result.latches, result


def test_close_done_ok_needs_the_title_gone_in_status(lossy):
    console, _, sent = lossy([DONE_OK], running=0)
    result = close(console)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "home_unproven") and result.latches and sent == [frames.T_APP_CLOSE], result
    console, _, _ = lossy([DONE_OK], running=TEST_APP)
    still = close(console)
    assert (still.kind, still.code) == (ResultKind.FAILED, "still_running"), still
    console, _, _ = lossy([DONE_OK], running=None)
    unread = close(console)
    assert unread.kind is ResultKind.UNKNOWN and unread.latches, unread


def test_close_started_is_asked_again_for_15_s_then_unknown(lossy):
    console, asked, _ = lossy([STARTED])
    result = close(console)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "started_timeout") and result.latches, result
    assert "15 s" in result.message and len(asked) >= 10
    console, asked, _ = lossy([STARTED])
    began = time.monotonic()
    close(console)
    assert 15 <= (time.monotonic() - began) * SCALE < 25  # 15 s, not the default 60 s


def test_close_started_on_a_newer_boot_is_unknown_home_unproven(lossy):
    console, _, _ = lossy([STARTED], boot_later=6)
    result = close(console)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "home_unproven") and result.latches and "HOME" in result.message, result


def test_close_started_on_a_newer_boot_needs_status_byte_94(lossy):
    """LF-6a step 4: a link restart bumps the boot count with the app still running: that is not "nothing runs"."""
    console, _, _ = lossy([STARTED], boot_later=6, running=TEST_APP)
    still = close(console)
    assert (still.kind, still.code) == (ResultKind.UNKNOWN, "started_new_boot") and still.latches, still
    console, _, _ = lossy([STARTED], boot_later=6, running=None)
    unread = close(console)
    assert (unread.kind, unread.code) == (ResultKind.UNKNOWN, "running_title_unreadable"), unread


def test_close_not_seen_and_done_error(lossy):
    console, _, _ = lossy([NOT_SEEN])
    assert close(console).code == "not_received"
    console, _, _ = lossy([(DONE_ERROR, 15)])
    assert (close(console).code) == "io"
