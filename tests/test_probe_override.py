"""KIT-PLAN 2.K9b (ABI 1.2): the overrides, the input script and the recording, and the K9b carry-over (the idle sender, the
idle window's end, the odd step_seq retry), against the fake app on virtual time."""

from __future__ import annotations

import struct

import pytest

from tests.appprobe_support import PCal
from tests.fakes.appprobe import FakeProbeFiles
from tests.test_appprobe_abi import _pub_at_minor, _v2_block
from tests.test_appprobe_service import Rig, classify
from threeds_mcp.appprobe import abi
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.service import TICKS_PER_MS, summarise_counters
from threeds_mcp.appprobe.tools import build_probe_tools
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

TAG = "inputs overridden"


def script_file(tmp_path, frames: int = 300) -> str:
    path = tmp_path / "play.scr"
    path.write_bytes(rq.encode_script([(i & 0xFFF, 100 + i % 50, 80, i % 100 - 50, 7) for i in range(frames)]))
    return str(path)


def run_tags(rig: Rig) -> list[str]:
    return [e["tag"] for e in rig.service.run.entries if e.get("event") == "run_tag"]


# ---- the request bytes -----------------------------------------------------------------------------------------
def test_override_fields_are_the_28_bytes_of_abi_1_2() -> None:
    block = rq.encode_override_fields(
        {"accel": [1, -2, 3], "gyro": [4, 5, -6], "slider": 100, "volume": 63, "language": 11, "region": 6, "time_offset_ms": -5000}
    )
    assert len(block) == 28
    assert struct.unpack_from("<I", block, 0)[0] == 0x7F
    assert struct.unpack_from("<3h", block, 4) == (1, -2, 3) and struct.unpack_from("<3h", block, 10) == (4, 5, -6)
    assert tuple(block[16:20]) == (100, 63, 11, 6) and struct.unpack_from("<q", block, 20)[0] == -5000
    only = rq.encode_override_fields({"volume": 9})
    assert struct.unpack_from("<I", only, 0)[0] == 8 and only[17] == 9 and not any(only[4:17]) and not any(only[18:])


@pytest.mark.parametrize(
    "values",
    [{}, {"slider": 101}, {"slider": -1}, {"volume": 64}, {"language": 12}, {"region": 7}, {"accel": [0, 0]}, {"accel": [0, 0, 32768]},
     {"gyro": [-32769, 0, 0]}, {"time_offset_ms": 315_360_000_001}, {"time_offset_ms": -315_360_000_001}, {"colour": 1}, {"slider": True},
     {"slider": 1.5}],
)  # fmt: skip
def test_override_values_out_of_range_are_refused_before_any_packet(values) -> None:
    with pytest.raises(ValueError):
        rq.encode_override_fields(values)


def test_request_record_carries_the_fields_and_keeps_the_tail_zero() -> None:
    fields = rq.encode_override_fields({"accel": [1, 2, 3]})
    raw = rq.encode_request(rq.CMD_OVERRIDE, nonce=5, session=1, seq=2, fields=fields)
    assert raw[0x18:0x34] == fields and not any(raw[0x34:0x3C])
    assert rq.decode_request(raw).fields == fields
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_OVERRIDE, nonce=5, session=1, seq=2)  # no fields
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_STATE, nonce=5, session=1, seq=2, fields=fields)  # fields on another command
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_SCRIPT, nonce=5, session=1, seq=2, arg=0)
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_RECORD, nonce=5, session=1, seq=2, arg=36001)
    rq.encode_request(rq.CMD_OVERRIDE_CLEAR, nonce=5, session=1, seq=2)


def test_script_file_checks_match_the_apps() -> None:
    good = rq.encode_script([(1, 2, 3, 4, 5)] * 3)
    assert rq.check_script(good) == 3
    for bad in (good[:-1], good + b"\0", b"MCPT" + good[4:], good[:8] + b"\x09\0\0\0" + good[12:], good[:12] + b"\0\0\0\0" + good[16:],
                good[:15], good[:-1] + b"\x7f"):
        with pytest.raises(ValueError):
            rq.check_script(bad)
    assert len(rq.encode_script([(0, 0, 0, 0, 0)] * 36000)) == rq.SCRIPT_MAX_BYTES == 576_016


# ---- the service against the fake app ----------------------------------------------------------------------------
async def test_override_reaches_the_app_and_tags_the_run() -> None:
    rig = Rig(minor=2)
    data = await rig.service.override("testapp", rig.effect(), {"accel": [10, 20, 30], "slider": 50})
    assert data["tags"] == [TAG] and data["overrides"] == ["accel", "slider"]
    assert [(c, a) for c, a, _ in rig.app.commands] == [(6, 0)]
    assert rig.app.commands[0][2] == rq.encode_override_fields({"accel": [10, 20, 30], "slider": 50})
    assert run_tags(rig) == [TAG]


async def test_override_clear_and_record_and_script(tmp_path) -> None:
    rig = Rig(minor=2)
    cleared = await rig.service.override_clear("testapp", rig.effect())
    assert cleared["tags"] == [TAG]
    path = script_file(tmp_path, 300)
    played = await rig.service.script("testapp", rig.effect(), path)
    assert played["frames"] == 300 and rig.app.scripts == [open(path, "rb").read()]  # the scr- file was there before the request
    rec = await rig.service.record("testapp", rig.effect(), 120)
    assert rec["frames"] == 120 and rec["file"].rsplit("/", 1)[-1].startswith("rec-")
    assert [c for c, _, _ in rig.app.commands] == [7, 8, 9] and [a for _, a, _ in rig.app.commands] == [0, 300, 120]
    assert run_tags(rig) == [TAG] * 3


async def test_a_v1_app_is_refused_probe_abi_before_any_request_byte(tmp_path) -> None:
    rig = Rig(minor=1)
    await rig.service.status("testapp", rig.effect())  # the hello that settles the minor
    before = len(rig.writes())
    for call in (
        rig.service.override("testapp", rig.effect(), {"slider": 5}),
        rig.service.override_clear("testapp", rig.effect()),
        rig.service.script("testapp", rig.effect(), script_file(tmp_path, 5)),
        rig.service.record("testapp", rig.effect(), 5),
    ):
        kind, reason, _ = await classify(rig, call)
        assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert len(rig.writes()) == before and rig.app.commands == [] and run_tags(rig) == []
    assert not any(n.startswith("scr-") for n in rig.files.created)


async def test_override_refusal_after_a_fresh_hello_stays_refused() -> None:
    """The hello is read-only: a minor-1 app met by the override call itself is still REFUSED, not FAILED (the M1 scope)."""
    rig = Rig(minor=1)
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 5}))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert [cmd for _, _, cmd in rig.app.accepted] == [0]  # the hello only


async def test_bad_values_and_files_are_refused_bad_argument_with_zero_packets(tmp_path) -> None:
    rig = Rig(minor=2)
    bad = tmp_path / "bad.scr"
    bad.write_bytes(rq.encode_script([(0, 0, 0, 0, 0)])[:-1])
    for call in (
        rig.service.override("testapp", rig.effect(), {"slider": 101}),
        rig.service.script("testapp", rig.effect(), str(bad)),
        rig.service.script("testapp", rig.effect(), str(tmp_path / "missing.scr")),
        rig.service.record("testapp", rig.effect(), 0),
        rig.service.record("testapp", rig.effect(), 36001),
    ):
        kind, reason, _ = await classify(rig, call)
        assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    assert rig.writes() == [] and rig.app.accepted == []


async def test_the_app_refusing_a_request_is_a_failed_with_the_tag(tmp_path) -> None:
    for status, reason in ((1, Reason.PROBE_ABI), (7, Reason.BUSY), (5, Reason.PROBE_BAD_ANSWER)):
        rig = Rig(minor=2, override_status=status)
        kind, got, exc = await classify(rig, rig.service.record("testapp", rig.effect(), 10))
        assert (kind, got) == ("FAILED", reason) and exc.data["tags"] == [TAG]


async def test_the_tools_set_the_tag_and_refuse_in_their_precheck(tmp_path) -> None:
    rig = Rig(minor=2)
    specs, prechecks = build_probe_tools(_Console(rig.cal), rig.service)
    names = {s.name for s in specs}
    assert {"n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", "n3ds_probe_record"} <= names
    with pytest.raises(Refused) as exc:
        prechecks["n3ds_probe_override"]({"app": "testapp", "values": {"volume": 64}})
    assert exc.value.reason is Reason.BAD_ARGUMENT
    prechecks["n3ds_probe_override"]({"app": "testapp", "values": {"volume": 63}})
    assert rig.writes() == []


class _Console:
    def __init__(self, cal: PCal) -> None:
        self.calibration = cal


# ---- the idle sender (K9b carry-over 1 to 4) ---------------------------------------------------------------------
async def test_idle_refused_minor0() -> None:
    rig = Rig(minor=0)
    await rig.service.status("testapp", rig.effect())
    before = len(rig.writes())
    kind, reason, _ = await classify(rig, rig.service.idle("testapp", rig.effect(), start=True))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert len(rig.writes()) == before and not any(cmd == 5 for _, _, cmd in rig.app.accepted)  # not one byte of an idle request


async def test_idle_answer_is_eight_bytes_and_zero_threads_is_said() -> None:
    rig = Rig(minor=1, idle_threads=4)
    data = await rig.service.idle("testapp", rig.effect(), start=True)
    assert data == {"idle": "started", "idle_threads": 4}
    assert (await rig.service.idle("testapp", rig.effect(), start=False))["idle"] == "stopped"
    none = Rig(minor=1, idle_threads=0)
    started = await none.service.idle("testapp", none.effect(), start=True)
    assert started["idle_threads"] == 0 and "nothing to count" in started["note"]
    assert rq.parse_idle_payload(struct.pack("<II", 1, 3)) == rq.IdlePayload(1, 3)
    with pytest.raises(abi.ProbeDecodeError):
        rq.parse_idle_payload(b"\0" * 4)
    assert run_tags(rig) == []  # idle does not override an input


# ---- idle_until_ticks and the window end (carry-over 6) ----------------------------------------------------------
def _idle_pub(minor: int, *, until: int, since: int, ticks: tuple[int, ...], uptime_ms: int) -> abi.Pub:
    blk = bytearray(_v2_block())
    struct.pack_into("<Q", blk, 0x468, since)
    struct.pack_into("<4Q", blk, 0x448, *ticks)
    struct.pack_into("<Q", blk, 0x4F0, until)
    return abi.parse_pub(_pub_at_minor(minor, bytes(blk), uptime_ms=uptime_ms))


def test_idle_window_ends_at_the_stop_not_at_the_snapshot() -> None:
    ms = TICKS_PER_MS
    running = _idle_pub(2, until=0, since=int(200 * ms), ticks=(int(400 * ms), 0, 0, 0), uptime_ms=1000)
    out = summarise_counters(running.counters, running.header, running.pub_uptime_ms)
    assert out["idle_permille"][0] == 500 and out["idle_window"] == "running"
    stopped = _idle_pub(2, until=int(600 * ms), since=int(200 * ms), ticks=(int(400 * ms), 0, 0, 0), uptime_ms=5000)
    out = summarise_counters(stopped.counters, stopped.header, stopped.pub_uptime_ms)
    assert out["idle_permille"][0] == 1000 and out["idle_window"] == "stopped" and out["idle_until_ticks"] == int(600 * ms)
    assert "suspend" in out["idle_note"]


def test_idle_until_ticks_is_absent_below_minor_2() -> None:
    p = _idle_pub(1, until=12345, since=100, ticks=(1, 2, 3, 4), uptime_ms=1000)
    assert p.counters.idle_until_ticks is None
    assert abi.parse_pub(_pub_at_minor(2, _v2_block())).counters.idle_until_ticks == 0
    assert abi.ABI_MINOR == 2


# ---- the odd step_seq retry (carry-over 5) ----------------------------------------------------------------------
async def test_memory_read_retries_once_on_an_odd_step_seq() -> None:
    from threeds_mcp.appprobe.transport_memory import MemoryTransport

    def pub(seq: int) -> bytes:
        blk = bytearray(_v2_block())
        struct.pack_into("<I", blk, 0x4AC, seq)
        return _pub_at_minor(1, bytes(blk))

    header = abi.parse_pub(pub(2)).header

    transport = MemoryTransport.__new__(MemoryTransport)

    async def fake_open(target):
        return object(), header

    reads: list[int] = []
    seqs = [3, 4]

    async def fake_span(target, boot, offset, length):
        reads.append(offset)
        return pub(seqs[len(reads) - 1])

    transport._open, transport._span = fake_open, fake_span  # type: ignore[method-assign]
    got = await transport.read_pub("testapp")
    assert len(reads) == 2 and got.counters.step_seq == 4  # the odd copy was read again
    reads.clear()
    seqs[:] = [3, 5]
    got = await transport.read_pub("testapp")
    assert len(reads) == 2 and got.counters.step_seq == 5  # still odd: returned (the summary says step_name None), no third read
