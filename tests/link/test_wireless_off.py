"""WO-3: ``n3ds_wireless_off`` and the Mac side of RADIO_OFF (WIRELESS-OFF.md 26.10, rows M1 to M23, and the L1 note of WO-1's look).
A scripted console that goes off the air for a few real milliseconds (the fast clock makes that minutes), a fast clock, throwaway keys,
loopback addresses."""

import json
import struct
import time
import types

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.scripted import Conn, status_payload
from tests.link.test_routing import CAPS_ALL, KEY, SCALE, Console, anyio_backend, closed_port, det, make  # noqa: F401 - fixtures
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_RADIO_OFF
from threeds_mcp.server import linktools, radiorecord, radioreport
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.linktools import build_link_tools
from threeds_mcp.server.radiorecord import Record, build_radio_gate
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
CAPS = CAPS_ALL | 1 << CAP_RADIO_OFF
NONE_MS = 0xFFFFFFFF
FIELDS = {name: (off, code) for name, off, code, *_ in frames.STATUS_FIELDS + frames.RADIO_FIELDS}


def radio_status(boot=5, job=0, input_arm=0, debugger_arm=0, stream=0, end=0, count=7, off_ms=NONE_MS) -> bytes:
    """A 136-byte STATUS (the 120-byte table, bytes 120 to 129 filler, then the radio bytes 130 to 135)."""
    out = bytearray(status_payload(boot=boot, job=job, length=136))
    for name, value in (("input_arm", input_arm), ("debugger_arm", debugger_arm), ("stream", stream), ("radio_end", end),
                        ("radio_count", count), ("radio_ms", off_ms)):
        off, code = FIELDS[name]
        struct.pack_into("<" + code, out, off, value)
    return bytes(out)


class FakeRadio:
    """What the console does with RADIO_OFF: it answers, closes every connection, stays off the air ``off_real`` real seconds, and
    then says how it ended in STATUS bytes 130 to 135 and in OP_QUERY."""

    def __init__(self, *, off_real=0.3, lose=False, end=1, count=8, off_ms=9000, op_state=2, op_code=0, boot=5, boot_after=5, stops=0,
                 err=None, never_back=False, pre=None, arm_lost=False, op_unknown_for_others=False) -> None:
        self.__dict__.update(locals())
        self.pre = pre or {}
        self.off_at: float | None = None
        self.seen_op: bytes | None = None
        self.wire: list[object] = []
        self.arms: list[int] = []
        self.radio_payloads: list[bytes] = []

    def down(self) -> bool:
        if self.off_at is None:
            return False
        return self.never_back or time.monotonic() < self.off_at + self.off_real

    def status(self) -> bytes:
        if self.off_at is None:
            return radio_status(boot=self.boot, **self.pre)
        return radio_status(boot=self.boot_after, end=self.end, count=self.count, off_ms=self.off_ms)

    def scenario(self, conn: Conn) -> None:
        def record(ftype, fn):
            def handler(c, f):
                self.wire.append(ftype)
                fn(c, f)
            return handler

        def off(c, f):
            self.radio_payloads.append(f.payload)
            if self.err is not None:
                c.err(*self.err)
                return
            self.seen_op = f.payload[:16]
            self.off_at = time.monotonic()
            if not self.lose:
                c.ok(struct.pack("<IB3x", struct.unpack_from("<I", f.payload, 16)[0], self.stops))
            raise ConnectionError  # the console closes every connection

        def query(c, f):
            if f.payload[:16] == self.seen_op:
                c.ok(bytes([self.op_state]) + (struct.pack("<H", self.op_code) if self.op_state == 3 else b""))
            else:
                c.ok(bytes([5 if self.op_unknown_for_others else 0]))

        def arm(c, f):
            self.arms.append(f.payload[16])
            if self.arm_lost:
                raise ConnectionError
            bit = f.payload[16]
            c.ok(struct.pack("<BiBi", 1 if bit & 1 else 0, 0, 1 if bit & 2 else 0, 0))

        conn.serve({frames.T_STATUS: record(frames.T_STATUS, lambda c, f: c.ok(self.status())), frames.T_RADIO_OFF: record(frames.T_RADIO_OFF, off),
                    frames.T_OP_QUERY: record(frames.T_OP_QUERY, query), frames.T_ARM: arm})


class RadioConsole(Console):
    def __init__(self, radio: FakeRadio, **kw) -> None:
        self.radio = radio
        super().__init__(KEY, radio.scenario, caps=CAPS, **kw)

    def _hello(self, conn):
        if self.radio.down():
            raise ConnectionError  # off the air: the connection closes in the handshake
        super()._hello(conn)


class RadioRig:
    def __init__(self, radio, directory, make, *, wall=time.time, gate_port=None, caps=CAPS) -> None:
        self.radio, self.directory = radio, directory
        self.console = RadioConsole(radio)
        self.table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
        self.table.refresh()
        target = link.LinkTarget("127.0.0.1", KEY, self.console.port)
        self.links: list[link.Link] = []

        def factory(t):
            lk = link.Link(t, clock=link.Clock(SCALE), io_timeout=10.0, neutral_step=lambda: radio.wire.append("neutral"))
            self.links.append(lk)
            return lk

        self.factory = factory
        specs = build_link_tools(self.table, link_target=lambda: target, link_factory=factory, radio_directory=lambda: directory)
        self.screen = make_screen_rig(directory, extra_specs=specs)
        self.gate = self.screen.harness.gate
        where = link.LinkTarget("127.0.0.1", KEY, gate_port or self.console.port)
        self.gate.radio = build_radio_gate(self.table, lambda: directory, target=lambda: where, factory=factory, wall=wall)

    async def text(self, tool, **kw):
        return await self.screen.text(tool, **kw)

    def record(self):
        return radiorecord.read_record(self.directory)


@pytest.fixture
def rig(isolated_env):
    made = []

    def build(radio, **kw):
        r = RadioRig(radio, isolated_env, None, **kw)
        made.append(r)
        return r

    yield build
    for r in made:
        r.console.stop()


# ---- frames ---------------------------------------------------------------------------------------------------------
def test_radio_off_frame_and_reply_round_trip():
    body = frames.encode_radio_off(bytes(16), 10)
    assert len(body) == 20 and struct.unpack_from("<I", body, 16)[0] == 10
    assert frames.decode_radio_off_reply(struct.pack("<IB3x", 77, 7)) == (77, 7)
    for bad in (9, 1_209_601):
        with pytest.raises(frames.FrameError):
            frames.encode_radio_off(bytes(16), bad)
    with pytest.raises(frames.FrameError):
        frames.decode_radio_off_reply(struct.pack("<IB3x", 1, 0x10))  # a reserved bit set
    with pytest.raises(frames.FrameError):
        frames.decode_radio_off_reply(bytes(7))


def test_status_136_reads_the_radio_bytes_only_with_the_capability():
    payload = radio_status(end=1, count=9, off_ms=1234)
    on = frames.decode_status(payload, radio=True)
    assert (on.radio_end, on.radio_count, on.radio_ms) == (1, 9, 1234) and {"radio_end", "radio_count", "radio_ms"} <= on.carried
    off = frames.decode_status(payload)
    assert off.radio_end is None and "radio_end" not in off.carried
    short = frames.decode_status(radio_status()[:120], radio=True)
    assert short.radio_count is None


# ---- M1, M4: the happy path and an early hand-on ------------------------------------------------------------------------
async def test_m1_happy_path_wait_true(rig):
    radio = FakeRadio(stops=0)
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("OK"), text
    assert "ended by timer" in text and "9.0" in text and "asked_s" in text and "rearmed" in text, text
    assert r.record() is None  # wait=true: the record is gone when the call returns
    assert read_latch(r.directory) is None
    assert radio.radio_payloads and struct.unpack_from("<I", radio.radio_payloads[0], 16)[0] == 10


async def test_m4_an_early_hand_on(rig):
    r = rig(FakeRadio(end=2, off_ms=4000))
    text = await r.text("n3ds_wireless_off", seconds=60)
    assert text.startswith("OK") and "ended by hand" in text and "by hand" in text, text


# ---- M2, M3, M16, M21, M5, M15: what OP_QUERY and the status say -----------------------------------------------------------------
async def test_m2_a_lost_reply_settled_by_the_op_query_and_the_count(rig):
    r = rig(FakeRadio(lose=True))
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("OK") and "ended by timer" in text, text


@pytest.mark.parametrize("state", [0, 4])
async def test_m3_not_received_is_failed(rig, state):
    r = rig(FakeRadio(lose=True, op_state=state))
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("FAILED") and "not_received" in text, text
    assert read_latch(r.directory) is None


async def test_m16_op_unknown_is_unknown_and_latched(rig):
    r = rig(FakeRadio(op_state=5))
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert "UNKNOWN" in text and text.startswith("LATCH SET"), text


async def test_off_count_that_did_not_move_is_unknown(rig):
    r = rig(FakeRadio(count=7))  # the pre-read says 7: "one higher" is not seen
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert "UNKNOWN" in text and "off_unconfirmed" in text, text


async def test_m5_a_reboot_during_the_off_is_failed_and_rearms(rig):
    radio = FakeRadio(boot_after=6, end=5, stops=6, op_state=0)
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("FAILED") and "cut_by_reboot" in text, text
    assert radio.arms == [1, 2], radio.arms  # the re-arm ran, one ARM per bit
    assert read_latch(r.directory) is None


@pytest.mark.parametrize("end", [7, 8, 4])
async def test_m15_done_io_rearms_what_was_disarmed_with_the_words(rig, end):
    io = int(frames.ErrorCode.IO)
    radio = FakeRadio(end=end, count=7, stops=2, op_state=3, op_code=io)
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("FAILED") and "radio_off_failed" in text, text
    assert radio.arms == [1]
    assert radioreport.FAILED_WORDS[end] in text or end == 4 and "did not take" in text


@pytest.mark.parametrize("end", [7, 8, 9, 4, 3])
def test_m21_done_io_uses_the_words_of_byte_130_and_busy_the_generic_words(end):
    asked = radioreport.Asked(10, bytes(16), 5, 0, 7, 0)
    st = frames.decode_status(radio_status(end=end, count=7), radio=True)
    io = radioreport.classify(asked, link.RadioFacts(st, frames.OpState.DONE_ERROR, int(frames.ErrorCode.IO), 12.0))
    assert io.cls == "FAILED" and radioreport.FAILED_WORDS[end] in io.text
    busy = radioreport.classify(asked, link.RadioFacts(st, frames.OpState.DONE_ERROR, int(frames.ErrorCode.BUSY), 12.0))
    assert radioreport.BUSY_WORDS in busy.text


def test_b1_the_core_backstop_done_0xfe_is_unknown_never_failed():
    asked = radioreport.Asked(10, bytes(16), 5, 0, 7, 0)
    st = frames.decode_status(radio_status(end=0, count=7), radio=True)
    v = radioreport.classify(asked, link.RadioFacts(st, frames.OpState.DONE_ERROR, 0xFE, 40.0))
    assert v.cls == "UNKNOWN" and v.code == "radio_backstop", v
    assert radioreport.classify(asked, link.RadioFacts(st, frames.OpState.DONE_ERROR, int(frames.ErrorCode.IO), 40.0)).cls == "FAILED"


async def test_b1_a_backstop_done_reaches_the_tool_as_unknown_and_latched(rig):
    r = rig(FakeRadio(end=0, count=7, op_state=3, op_code=0xFE))
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert "UNKNOWN" in text and text.startswith("LATCH SET") and "FAILED" not in text.split("\n")[0], text


def test_the_report_kinds_by_state():
    asked = radioreport.Asked(10, bytes(16), 5, 0, 7, 2)
    ok_status = frames.decode_status(radio_status(end=1, count=8, off_ms=9000), radio=True)
    good = radioreport.classify(asked, link.RadioFacts(ok_status, frames.OpState.DONE_OK, 0, 12.0))
    assert good.cls == "OK" and good.data["ended_by"] == "timer" and good.data["off_ms"] == 9000 and good.data["stopped"] == ["input"]
    assert radioreport.classify(asked, link.RadioFacts(ok_status, frames.OpState.STARTED, 0, 12.0)).cls == "UNKNOWN"
    assert radioreport.classify(asked, link.RadioFacts(ok_status, None, 0, 12.0)).code == "cut_by_reboot"


# ---- M6, M7: no return, and a re-arm that comes back UNKNOWN ------------------------------------------------------------------
async def test_m6_no_return_is_unknown_latched_with_the_words(rig):
    r = rig(FakeRadio(never_back=True))
    started = time.monotonic()
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert time.monotonic() - started < 20
    assert "UNKNOWN" in text and text.startswith("LATCH SET") and "no_return" in text, text
    assert text.index("by hand") < text.index("menu"), text  # the hand-off first, the open menu second
    assert r.record() is None


async def test_m7_an_arm_that_is_unknown_makes_the_whole_result_unknown(rig):
    radio = FakeRadio(stops=2, arm_lost=True, op_unknown_for_others=True)
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert "UNKNOWN" in text and text.startswith("LATCH SET"), text


# ---- M8, M11, L1: the console's refusals ---------------------------------------------------------------------------------------
async def test_m8_busy_by_a_job_in_the_pre_read_is_refused_and_nothing_is_sent(rig):
    radio = FakeRadio(pre={"job": 2})
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("REFUSED busy") and "bulk job" in text, text
    assert frames.T_RADIO_OFF not in radio.wire and radio.off_at is None  # L1: the off stays out while a job runs
    assert r.record() is None and read_latch(r.directory) is None


@pytest.mark.parametrize("detail", [0x1D01, 0x1D02, 0x1D03, 0x1D05])
async def test_m8_m11_busy_replies_carry_the_words(rig, detail):
    radio = FakeRadio(err=(int(frames.ErrorCode.BUSY), detail))
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("REFUSED busy") and radioreport.BUSY_REPLY_WORDS[detail] in text, text
    assert r.record() is None and radio.arms == []
    assert read_latch(r.directory) is None


async def test_the_mac_does_not_refuse_on_its_own_from_bytes_110_and_111(rig):
    radio = FakeRadio(pre={"input_arm": 1, "debugger_arm": 1})  # started by hand
    r = rig(radio)
    assert (await r.text("n3ds_wireless_off", seconds=10)).startswith("OK")  # only the console says no (M11)


async def test_an_io_error_means_the_note_was_not_written(rig):
    r = rig(FakeRadio(err=(int(frames.ErrorCode.IO), 0)))
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("FAILED") and "radio_off_failed" in text, text
    assert r.record() is None


# ---- M9: wait=false -----------------------------------------------------------------------------------------------------------
async def test_m9_wait_false_is_ok_at_the_reply_and_keeps_the_record(rig):
    radio = FakeRadio(off_real=5.0)
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert text.startswith("OK") and "until about" in text, text
    rec = r.record()
    assert rec is not None and rec.op_id == radio.seen_op.hex() and rec.asked_s == 100 and rec.pre == (0, 7)
    assert set(json.loads((r.directory / "radio-off.json").read_text())) == {"until", "asked_s", "written", "op_id", "boot", "pre"}
    assert rec.until - rec.written == pytest.approx(100 + linktools.RETURN_WINDOW_S, abs=2)


async def test_m9_wait_false_with_a_lost_reply_gets_one_quick_try_then_unknown(rig):
    r = rig(FakeRadio(lose=True, never_back=True))
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert "UNKNOWN" in text and "no_return" in text and text.startswith("LATCH SET"), text


async def test_m9_wait_false_with_a_lost_reply_and_a_started_op_is_unknown_still_started(rig):
    r = rig(FakeRadio(lose=True, op_state=1, off_real=0.01))  # S2: "started" with the link up is not an agreement
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert "UNKNOWN" in text and "still_started" in text and text.startswith("LATCH SET"), text


@pytest.mark.parametrize(("kw", "word"), [({}, "OK"), ({"end": 4}, "off_unconfirmed"), ({"count": 7}, "off_unconfirmed")])
async def test_m9_wait_false_with_a_lost_reply_and_a_done_ok_is_checked_in_full(rig, kw, word):
    r = rig(FakeRadio(lose=True, op_state=2, off_real=0.01, **kw))  # end 4: "not confirmed"; count 7: the count did not move
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert text.startswith("OK") if word == "OK" else "UNKNOWN" in text and word in text, text


# ---- M10, M12: arguments and the capability --------------------------------------------------------------------------------------
async def test_m10_arguments_and_the_budget(rig):
    radio = FakeRadio()
    r = rig(radio)
    for seconds, wait in ((1_209_601, False), (9, True), (linktools.WAIT_LONGEST_S + 10, True), (1501, True)):
        text = await r.text("n3ds_wireless_off", seconds=seconds, wait=wait)
        assert text.startswith("REFUSED bad_argument"), (seconds, text)
    assert "use wait=false above" in await r.text("n3ds_wireless_off", seconds=1501)
    assert radio.wire == []  # nothing was sent
    assert linktools.WAIT_LONGEST_S == 1500 and linktools.REARM_ALLOWANCE_S == 80
    longest = linktools._wireless_off_budget({"seconds": linktools.WAIT_LONGEST_S, "wait": True})
    assert longest.deadline_s <= linktools.NET_RELEASE_BUDGET_CAP_S
    assert linktools._wireless_off_budget({"seconds": 1_209_600, "wait": True}).deadline_s <= linktools.NET_RELEASE_BUDGET_CAP_S
    assert linktools._wireless_off_budget({"seconds": 1_209_600, "wait": False}) == linktools.TIMER_BUDGET


async def test_m12_status_shows_the_last_off(rig):
    r = rig(FakeRadio())
    assert (await r.text("n3ds_wireless_off", seconds=10)).startswith("OK")
    shown = r.table.describe()
    assert shown["radio_last"]["ended_by"] == "timer" and shown["radio_last"]["off_ms"] == 9000 and shown["radio_off_count"] == 8, shown


async def test_m12_an_old_console_is_refused_without_sending(rig):
    old = rig(FakeRadio(), caps=CAPS_ALL)
    text = await old.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("REFUSED") and "unsupported" in text, text
    assert old.radio.wire == []
    old.table.note_status(frames.decode_status(radio_status()))
    assert old.table.describe()["radio"] == "not on this console"


# ---- M13, M17, M18, M23: the record and the gate -----------------------------------------------------------------------------------
def write(r, until, wall=None, op=None):
    """A record. By default it was written long enough ago (30 s) for the gate to try (S1 keeps it away for the first 10 s)."""
    written = min(until - 100, time.time() - 30) if wall is None else wall
    radiorecord.write_record(r.directory, Record(until, 100, written, (op or bytes(16)).hex(), 5, (0, 7)))


async def test_m13_during_a_known_off_another_console_tool_is_refused_by_one_connect_only_try(rig):
    r = rig(FakeRadio(), gate_port=closed_port())
    write(r, time.time() + 600)
    text = await r.text("n3ds_status")
    assert "Wi-Fi off by MCP until about" in text and "unreachable" in text, text  # M23
    refused = await r.text("n3ds_wireless_off", seconds=10)
    assert refused.startswith("REFUSED link_unreachable") and "radio_off" in refused and "until about" in refused, refused
    assert r.console.connections == []  # nothing was sent, AUTH never reached
    assert read_latch(r.directory) is None and r.record() is not None  # no latch, the record stays


async def test_m17_a_pass_before_the_end_deletes_the_record_and_the_tool_runs(rig):
    r = rig(FakeRadio())  # the console answers the connect
    write(r, time.time() + 600)
    assert (await r.text("n3ds_wireless_off", seconds=10)).startswith("OK")
    assert r.record() is None


async def test_m18_a_second_server_sees_the_record_and_a_past_record_is_dropped(rig):
    first = rig(FakeRadio(), gate_port=closed_port())
    write(first, time.time() + 600)
    where = link.LinkTarget("127.0.0.1", KEY, closed_port())
    table = RouteTable(lambda: det(caps=CAPS), lambda: 0.0)  # a new server: a new RouteTable, the same state dir
    second = build_radio_gate(table, lambda: first.directory, target=lambda: where, factory=first.factory)
    refused = await second.check()
    assert refused is not None and "until about" in refused.text
    write(first, time.time() - 5)
    assert await second.check() is None and first.record() is None  # past its end: dropped, the tool runs as normal


class Spy:
    """Stands in for ``console.run.record``: keeps every transcript entry."""

    def __init__(self) -> None:
        self.entries: list[dict] = []

    def __call__(self, entry) -> None:
        self.entries.append(dict(entry))


async def test_m23_an_unknown_settle_latches_and_refuses_the_tool_that_triggered_it(rig, monkeypatch):
    radio = FakeRadio(op_state=5, off_real=0.0)  # the console cannot say what became of the off
    r = rig(radio, wall=lambda: time.time() + 30)
    spy = Spy()
    monkeypatch.setattr(r.gate.console.run, "record", spy)
    assert (await r.text("n3ds_wireless_off", seconds=10, wait=False)).startswith("OK")
    assert r.record() is not None  # wait=false keeps it
    text = await r.text("n3ds_preflight")
    assert text.startswith("LATCH SET") and "latch_set" in text and "cannot say what became of the off" in text, text
    assert r.record() is None  # settled (UNKNOWN is latched, not forgotten)
    assert "latch_set" in await r.text("n3ds_wireless_off", seconds=10)
    lines = [e for e in spy.entries if e["tool"] == "radio_settle"]  # the settle's frames have their own transcript line
    assert len(lines) == 1 and lines[0]["class"] == "UNKNOWN" and lines[0]["reason"] == "op_unknown", spy.entries


async def test_m23_an_ok_settle_ends_the_record_and_n3ds_status_shows_it_once(rig, monkeypatch):
    r = rig(FakeRadio(off_real=0.0), wall=lambda: time.time() + 30)
    spy = Spy()
    monkeypatch.setattr(r.gate.console.run, "record", spy)
    assert (await r.text("n3ds_wireless_off", seconds=10, wait=False)).startswith("OK")
    text = await r.text("n3ds_preflight")
    assert "radio_off" not in text and "latch_set" not in text, text  # the gate let the tool run
    assert r.record() is None and read_latch(r.directory) is None
    assert [e["class"] for e in spy.entries if e["tool"] == "radio_settle"] == ["OK"]
    shown = await r.text("n3ds_status")
    assert "last_off" in shown and "ended OK" in shown, shown
    assert "last_off" not in await r.text("n3ds_status")


async def test_m23_a_settle_that_cannot_connect_keeps_the_record_and_refuses_with_the_off_words(rig, monkeypatch):
    r = rig(FakeRadio(), gate_port=closed_port(), wall=lambda: time.time() + 30)
    monkeypatch.setattr(r.gate.radio, "_connect", lambda host, port: True)  # the connect try passes, the settle's own connection does not
    write(r, time.time() + 600)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("REFUSED link_unreachable") and "until about" in text, text
    assert r.record() is not None and read_latch(r.directory) is None


async def test_b1_n3ds_status_sends_no_frame_and_keeps_the_record(rig):
    radio = FakeRadio()
    r = rig(radio, wall=lambda: time.time() + 30)
    write(r, time.time() + 600)
    text = await r.text("n3ds_status")
    assert "settles the off" in text, text
    assert radio.wire == [] and r.record() is not None  # the connect-only try, no AUTH, no STATUS, no OP_QUERY


async def test_s1_a_connect_that_passes_within_10_s_of_the_record_is_not_a_return(rig, monkeypatch):
    radio = FakeRadio(never_back=True)
    radio.off_at = time.monotonic()  # the console drains its sessions: it accepts a connect and then closes it
    r = rig(radio)
    tries = []
    real = r.gate.radio._connect
    monkeypatch.setattr(r.gate.radio, "_connect", lambda h, p: tries.append(1) or real(h, p))
    lost = []
    monkeypatch.setattr(r.table, "mark_lost", lambda why: lost.append(why))
    write(r, time.time() + 600, wall=time.time() - 2)
    refused = await r.gate.radio.check()
    assert refused is not None and "until about" in refused.text and tries == [] and lost == []  # not even a try
    assert r.record() is not None and radio.wire == []
    section = await r.gate.radio.status_section()
    assert section["unreachable"] is True and tries == []
    write(r, time.time() + 600, wall=time.time() - 30)  # past the 10 s: now the try is made (and it passes the connect, then the settle)
    await r.gate.radio.check()
    assert tries == [1]


# ---- M14, M19, M20, M22 ---------------------------------------------------------------------------------------------------------------
async def test_m14_the_first_try_is_at_t0_plus_10_never_before(rig):
    clock = link.Clock(SCALE)
    radio = FakeRadio(off_real=0.0)
    r = rig(radio)
    stamps = []
    original = link.Link.client

    def spy(self, role=frames.ROLE_CONTROL):
        stamps.append(self.clock.now())
        return original(self, role)

    link.Link.client = spy
    try:
        sent = None
        lk = r.factory(link.LinkTarget("127.0.0.1", KEY, r.console.port))
        sent = lk.radio_off(60, 300.0)
        assert isinstance(sent, link.RadioOffSent)
        before = len(stamps)
        lk.radio_wait(sent, 60, budget_s=300.0)
    finally:
        link.Link.client = original
    assert stamps[before] >= sent.t0 + 10 - 0.5, (stamps[before], sent.t0)
    del clock


async def test_m19_m20_the_neutral_step_comes_before_the_frame_and_the_pre_read_is_the_base(rig):
    radio = FakeRadio(pre={"input_arm": 2})
    r = rig(radio)
    assert (await r.text("n3ds_wireless_off", seconds=10)).startswith("OK")
    assert radio.wire[:3] == [frames.T_STATUS, "neutral", frames.T_RADIO_OFF], radio.wire[:4]
    assert r.record() is None


async def test_m22_the_budget_ends_before_the_second_arm(rig, monkeypatch):
    radio = FakeRadio(stops=6)
    r = rig(radio)
    offset = [0.0]
    real = time.monotonic
    monkeypatch.setattr(linktools, "time", types.SimpleNamespace(monotonic=lambda: real() + offset[0], time=time.time))
    original = link.Link.arm

    def arm(self, bits, **kw):
        out = original(self, bits, **kw)
        offset[0] += 1e6  # the first ARM used up the budget
        return out

    monkeypatch.setattr(link.Link, "arm", arm)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("OK") and "re-arm not done: the debugger; arm it with `n3ds_arm`" in text, text
    assert radio.arms == [1] and read_latch(r.directory) is None


async def test_rearm_false_leaves_the_services_off_and_says_so(rig):
    radio = FakeRadio(stops=6)
    r = rig(radio)
    text = await r.text("n3ds_wireless_off", seconds=10, rearm=False)
    assert text.startswith("OK") and radio.arms == [] and "not re-armed" in text, text


# ---- the fix pass (review WO-3-ASBUILT): frames and client, N3 N10 N11 ----------------------------------------------------------------
def test_n3_a_real_count_of_255_is_read_when_byte_130_is_valid():
    st = frames.decode_status(radio_status(end=1, count=255, off_ms=1000), radio=True)
    assert st.radio_count == 255 and "radio_count" not in st.unread
    gone = frames.decode_status(radio_status(end=0xFF, count=255), radio=True)  # byte 130 not read: byte 131 says nothing
    assert gone.radio_count is None and "radio_count" in gone.unread and gone.radio_end is None


async def test_n3_the_255th_off_is_ok(rig):
    r = rig(FakeRadio(count=255, pre={"count": 254}))
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("OK"), text


@pytest.mark.parametrize("n", [121, 130, 135])
def test_n10_a_status_between_120_and_136_bytes_is_a_protocol_error(n):
    with pytest.raises(frames.FrameError):
        frames.decode_status(radio_status()[:n], radio=True)
    assert frames.decode_status(radio_status()[:120], radio=True).radio_end is None  # exactly 120 is the older table


async def test_n11_each_ask_reads_op_query_before_status(rig):
    radio = FakeRadio()
    r = rig(radio)
    assert (await r.text("n3ds_wireless_off", seconds=10)).startswith("OK")
    after = radio.wire[radio.wire.index(frames.T_RADIO_OFF) + 1:]
    assert after[:2] == [frames.T_OP_QUERY, frames.T_STATUS], after


# ---- the fix pass: radioreport and linktools, B2 S2 N1 N2 N9 ---------------------------------------------------------------------------
def test_n1_the_reboot_words_claim_no_end_reason_that_was_not_read():
    asked = radioreport.Asked(10, bytes(16), 5, 0, 7, 2)
    st = frames.decode_status(radio_status(boot=6, end=0, count=0), radio=True)
    got = radioreport.classify(asked, link.RadioFacts(st, None, 0, 12.0))
    assert got.code == "cut_by_reboot" and "end reason 5" not in got.text and "end reason read: 0" in got.text


def test_n2_a_failed_pre_read_does_not_pass_any_count():
    asked = radioreport.Asked(10, bytes(16), 5, None, None, 0)
    st = frames.decode_status(radio_status(end=1, count=200, off_ms=9000), radio=True)
    got = radioreport.classify(asked, link.RadioFacts(st, frames.OpState.DONE_OK, 0, 12.0))
    assert got.cls == "UNKNOWN" and got.code == "off_unconfirmed"


async def test_n9_wait_false_tells_what_to_arm_again(rig):
    r = rig(FakeRadio(off_real=5.0, pre={"input_arm": 2, "debugger_arm": 2}))
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert text.startswith("OK") and "arm input and the debugger again with n3ds_arm" in text, text
    assert "the next console tool" in text and "n3ds_status after that" not in text, text


def failing_write(*_a, **_k):
    raise OSError(28, "No space left on device")


async def test_b2_a_record_that_cannot_be_saved_does_not_turn_a_sent_off_into_failed(rig, monkeypatch):
    monkeypatch.setattr(radiorecord, "write_record", failing_write)
    r = rig(FakeRadio())
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("OK") and "could not be saved" in text and "No space left" in text, text  # wait=true: the console came back


async def test_b2_wait_false_with_no_record_is_unknown_no_record_and_latched(rig, monkeypatch):
    monkeypatch.setattr(radiorecord, "write_record", failing_write)
    r = rig(FakeRadio(off_real=5.0))
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert "UNKNOWN" in text and "no_record" in text and text.startswith("LATCH SET"), text


async def test_b2_a_lost_reply_with_no_record_is_unknown_no_record(rig, monkeypatch):
    monkeypatch.setattr(radiorecord, "write_record", failing_write)
    r = rig(FakeRadio(lose=True, never_back=True))
    text = await r.text("n3ds_wireless_off", seconds=100, wait=False)
    assert "UNKNOWN" in text and "no_record" in text and text.startswith("LATCH SET"), text


async def test_b2_an_exception_after_the_frame_went_out_is_unknown_not_failed(rig, monkeypatch):
    def boom(self, *a, **k):
        raise RuntimeError("after the frame")

    monkeypatch.setattr(link.Link, "radio_wait", boom)
    r = rig(FakeRadio())
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert "UNKNOWN" in text and text.startswith("LATCH SET") and not text.startswith("FAILED"), text


async def test_b2_the_effect_is_marked_pending_before_the_frame_so_the_gates_deadline_is_unknown(rig, monkeypatch):
    """The gate's ``_deadline`` and ``_unexpected`` read ``effect_pending``: with it set from before RADIO_OFF, a deadline after the frame is
    UNKNOWN (latched), never FAILED DEADLINE (a real deadline cannot be delivered into the worker thread here, so the mark is what is tested)."""
    radio = FakeRadio()
    r = rig(radio)
    from threeds_mcp.server.gate import GateSession

    mark, clear = GateSession.mark_effect_pending, GateSession.clear_effect_pending
    monkeypatch.setattr(GateSession, "mark_effect_pending", lambda self, text: (radio.wire.append("mark"), mark(self, text))[1])
    monkeypatch.setattr(GateSession, "clear_effect_pending", lambda self: (radio.wire.append("clear"), clear(self))[1])
    assert (await r.text("n3ds_wireless_off", seconds=10)).startswith("OK")
    assert radio.wire[0] == "mark" and radio.wire.index("mark") < radio.wire.index(frames.T_RADIO_OFF), radio.wire
    assert radio.wire[-1] == "clear"  # cleared once a verdict was built


# ---- the fix pass: radiorecord, S3 N4 N5 N6 -----------------------------------------------------------------------------------------------
def test_s3_the_time_carries_the_date_when_it_is_not_today():
    day = time.mktime((2026, 11, 24, 9, 30, 0, 0, 0, -1))
    assert radiorecord.local_time_text(day + 3600, now=day) == "10:30"
    assert radiorecord.local_time_text(day + 3 * 86400, now=day) == "Fri 27 Nov 09:30"


def test_n6_the_state_folder_is_private(isolated_env):
    target = isolated_env / "nested" / "state"
    radiorecord.write_record(target, Record(time.time() + 100, 10, time.time(), "00" * 16, 5, (0, 7)))
    assert (target.stat().st_mode & 0o777) == 0o700


async def test_n4_an_unreadable_record_is_set_aside_and_the_gate_fails_closed(rig):
    r = rig(FakeRadio())
    (r.directory / "radio-off.json").write_text("{not json")
    with pytest.raises(radiorecord.RecordUnreadable):
        radiorecord.read_record(r.directory)
    bad = r.directory / "radio-off.json.bad"
    assert bad.exists() and not (r.directory / "radio-off.json").exists()
    for _ in range(2):  # the refusal stays until a person deletes the file
        refused = await r.gate.radio.check()
        assert refused is not None and refused.text.startswith("radio_off:") and "radio-off.json.bad" in refused.text and "unreadable" in refused.text
    assert "unreadable" in (await r.gate.radio.status_section())["wifi_off_by_mcp"]
    bad.unlink()
    assert await r.gate.radio.check() is None


async def test_n5_a_record_longer_than_any_off_is_unreadable(rig):
    r = rig(FakeRadio(), gate_port=closed_port())
    radiorecord.write_record(r.directory, Record(time.time() + 1_209_780 + 1000, 100, time.time() - 30, "00" * 16, 5, (0, 7)))
    refused = await r.gate.radio.check()
    assert refused is not None and "unreadable" in refused.text and (r.directory / "radio-off.json.bad").exists()


async def test_n5_a_clock_that_jumped_back_keeps_the_record_until_its_end(rig):
    now = [time.time()]
    r = rig(FakeRadio(), gate_port=closed_port(), wall=lambda: now[0])
    written = now[0] + 3600  # written "in the future": the clock was set back afterwards
    radiorecord.write_record(r.directory, Record(written + 220, 100, written, "00" * 16, 5, (0, 7)))
    assert await r.gate.radio.check() is not None and r.record() is not None  # kept, not dropped as unreadable
    now[0] = written + 221
    assert await r.gate.radio.check() is None and r.record() is None  # gone at its end


# ---- WO-3 fix pass 2: the recheck's S-A and S-B ----------------------------------------------------------------------------------------
async def test_s_a_a_set_latch_refuses_before_the_settle_sends_any_frame(rig):
    radio = FakeRadio(off_real=0.0)
    r = rig(radio, wall=lambda: time.time() + 30)
    assert (await r.text("n3ds_wireless_off", seconds=10, wait=False)).startswith("OK")
    assert r.record() is not None
    r.screen.guard.latch_reason = "an earlier UNKNOWN"
    roles_before, wire_before = len(r.console.roles), len(radio.wire)
    text = await r.text("n3ds_preflight")
    assert text.startswith("LATCH SET") and "latch_set" in text, text
    assert len(r.console.roles) == roles_before and len(radio.wire) == wire_before  # no AUTH, no STATUS, no OP_QUERY
    assert r.record() is not None  # the settle did not run: the record stays


async def test_s_b_a_record_with_a_bad_op_id_is_unreadable_and_the_tool_gets_a_result_kind(rig):
    r = rig(FakeRadio(off_real=0.0), wall=lambda: time.time() + 30)
    write(r, time.time() + 600)
    body = json.loads((r.directory / "radio-off.json").read_text())
    body["op_id"] = "zz"
    (r.directory / "radio-off.json").write_text(json.dumps(body))
    text = await r.text("n3ds_preflight")  # a result kind, not a raised error
    assert text.startswith("REFUSED") and "unreadable" in text, text
    assert (r.directory / "radio-off.json.bad").exists()


async def test_s_b_an_error_in_the_settle_is_unknown_and_latches(rig, monkeypatch):
    r = rig(FakeRadio(off_real=0.0), wall=lambda: time.time() + 30)
    write(r, time.time() + 600)

    def boom(record, target, budget):
        raise RuntimeError("factory broke")

    monkeypatch.setattr(r.gate.radio, "_settle", boom)
    text = await r.text("n3ds_preflight")
    assert text.startswith("LATCH SET") and "settle" in text, text
    assert r.screen.guard.latch_reason is not None and r.record() is None


# ---- the deadline path (recheck, "The deadline path"): the gate's deadline passes while the worker thread runs -------------------
def _deadline_rig(rig, monkeypatch, *, after):
    """A 1 s tool budget; the Link calls run with no budget (so the frames go out) and ``radio_wait`` sleeps 2 s past the deadline, then
    ``after`` is called with the real result (it returns it or raises)."""
    from threeds_mcp.server.deadlines import ToolBudget  # noqa: PLC0415

    monkeypatch.setattr(linktools, "_wireless_off_budget", lambda arguments: ToolBudget.of(1.0))
    real_off, real_wait = link.Link.radio_off, link.Link.radio_wait
    monkeypatch.setattr(link.Link, "radio_off", lambda self, seconds, budget_s=None: real_off(self, seconds, None))

    def slow_wait(self, sent, seconds, *, budget_s=None, one_try=False):
        got = real_wait(self, sent, seconds, budget_s=None, one_try=one_try)
        time.sleep(2.0)
        return after(got)

    monkeypatch.setattr(link.Link, "radio_wait", slow_wait)
    return rig(FakeRadio(off_real=0.0))


async def test_deadline_a_late_ok_stands(rig, monkeypatch):
    r = _deadline_rig(rig, monkeypatch, after=lambda got: got)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("OK") and "DEADLINE" not in text, text
    assert read_latch(r.directory) is None and r.screen.guard.latch_reason is None


def _late_raise(got):
    raise RuntimeError("after the deadline")


async def test_deadline_a_late_raise_is_unknown_and_latched(rig, monkeypatch):
    r = _deadline_rig(rig, monkeypatch, after=_late_raise)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("LATCH SET") and "probe_marker_unsure" in text, text
    assert r.screen.guard.latch_reason is not None


async def test_deadline_with_the_mark_removed_a_late_raise_is_failed_internal_and_unlatched(rig, monkeypatch):
    """The hazard the pending mark prevents: without it the same raise is FAILED INTERNAL and nothing latches."""
    from threeds_mcp.server.gate import GateSession  # noqa: PLC0415

    monkeypatch.setattr(GateSession, "mark_effect_pending", lambda self, text: None)
    r = _deadline_rig(rig, monkeypatch, after=_late_raise)
    text = await r.text("n3ds_wireless_off", seconds=10)
    assert text.startswith("FAILED") and "internal" in text.lower(), text
    assert r.screen.guard.latch_reason is None


# ---- the recheck's N-1 to N-5 ---------------------------------------------------------------------------------------------------------------
async def test_n1_a_clock_set_back_after_the_write_tries_at_once(rig, monkeypatch):
    now = time.time()
    r = rig(FakeRadio(), gate_port=closed_port(), wall=lambda: now)
    tries = []
    monkeypatch.setattr(r.gate.radio, "_connect", lambda h, p: tries.append(1) or False)
    written = now + 3600  # the clock was set back an hour after the write
    radiorecord.write_record(r.directory, Record(written + 220, 100, written, "00" * 16, 5, (0, 7)))
    assert await r.gate.radio.check() is not None
    assert tries == [1]


async def test_n3_the_wait_false_words_say_when_the_next_tool_settles_and_what_comes_after(rig):
    r = rig(FakeRadio())
    text = await r.text("n3ds_wireless_off", seconds=10, wait=False)
    assert text.startswith("OK") and "before about" in text and "radio_last" in text, text


async def test_n4_a_bad_key_at_the_settle_is_unknown_with_its_own_words_and_latches(rig, monkeypatch):
    r = rig(FakeRadio(off_real=0.0), wall=lambda: time.time() + 30)
    write(r, time.time() + 600)

    def refuse(self, role=frames.ROLE_CONTROL):
        raise link.LinkBadKey("the console refused our proof")

    monkeypatch.setattr(link.Link, "client", refuse)
    text = await r.text("n3ds_preflight")
    assert text.startswith("LATCH SET") and "would not let the server in" in text and "radio_off" in text, text
    assert r.record() is None and "until about" not in text


async def test_n5_the_lost_reply_one_try_unknown_says_what_to_arm_again(rig):
    r = rig(FakeRadio(lose=True, never_back=True, pre={"input_arm": 2}))
    text = await r.text("n3ds_wireless_off", seconds=10, wait=False)
    assert "no_return" in text and "n3ds_arm" in text, text


# ---- R7 (K1-A's no-raw-bytes rule): no reply of this tool holds a long hex run or the op id ---------------------------------------------
async def _r7_ok_wait(rig, monkeypatch):
    radio = FakeRadio()
    r = rig(radio)
    return radio, await r.text("n3ds_wireless_off", seconds=10)


async def _r7_ok_no_wait(rig, monkeypatch):
    radio = FakeRadio()
    r = rig(radio)
    return radio, await r.text("n3ds_wireless_off", seconds=10, wait=False)


async def _r7_cut_by_reboot(rig, monkeypatch):
    radio = FakeRadio(boot_after=6, end=5, stops=6, op_state=0)
    r = rig(radio)
    return radio, await r.text("n3ds_wireless_off", seconds=10)


async def _r7_no_record(rig, monkeypatch):
    monkeypatch.setattr(radiorecord, "write_record", failing_write)
    radio = FakeRadio(lose=True, never_back=True)
    r = rig(radio)
    return radio, await r.text("n3ds_wireless_off", seconds=100, wait=False)


async def _r7_latch_set(rig, monkeypatch):
    radio = FakeRadio(op_state=5, off_real=0.0)
    r = rig(radio, wall=lambda: time.time() + 30)
    await r.text("n3ds_wireless_off", seconds=10, wait=False)
    return radio, await r.text("n3ds_preflight")


async def _r7_status_section(rig, monkeypatch):
    radio = FakeRadio(off_real=0.0)
    r = rig(radio, wall=lambda: time.time() + 30)
    await r.text("n3ds_wireless_off", seconds=10, wait=False)
    return radio, json.dumps(await r.gate.radio.status_section())  # the radio part of n3ds_status (the rest holds an unrelated digest)


@pytest.mark.parametrize("scenario", [_r7_ok_wait, _r7_ok_no_wait, _r7_cut_by_reboot, _r7_no_record, _r7_latch_set, _r7_status_section])
async def test_r7_no_reply_of_the_tool_carries_raw_bytes_or_the_op_id(rig, monkeypatch, scenario):
    from threeds_mcp.gdb.rawbytes import check_no_raw_bytes  # noqa: PLC0415

    radio, text = await scenario(rig, monkeypatch)
    assert radio.seen_op is not None  # a frame went out, so there was an op id to leak
    check_no_raw_bytes(text)  # the reply's text carries its data as JSON, so this covers both
    assert radio.seen_op.hex() not in text.lower() and radio.seen_op.hex(" ") not in text.lower(), text


async def test_n6_the_settle_read_reaches_the_status_observers(rig):
    r = rig(FakeRadio(off_real=0.0))
    seen = []
    with r.factory(link.LinkTarget("127.0.0.1", KEY, r.console.port)) as lk:
        lk.add_status_observer(seen.append)
        got = lk.radio_ask(bytes(16), 5, 10.0)
    assert got.kind is link.ResultKind.OK and len(seen) == 1
