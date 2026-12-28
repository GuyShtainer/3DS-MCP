"""M9 "Extras" (PLAN 9.4): n3ds_preflight, n3ds_keep_awake, n3ds_quiet and n3ds_net_release over the scripted console, with a
fast clock. Every tool ends OK, REFUSED, FAILED or UNKNOWN, and an UNKNOWN latches. Throwaway keys, loopback addresses."""

import json
import struct
import time

import pytest

from tests.link.waitclock import WaitClock
from tests.link.scripted import Conn, status_payload
from tests.link.test_routing import KEY, SCALE, anyio_backend, det, make, rig_for  # noqa: F401 - fixtures
from threeds_mcp.link import client as link
from threeds_mcp.link import frames

pytestmark = pytest.mark.anyio

MB = 1024 * 1024


def ext_status(battery=80, charging=0, sd_free=4096 * MB, flags=0, boot=5) -> bytes:
    """An 82-byte STATUS: the 72 bytes plus battery, charging and SD free (PROTOCOL.md 8.1)."""
    return status_payload(boot=boot, flags=flags, tail={"battery_pct": battery, "charging": charging, "sd_free": sd_free})


def status_scenario(payload: bytes):
    return lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(payload)})


# ---- frames ---------------------------------------------------------------------------------------------------------
def test_status_tail_decodes_and_the_short_form_has_no_readings():
    full = frames.decode_status(ext_status(battery=55, charging=1, sd_free=7 * MB))
    assert (full.battery_pct, full.charging, full.sd_free) == (55, True, 7 * MB)
    assert frames.decode_status(ext_status(battery=0xFF)).battery_pct is None  # 0xFF: not readable
    assert frames.decode_status(ext_status(charging=0xFF)).charging is None  # S2: 0xFF is not "charging"
    assert frames.decode_status(ext_status(charging=0)).charging is False
    assert frames.decode_status(ext_status(sd_free=0xFFFFFFFFFFFFFFFF)).sd_free is None  # nit 3: all ones is not read
    assert frames.decode_status(ext_status(sd_free=0)).sd_free == 0
    short = frames.decode_status(status_payload())
    assert (short.battery_pct, short.charging, short.sd_free) == (None, None, None)
    assert short.carried == frozenset() and short.unread == frozenset()


@pytest.mark.parametrize("length", [72, 73, 74, 82, 119, 120])  # 121 to 135 is malformed (WO-3 N10)
def test_status_lengths_that_decode(length):
    payload = status_payload(tail={"stream": 1}, length=length) if length > 72 else status_payload()
    assert len(payload) == length
    status = frames.decode_status(payload)
    assert (status.boot_count, status.journal_line) == (5, 40)
    expected = {name for name, off, code, *_ in frames.STATUS_FIELDS if 72 + 0 < off + struct.calcsize("<" + code) <= length}
    assert status.carried == expected


@pytest.mark.parametrize("length", [0, 71, 75, 81, 100, 116])
def test_status_lengths_that_raise(length):
    base = status_payload(tail={"stream": 1})
    with pytest.raises(frames.FrameError):
        frames.decode_status(base[:length] if length <= len(base) else bytes(length))


def test_each_not_read_value_is_none_and_unread():
    status = frames.decode_status(status_payload(tail={"enc_core": 0xFF}))  # every other field is "not read"
    for name, *_ in frames.STATUS_FIELDS:
        if name == "staged_sha4":
            assert name in status.carried and getattr(status, name) is None
            continue
        assert getattr(status, name) is None and name in status.unread, name
    assert not status.anomalies


@pytest.mark.parametrize(
    ("field", "value", "anomaly"),
    [
        ("charging", 2, "charging_out_of_range"),
        ("battery_pct", 101, "battery_out_of_range"),
        ("permissions", 0x04, "permissions_out_of_range"),
        ("cpu_mhz", 500, "cpu_mhz_out_of_range"),
        ("input_arm", 3, "input_arm_out_of_range"),
        ("granted_folders", 17, "granted_folders_out_of_range"),
        ("quiet_ms_left", 3_600_001, "quiet_ms_left_out_of_range"),
        ("staged_sha4", b"\x00\x00\x00\x01", "staged_sha4_out_of_range"),  # non-zero while byte 113 is 0
    ],
)
def test_out_of_range_values_are_anomalies_not_errors(field, value, anomaly):
    """R-S4: bytes 72 and up that are out of range decode as not read and are named; the link stays up."""
    status = frames.decode_status(status_payload(tail={field: value, "stream": 0}))
    assert status.anomalies == (anomaly,)
    assert getattr(status, field) is None and field not in status.unread


def test_bytes_0_to_71_stay_strict():
    with pytest.raises(frames.FrameError):
        frames.decode_status(bytes(71))


def test_default_decoder_reads_the_82_byte_tail_without_any_switch():
    assert not hasattr(frames, "ACCEPT_PROPOSED_TAIL") and not hasattr(frames, "status_lengths")
    assert frames.decode_status(ext_status()).battery_pct == 80


def test_timer_payloads_and_limits():
    assert frames.encode_quiet(3_600_000) == struct.pack("<I", 3_600_000) and frames.encode_quiet(0) == bytes(4)
    assert frames.encode_keep_awake(30) == bytes([30, 0]) and frames.encode_keep_awake(0) == bytes(2)
    for call, bad in ((frames.encode_quiet, 3_600_001), (frames.encode_quiet, -1), (frames.encode_keep_awake, 31)):
        with pytest.raises(frames.FrameError):
            call(bad)


# ---- n3ds_preflight -------------------------------------------------------------------------------------------------
async def test_preflight_go(make, isolated_env):
    rig = rig_for(make(status_scenario(ext_status())), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith("OK") and "go" in text, text


@pytest.mark.parametrize(
    ("payload", "word"),
    [
        (ext_status(battery=29), "battery_low"),
        (ext_status(battery=0xFF), "battery_unreadable"),
        (ext_status(battery=10, charging=0xFF), "battery_unreadable"),  # S2: an unread charging byte must not turn a low battery into go
        (ext_status(sd_free=0xFFFFFFFFFFFFFFFF), "sd_unreadable"),
        (ext_status(sd_free=256 * MB - 1), "sd_low"),
        (ext_status(flags=1 << 1), "link_inert"),
        (ext_status(flags=1 << 2), "link_paused"),
        (status_payload(), "battery_not_reported"),  # the 72-byte STATUS of today's fork: no evidence, no go
        (status_payload(), "sd_not_reported"),  # nit r7
        (status_payload(tail={"battery_pct": 10}, length=73), "charging_not_reported"),  # a 73-byte STATUS with a low battery
        (status_payload(tail={"battery_pct": 10, "sd_free": 4096 * MB}, length=73), "charging_not_reported"),
        (ext_status(battery=101), "battery_out_of_range"),  # R-S4
        (ext_status(charging=2), "charging_out_of_range"),
        (status_payload(free_system=100, floor=200, tail={"battery_pct": 80, "charging": 0, "sd_free": 4096 * MB}), "system_low"),
        (status_payload(free_system=0xFFFFFFFF, floor=200, tail={"battery_pct": 80, "charging": 0, "sd_free": 4096 * MB}), "system_unread"),
        (status_payload(call_seconds=int(link.STALL_S) + 1, tail={"battery_pct": 80, "charging": 0, "sd_free": 4096 * MB}), "call_stalled"),
    ],
)
async def test_preflight_no_go_names_the_failed_check(make, isolated_env, payload, word):
    rig = rig_for(make(status_scenario(payload)), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith("REFUSED no_go") and word in text, text


def arm_status(input_arm: int, debugger_arm: int, battery: int = 80) -> bytes:
    """A STATUS that carries the two arm bytes (110 and 111) behind the preflight's own readings."""
    tail = {"battery_pct": battery, "charging": 0, "sd_free": 4096 * MB, "input_arm": input_arm, "debugger_arm": debugger_arm}
    return status_payload(tail=tail)


def read_now(text: str) -> tuple[str, str]:
    """The two arm readings in the data of a preflight reply."""
    data = json.loads(text[text.index("{") :])
    return data["input"], data["debugger"]


async def test_preflight_says_the_arm_state_of_the_status_it_just_read(make, isolated_env):
    """F1. Red when: the words come from a STATUS remembered earlier, or a byte that was not read shows as off."""
    served = [b""]
    rig = rig_for(make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(served[0])})), isolated_env)
    cases = [
        (arm_status(0, 0), "off", "off"),
        (arm_status(1, 2), "on (by hand)", "on (by the link)"),
        (arm_status(0xFF, 0xFF), "not reported", "not reported"),
        (status_payload(), "not reported", "not reported"),  # the 72-byte STATUS carries neither byte
    ]
    for payload, input_word, debugger_word in cases:
        served[0] = payload
        text = await rig.text("n3ds_preflight")
        assert f"read now: input {input_word}, debugger {debugger_word}" in text, text
        assert read_now(text) == (input_word, debugger_word), text


@pytest.mark.parametrize(
    ("payload", "head", "words"),
    [
        (arm_status(2, 0), "OK: preflight: go; read now: ", "input on (by the link), debugger off"),
        (arm_status(0, 0, battery=29), "REFUSED no_go: preflight: no-go: battery_low", "; read now: input off, debugger off"),
    ],
    ids=["armed_go", "low_battery_no_go"],
)
async def test_preflight_an_armed_input_is_no_new_verdict(make, isolated_env, payload, head, words):
    """F2. Red when: an armed input counts as a problem, or a no-go loses the words."""
    rig = rig_for(make(status_scenario(payload)), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith(head) and words in text, text


@pytest.mark.parametrize(
    ("payload", "head"), [(ext_status(boot=7), "OK"), (ext_status(battery=29, boot=9), "REFUSED no_go")]
)
async def test_preflight_data_carries_the_boot_count_for_ok_and_no_go(make, isolated_env, payload, head):
    """X9 (K7-1): ``boot_count`` is read from STATUS and rides in the data of a go and of a no-go (a recipe's drops_link
    compares it before and after the human's step)."""
    rig = rig_for(make(status_scenario(payload)), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith(head), text
    data = json.loads(text[text.index("{") :])
    assert data["boot_count"] == frames.decode_status(payload).boot_count


async def test_preflight_94_byte_status_battery_no_go_wording(make, isolated_env):
    """M1c-1: bytes 72 and 73 are 0xFF until the M2 glue fills them; the no-go says so in these words, and it is expected."""
    from tests.link.test_frames import vector

    payload = bytearray(vector("status_ok_94"))
    payload[72] = payload[73] = 0xFF
    rig = rig_for(make(status_scenario(bytes(payload))), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith("REFUSED no_go"), text
    assert "battery_unreadable: battery not read (this build may not read it yet)" in text, text
    assert not any(w in text for w in ("sd_unreadable", "sd_not_reported", "sd_low")), text


async def test_preflight_72_byte_status_names_both_missing_readings(make, isolated_env):
    rig = rig_for(make(status_scenario(status_payload())), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith("REFUSED no_go") and "battery_not_reported" in text and "sd_not_reported" in text, text


@pytest.mark.parametrize("payload", [ext_status(battery=30, sd_free=256 * MB), ext_status(battery=3, charging=1),
                                     status_payload(free_system=200, floor=200, tail={"battery_pct": 80, "charging": 0, "sd_free": 4096 * MB})])
async def test_preflight_edges_are_go(make, isolated_env, payload):
    rig = rig_for(make(status_scenario(payload)), isolated_env)
    assert (await rig.text("n3ds_preflight")).startswith("OK")


async def test_preflight_lost_status_is_failed_not_unknown(make, isolated_env):
    rig = rig_for(make(lambda conn: conn.serve({frames.T_STATUS: _drop})), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert text.startswith("FAILED") and "LATCH" not in text, text


async def test_preflight_with_a_latch_is_refused_by_the_gate_before_it_reads(make, isolated_env):
    console = make(status_scenario(ext_status()))
    rig = rig_for(console, isolated_env)
    rig.rig.guard.latch_reason = "an earlier UNKNOWN"
    text = await rig.text("n3ds_preflight")
    assert "REFUSED latch_set" in text, text
    assert console.connections == []  # nothing was sent


# ---- n3ds_keep_awake / n3ds_quiet -----------------------------------------------------------------------------------
def _drop(conn, frame):
    raise ConnectionError


def timer_scenario(ftype, seen, *, lose=0, err=None):
    """The console answers ``ftype``; the first ``lose`` of them are read and then the connection dies without a reply."""

    def handle(conn: Conn, frame):
        seen.append(frame.payload)
        if len(seen) <= lose:
            raise ConnectionError
        conn.err(*err) if err else conn.ok()

    return lambda conn: conn.serve({ftype: handle, frames.T_STATUS: lambda c, f: c.ok(status_payload())})


@pytest.mark.parametrize(
    ("tool", "args", "ftype", "wire"),
    [
        ("n3ds_keep_awake", {"minutes": 12}, frames.T_KEEP_AWAKE, bytes([12, 0])),
        ("n3ds_keep_awake", {"on": False}, frames.T_KEEP_AWAKE, bytes(2)),
        ("n3ds_quiet", {"seconds": 90}, frames.T_QUIET, struct.pack("<I", 90_000)),
        ("n3ds_quiet", {"seconds": 0}, frames.T_QUIET, bytes(4)),
    ],
)
async def test_timer_tools_send_the_wire_value_and_are_ok(make, isolated_env, tool, args, ftype, wire):
    seen = []
    rig = rig_for(make(timer_scenario(ftype, seen)), isolated_env)
    text = await rig.text(tool, **args)
    assert text.startswith("OK") and seen == [wire], text


@pytest.mark.parametrize(
    ("tool", "args"),
    [("n3ds_keep_awake", {"minutes": 31}), ("n3ds_keep_awake", {"minutes": 0}), ("n3ds_quiet", {"seconds": 3601}),
     ("n3ds_quiet", {"seconds": -1}), ("n3ds_net_release", {"minutes": 0}), ("n3ds_net_release", {"minutes": 61})],
)
async def test_bad_arguments_are_refused_and_send_nothing(make, isolated_env, tool, args):
    console = make(status_scenario(ext_status()))
    text = await rig_for(console, isolated_env).text(tool, **args)
    assert text.startswith("REFUSED bad_argument"), text
    assert console.connections == []


@pytest.mark.parametrize(("tool", "args", "ftype"), [("n3ds_keep_awake", {"minutes": 5}, frames.T_KEEP_AWAKE),
                                                      ("n3ds_quiet", {"seconds": 5}, frames.T_QUIET)])
async def test_console_error_is_failed_with_its_code(make, isolated_env, tool, args, ftype):
    seen = []
    rig = rig_for(make(timer_scenario(ftype, seen, err=(frames.ErrorCode.TOO_BIG, 5))), isolated_env)
    text = await rig.text(tool, **args)
    assert text.startswith("FAILED") and "too_big" in text and len(seen) == 1, text


@pytest.mark.parametrize(("tool", "args", "ftype"), [("n3ds_keep_awake", {"minutes": 5}, frames.T_KEEP_AWAKE),
                                                      ("n3ds_quiet", {"seconds": 5}, frames.T_QUIET)])
async def test_one_lost_reply_is_settled_by_the_resend(make, isolated_env, tool, args, ftype):
    seen = []
    rig = rig_for(make(timer_scenario(ftype, seen, lose=1)), isolated_env)
    text = await rig.text(tool, **args)
    assert text.startswith("OK") and "resent_ok" in text and len(seen) == 2 and seen[0] == seen[1], text


@pytest.mark.parametrize(("tool", "args", "ftype"), [("n3ds_keep_awake", {"minutes": 5}, frames.T_KEEP_AWAKE),
                                                      ("n3ds_quiet", {"seconds": 5}, frames.T_QUIET)])
async def test_two_lost_replies_are_unknown_and_latch(make, isolated_env, tool, args, ftype):
    seen = []
    rig = rig_for(make(timer_scenario(ftype, seen, lose=2)), isolated_env)
    text = await rig.text(tool, **args)
    assert "UNKNOWN link_unsettled" in text and "reply_lost_twice" in text and text.startswith("LATCH SET"), text
    assert "REFUSED latch_set" in await rig.text(tool, **args)  # until a human clears it


async def test_lost_reply_and_no_reconnect_is_unknown(make, isolated_env):
    seen = []
    inner = timer_scenario(frames.T_QUIET, seen, lose=1)
    rig = rig_for(make(lambda conn: inner(conn) if conn.index == 0 else None), isolated_env)
    text = await rig.text("n3ds_quiet", seconds=5)
    assert "UNKNOWN link_unsettled" in text and text.startswith("LATCH SET"), text


def lose_then(second, console_box, *, busy=0):
    """First connection: the command is read and the reply never comes. Later ones: ``second(conn, frame)``. ``busy`` AUTHs
    after the loss get ERR BUSY (the dead session still holds the role)."""
    seen = []

    def handle(conn: Conn, frame):
        seen.append(conn.index)
        if len(seen) == 1:
            console_box[0].busy_auths = busy
            raise ConnectionError
        second(conn, frame)

    return seen, lambda conn: conn.serve({frames.T_QUIET: handle, frames.T_STATUS: lambda c, f: c.ok(status_payload())})


async def test_lost_reply_then_busy_on_reconnect_then_ok_is_resent_ok(make, isolated_env):
    box = []
    seen, scenario = lose_then(lambda c, f: c.ok(), box, busy=3)
    box.append(make(scenario))
    rig = rig_for(box[0], isolated_env)
    text = await rig.text("n3ds_quiet", seconds=5)
    assert text.startswith("OK") and "resent_ok" in text and len(seen) == 2, text  # B1: BUSY is retried, not FAILED


async def test_lost_reply_then_inert_is_unknown_and_latches(make, isolated_env):
    box = []
    seen, scenario = lose_then(lambda c, f: c.err(frames.ErrorCode.INERT), box)
    box.append(make(scenario))
    rig = rig_for(box[0], isolated_env)
    text = await rig.text("n3ds_quiet", seconds=5)
    assert "UNKNOWN link_unsettled" in text and text.startswith("LATCH SET") and "reconnect_refused" in text, text


async def test_lost_reply_then_another_console_error_is_unknown_and_latches(make, isolated_env):
    box = []
    seen, scenario = lose_then(lambda c, f: c.err(frames.ErrorCode.TOO_BIG, 5), box)
    box.append(make(scenario))
    text = await rig_for(box[0], isolated_env).text("n3ds_quiet", seconds=5)
    assert "UNKNOWN link_unsettled" in text and text.startswith("LATCH SET"), text  # not FAILED: the first send may have run


async def test_lost_reply_then_not_paired_on_reconnect_is_unknown(make, isolated_env):
    box = []
    seen, scenario = lose_then(lambda c, f: c.err(frames.ErrorCode.NOT_PAIRED), box)
    box.append(make(scenario))
    text = await rig_for(box[0], isolated_env).text("n3ds_quiet", seconds=5)
    assert "UNKNOWN link_unsettled" in text and text.startswith("LATCH SET"), text  # not REFUSED nothing_sent


async def test_timer_60_s_of_silence_then_reconnect_is_ok_with_the_window_counted_from_the_loss(make, isolated_env):
    box = []

    seen = []

    def handle(conn: Conn, frame):
        seen.append(conn.index)
        if len(seen) == 1:
            box[0].busy_auths = 5  # five more clock seconds of BUSY after the 60 s of silence
            conn.hold(600)  # silent for longer than LOST_S; the Mac ends the wait
            raise ConnectionError
        conn.ok()

    box.append(make(lambda conn: conn.serve({frames.T_QUIET: handle, frames.T_STATUS: lambda c, f: c.ok(status_payload())})))
    rig = rig_for(box[0], isolated_env)
    clock = WaitClock(SCALE)
    start = clock.now()
    text = await rig.text("n3ds_quiet", seconds=5)
    assert text.startswith("OK") and "resent_ok" in text, text
    assert clock.now() - start >= link.LOST_S  # the 30 s reconnect window did not start before the loss


# ---- n3ds_net_release -----------------------------------------------------------------------------------------------
def release_scenario(seen, *, reply="ok", op_state=None, err=None, back=True):
    """NET_RELEASE: ``reply`` ok / lost; after it the console is away (no connection) unless ``back``, then OP_QUERY answers
    ``op_state``."""

    def handle(conn: Conn, frame):
        seen.append(frame.payload)
        if err:
            conn.err(*err)
        elif reply == "ok":
            conn.ok()
            raise ConnectionError  # the console closes everything
        else:
            raise ConnectionError

    def query(conn: Conn, frame):
        seen.append(("query", frame.payload))
        conn.ok(bytes([op_state]) if op_state != 3 else bytes([3, 0, 0]))

    table = {frames.T_NET_RELEASE: handle, frames.T_OP_QUERY: query, frames.T_STATUS: lambda c, f: c.ok(status_payload())}

    def scenario(conn: Conn):
        if conn.index > 0 and not back:
            return
        conn.serve(table)

    return scenario


async def test_net_release_ok_sends_minutes_and_redetects_later(make, isolated_env):
    seen = []
    rig = rig_for(make(release_scenario(seen)), isolated_env)
    text = await rig.text("n3ds_net_release", minutes=3)
    assert text.startswith("OK"), text
    assert seen[0][16:] == struct.pack("<H", 3) and len(seen) == 1
    assert rig.table.describe()["redetect_due"]  # the console is away: the next call looks for the fork again


async def test_net_release_lost_reply_is_settled_by_op_query_after_the_time(make, isolated_env):
    seen = []
    rig = rig_for(make(release_scenario(seen, reply="lost", op_state=frames.OpState.DONE_OK)), isolated_env)
    text = await rig.text("n3ds_net_release", minutes=1)
    assert text.startswith("OK") and "op_query:done_ok" in text, text
    assert seen[1][0] == "query" and seen[1][1] == seen[0][:16]  # asked about the same op id


async def test_net_release_cancelled_is_failed(make, isolated_env):
    rig = rig_for(make(release_scenario([], reply="lost", op_state=frames.OpState.CANCELLED)), isolated_env)
    text = await rig.text("n3ds_net_release", minutes=1)
    assert text.startswith("FAILED") and "cancelled" in text, text


async def test_net_release_never_back_is_unknown_and_latches_after_minutes_plus_60_s(make, isolated_env):
    rig = rig_for(make(release_scenario([], reply="lost", back=False)), isolated_env)
    clock = WaitClock(SCALE)
    start = clock.now()
    text = await rig.text("n3ds_net_release", minutes=2)
    assert "UNKNOWN link_unsettled" in text and "no_reconnect" in text and text.startswith("LATCH SET"), text
    assert clock.now() - start >= 2 * 60 + 60 - 5  # it waited the minutes plus a minute, in clock seconds


async def test_net_release_console_error_is_failed(make, isolated_env):
    rig = rig_for(make(release_scenario([], err=(frames.ErrorCode.BUSY, 0))), isolated_env)
    text = await rig.text("n3ds_net_release", minutes=1)
    assert text.startswith("FAILED") and "busy" in text, text


# ---- routing --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tool", ["n3ds_preflight", "n3ds_keep_awake", "n3ds_quiet", "n3ds_net_release"])
async def test_stock_route_refuses_and_sends_nothing(make, isolated_env, tool):
    console = make(status_scenario(ext_status()))
    rig = rig_for(console, isolated_env, detection=det("stock", "unreachable"))
    args = {"minutes": 1} if tool == "n3ds_net_release" else {}
    text = await rig.text(tool, **args)
    assert text.startswith("REFUSED link_unreachable") and console.connections == [], text


@pytest.mark.parametrize("tool", ["n3ds_keep_awake", "n3ds_quiet", "n3ds_net_release"])
async def test_missing_capability_bit_is_refused(make, isolated_env, tool):
    console = make(status_scenario(ext_status()))
    rig = rig_for(console, isolated_env, detection=det("link", caps=0b11))  # bit 2 clear
    text = await rig.text(tool, **({"minutes": 1} if tool == "n3ds_net_release" else {}))
    assert text.startswith("REFUSED link_unsupported") and console.connections == [], text


# ---- the real console core (fakeconsole): byte layouts and its own limits -----------------------------------------------
async def test_net_release_60_never_back_is_unknown_inside_the_1800_s_budget(make, isolated_env):
    rig = rig_for(make(release_scenario([], reply="lost", back=False)), isolated_env)
    clock = WaitClock(SCALE)
    start = clock.now()
    text = await rig.text("n3ds_net_release", minutes=60)
    elapsed = clock.now() - start
    assert "UNKNOWN link_unsettled" in text and "no_reconnect_in_budget" in text and text.startswith("LATCH SET"), text
    assert elapsed < 1800, elapsed  # the protocol window is 3,660 s; the tool's budget ends it first, as UNKNOWN (S3)
    assert elapsed > 1500, elapsed


def test_budgets_of_the_link_tools_hold_the_worst_case():
    from threeds_mcp.server.linktools import NET_RELEASE_BUDGET_CAP_S, TIMER_BUDGET, _net_release_budget

    assert TIMER_BUDGET.deadline_s >= 2 * link.LOST_S + link.RECONNECT_S  # two silent calls and the reconnect between
    assert _net_release_budget({"minutes": 1}).deadline_s == 60 + 60 + 45
    assert _net_release_budget({"minutes": 60}).deadline_s == NET_RELEASE_BUDGET_CAP_S
    assert _net_release_budget({"minutes": "x"}).deadline_s == 105  # a bad argument is refused later, by the tool


def test_the_console_core_accepts_quiet_and_keep_awake_and_net_release(fake):
    from tests.link.test_settle_fake import open_link

    lk = open_link(fake(), 1.0)
    try:
        assert lk.quiet(1500).kind is link.ResultKind.OK
        assert lk.quiet(0).kind is link.ResultKind.OK
        assert lk.keep_awake(30).kind is link.ResultKind.OK
        assert lk.keep_awake(0).kind is link.ResultKind.OK
        assert lk.quiet(3_600_001).code == "bad_request" and lk.keep_awake(31).code == "bad_request"  # refused on the Mac
        assert lk.net_release(0).code == "bad_request" and lk.net_release(61).code == "bad_request"
    finally:
        lk.close()


async def test_preflight_unread_battery_says_this_build_may_not_read_it_yet(make, isolated_env):
    """nit r2-8c: bytes 72/73 carried as 0xFF (a build that never tries) read as 'not read', not as a broken battery."""
    rig = rig_for(make(status_scenario(ext_status(battery=0xFF))), isolated_env)
    text = await rig.text("n3ds_preflight")
    assert "battery_unreadable" in text and "not read (this build may not read it yet)" in text, text
