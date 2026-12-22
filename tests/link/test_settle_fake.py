"""The Link against the real console core (``fakeconsole``, built with clang, run as a subprocess): the byte layouts and the
rows of PLAN 9.3 that the core itself produces. The fake serves one connection at a time, so each test holds one role."""

import time

import pytest

from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from tests.link._shared import KEY
from tests.link.waitclock import WaitClock, wait_for_reply

FAST = 15  # the console's --fake-clock factor: its 60 s idle limit is then 4 real seconds without CPU for the test (0.6 at 100)


def open_link(fake, scale: float = 1.0) -> link.Link:
    return link.Link(link.LinkTarget("127.0.0.1", KEY, fake.port), clock=WaitClock(scale), io_timeout=10.0,
                     neutral_step=lambda: 3)  # M5-1 B1: an input DISARM needs a neutral step (here a no-op)


@pytest.fixture
def lk_for(fake):
    opened: list[link.Link] = []

    def make(*options: str, scale: float = 1.0):
        f = fake(*options)
        lk = open_link(f, scale)
        opened.append(lk)
        return f, lk

    yield make
    for lk in opened:
        lk.close()


def test_status_gives_boot_count_and_journal_line(lk_for):
    _, lk = lk_for()
    status = lk.client().status_info()
    assert status.boot_count >= 1 and status.job == 0
    op_id = lk.new_op_id()
    assert op_id[:4] == status.boot_count.to_bytes(4, "little") and len(op_id) == 16


def test_arm_and_disarm(lk_for):
    _, lk = lk_for("--arm")
    armed = lk.arm(3)
    assert armed.kind is ResultKind.OK, armed
    assert len(armed.value) == 2 and all(len(pair) == 2 for pair in armed.value)  # ((state, code), (state, code))
    disarmed = lk.arm(3, disarm=True)
    assert disarmed.kind is ResultKind.OK


def test_arm_without_the_platform_is_failed_unsupported(lk_for):
    _, lk = lk_for()
    result = lk.arm(1)
    assert result.kind is ResultKind.FAILED and result.proof == "console_reply"


def test_reboot_is_ok_only_with_boot_count_plus_one(lk_for):
    _, lk = lk_for(scale=100)
    before = lk.client().status_info().boot_count
    result = lk.reboot()
    assert (result.kind, result.proof) == (ResultKind.OK, "boot_count+1"), result
    assert lk.client().status_info().boot_count == before + 1


def test_reboot_with_a_running_title_needs_force(lk_for):
    _, lk = lk_for("--running-title", "0004000000123400", scale=100)
    refused = lk.reboot()
    assert refused.kind is ResultKind.FAILED and refused.code == "running_title"
    forced = lk.reboot(force=True)
    assert forced.kind is ResultKind.OK


def test_reboot_that_fails_is_never_ok_and_latches(lk_for):
    """The console says OK, journals done and then the reset call fails: the boot count stays, so no proof of a restart
    within 120 s (fake seconds): UNKNOWN, which latches. The 120 s run on the fast clock."""
    _, lk = lk_for("--reboot-fails", scale=100)
    before = lk.client().status_info().boot_count
    result = lk.reboot()
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "no_restart") and result.latches
    assert lk.client().status_info().boot_count == before


def test_journal_failure_is_failed_journal(lk_for):
    _, lk = lk_for("--fail-journal", scale=100)
    result = lk.reboot()
    assert result.kind is ResultKind.FAILED and result.code == "journal"


def test_self_remove_twice_the_second_is_not_found(lk_for):
    _, lk = lk_for()
    lk.new_op_id()
    lk.close_role(frames.ROLE_CONTROL)  # the fake serves one connection at a time: the bulk role needs the line free
    first = lk.self_remove()
    second = lk.self_remove()
    assert first.kind is ResultKind.OK, first
    assert (second.kind, second.code) == (ResultKind.FAILED, "not_found")


def test_op_query_of_an_unsent_op_is_not_seen_and_failed(lk_for):
    _, lk = lk_for("--arm")
    first = lk.new_op_id()
    done = link.Op(first, "ARM", frames.T_ARM)
    assert lk.run(done, frames.encode_arm(first, 1)).kind is ResultKind.OK  # moves the journal past its first line
    op_id = lk.new_op_id(fresh=True)
    op = link.Op(op_id, "ARM", frames.T_ARM)
    result = lk.settle(op)
    assert (result.kind, result.code, result.proof) == (ResultKind.FAILED, "not_received", "op_query:not_seen")


def test_op_made_on_an_empty_card_after_boot_1_is_unknown(lk_for):
    """The fake runs as boot 7 with an empty journal: lines of earlier boots are gone, so the id of an op that never arrived
    is `unknown` (journal.c: last == 0 and boot > 1 sets parse_failed). UNKNOWN latches. The boot-1 fresh card answers
    `not seen`: pinned in the C vector (host/test_journal.c, fresh_card_not_seen)."""
    _, lk = lk_for()
    op_id = lk.new_op_id()
    result = lk.settle(link.Op(op_id, "ARM", frames.T_ARM))
    assert (result.kind, result.code, result.proof) == (ResultKind.UNKNOWN, "op_unknown", "none") and result.latches, result


def test_op_query_of_a_done_op_is_done_ok(lk_for):
    f, lk = lk_for("--arm")
    op_id = lk.new_op_id()
    op = link.Op(op_id, "ARM", frames.T_ARM)
    assert lk.run(op, frames.encode_arm(op_id, 1)).kind is ResultKind.OK
    again = lk.settle(op)
    assert (again.kind, again.proof) == (ResultKind.OK, "op_query:done_ok")


def test_a_reply_lost_after_the_command_is_settled_by_op_query(lk_for):
    """Send ARM raw, never read the reply, close, then settle: the console ran it, so done ok."""
    _, lk = lk_for("--arm")
    client = lk.client()
    op_id = lk.new_op_id()
    client._send(frames.T_ARM, frames.encode_arm(op_id, 1))
    wait_for_reply(client)
    op = link.Op(op_id, "ARM", frames.T_ARM)
    result = lk.settle(op)  # closes the op's own connection first, then asks on a new one
    assert result.kind is ResultKind.OK and result.proof == "op_query:done_ok"


def test_a_command_while_another_is_outstanding_is_busy(lk_for):
    _, lk = lk_for("--arm", "--hash-s", "400", "--fake-clock", str(FAST), scale=FAST)
    client = lk.client()
    op_id = lk.new_op_id()
    client._send(frames.T_SELFTEST, frames.encode_selftest(op_id, frames.SELFTEST_FAKE_HASH, 400))
    second = lk.new_op_id()
    client._send(frames.T_ARM, frames.encode_arm(second, 1))
    seen = []
    while True:
        frame = client._recv()
        seen.append(frame)
        if frame.type == frames.T_ERR:
            assert client.error_of(frame).code == frames.ErrorCode.BUSY
            break


def test_long_job_with_progress_frames_ends_ok(lk_for):
    _, lk = lk_for("--hash-s", "300", "--fake-clock", str(FAST), scale=FAST)
    t0 = time.monotonic()
    result = lk.selftest(frames.SELFTEST_FAKE_HASH, 300)
    assert result.kind is ResultKind.OK, result
    assert time.monotonic() - t0 < 300  # it ends; the clock seconds are the console's own


def test_stalled_sd_call_over_120_s_is_closed_and_settled_unknown(lk_for):
    _, lk = lk_for("--stall-s", "240", "--fake-clock", str(FAST), scale=FAST)
    t0 = time.monotonic()
    result = lk.selftest(frames.SELFTEST_FAKE_STALL, 240)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "stalled") and result.latches, result
    assert time.monotonic() - t0 < 300  # it ends; "stalled" above is the 120 s rule


def test_drop_before_any_command_is_failed_nothing_sent(lk_for):
    """--drop-after-frame 2: the console closes after HELLO_R and AUTH_R, so STATUS (for the op id) never gets an answer."""
    _, lk = lk_for("--drop-after-frame", "2", scale=FAST)
    result = lk.selftest(frames.SELFTEST_FAKE_HASH, 5)
    assert result.kind is ResultKind.FAILED and result.code == "link_lost" and not result.latches


def test_drop_after_the_command_went_out_is_settled_by_op_query(lk_for):
    """--drop-after-frame 3: HELLO_R, AUTH_R, STATUS, then the connection is cut before the SELFTEST is answered. The op is
    asked about on a new connection (cut again after 3 frames: HELLO_R, AUTH_R and the answer)."""
    _, lk = lk_for("--drop-after-frame", "3", "--hash-s", "5", "--fake-clock", str(FAST), scale=FAST)
    result = lk.selftest(frames.SELFTEST_FAKE_HASH, 5, check=lambda _l: None)
    assert (result.kind, result.code, result.proof) == (ResultKind.UNKNOWN, "op_unknown", "none") and result.latches, result
