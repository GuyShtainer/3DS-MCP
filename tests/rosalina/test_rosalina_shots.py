"""tools/rosalina_shots.py against a stub link client (no console, no sockets)."""

from __future__ import annotations

import importlib.util
import struct
import sys
from pathlib import Path

import pytest

from threeds_mcp.link import client as link_client
from threeds_mcp.link import frames
from threeds_mcp.screens.image import Pixels, encode_png

TOOL = Path(__file__).resolve().parents[2] / "tools" / "rosalina_shots.py"
_spec = importlib.util.spec_from_file_location("rosalina_shots_tool", TOOL)
assert _spec is not None and _spec.loader is not None
shots = importlib.util.module_from_spec(_spec)
sys.modules["rosalina_shots_tool"] = shots
_spec.loader.exec_module(shots)


def _result(fill: int, flags: int = 0) -> link_client.ShotResult:
    pix = Pixels(4, 2, bytes([fill]) * 24)
    head = frames.ImageHeader(0, 1, 240, 400, 720, flags, 288000, 5)
    return link_client.ShotResult({"top": pix}, {"top": head}, True, False, 288000)


class StubLink:
    def __init__(self, plan: list) -> None:
        self.plan = plan
        self.asked: list[dict[str, object]] = []

    def __enter__(self) -> StubLink:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def shot(self, _wanted: int, **kw: object) -> link_client.ShotResult:
        self.asked.append(kw)
        item = self.plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def status_info(self) -> frames.Status:
        return frames.Status(*range(19))

    def selftest_small(self, *_a: object, **_k: object) -> None:
        raise link_client.ConsoleError(int(frames.ErrorCode.UNSUPPORTED), 0)  # a release build: no timing record


def _run(tmp_path: Path, plan: list, count: int, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = shots.main(["shots", str(count), "--out", str(tmp_path / "o")], connect=lambda: StubLink(plan))
    return code, capsys.readouterr().out


def test_still_screen_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run(tmp_path, [_result(7) for _ in range(3)], 3, capsys)
    assert code == 0
    assert "PASS H1a-2" in out and "all hashes equal: True" in out
    assert len(list((tmp_path / "o").glob("*.png"))) == 3


def test_changing_screen_and_strip_and_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan = [_result(1), _result(2, frames.IMAGE_FLAG_STRIP), link_client.LinkLost("gone")]
    code, out = _run(tmp_path, plan, 3, capsys)
    assert code == 1
    assert "all hashes equal: False" in out and "failed=1 strip=1" in out and "FAIL H1a-2" in out


def test_jpeg_options_reach_the_client_and_too_big_does_not_step_down(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """F1: --format jpeg asks fmt=1 with the given quality and scale on every shot; TOO_BIG is a printed failure, never a retry."""
    links: list[StubLink] = []
    plan = [link_client.ConsoleError(int(frames.ErrorCode.TOO_BIG), 0), _result(4)]

    def connect() -> StubLink:
        links.append(StubLink(plan))
        return links[-1]

    code = shots.main(["shots", "2", "--out", str(tmp_path / "o"), "--format", "jpeg", "--quality", "2", "--scale", "2", "--timing"],
                      connect=connect)
    out = capsys.readouterr().out
    assert code == 1 and "FAILED" in out and "TOO_BIG" in out
    asked = [kw for item in links for kw in item.asked]
    assert asked == [{"fmt": 1, "quality": 2, "scale": 2}] * 2  # one request per shot: no step-down after TOO_BIG
    assert "format=jpeg quality=2 scale=2" in out
    import csv

    table = list(csv.DictReader((tmp_path / "o" / "timing.csv").read_text().splitlines()))
    assert [(r["format"], r["quality"], r["scale"]) for r in table] == [("jpeg", "2", "2")] * 2
    assert "TOO_BIG" in table[0]["error"] and table[0]["header_lens"] == ""
    assert table[1]["header_lens"] == "top:288000" and table[1]["error"] == ""


def test_raw_is_the_default_and_asks_nothing_extra(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    links: list[StubLink] = []

    def connect() -> StubLink:
        links.append(StubLink([_result(1)]))
        return links[-1]

    assert shots.main(["shots", "1", "--out", str(tmp_path / "o")], connect=connect) == 0
    assert links[0].asked == [{}] and "format=raw quality=- scale=1" in capsys.readouterr().out


def test_status_prints_fields(capsys: pytest.CaptureFixture[str]) -> None:
    assert shots.main(["status"], connect=lambda: StubLink([])) == 0
    assert "free_system = 9" in capsys.readouterr().out


def _bmp(width: int, height: int, rgb: bytes) -> bytes:
    pad = (-width * 3) % 4
    rows = [b"".join(bytes(rgb[(y * width + x) * 3 : (y * width + x) * 3 + 3][::-1]) for x in range(width)) + b"\0" * pad
            for y in range(height)]
    body = b"".join(reversed(rows))
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
    return head + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(body), 0, 0, 0, 0) + body


def test_compare_bmp_against_png(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rgb = bytes(range(30))  # 5x2
    (tmp_path / "a.bmp").write_bytes(_bmp(5, 2, rgb))
    (tmp_path / "a.png").write_bytes(encode_png(Pixels(5, 2, rgb)))
    assert shots.main(["compare", str(tmp_path / "a.bmp"), str(tmp_path / "a.png")]) == 0
    assert "PASS H1a-4" in capsys.readouterr().out
    other = bytearray(rgb)
    other[3 * 3 + 1] ^= 0xFF  # pixel (3, 0)
    (tmp_path / "b.png").write_bytes(encode_png(Pixels(5, 2, bytes(other))))
    assert shots.main(["compare", str(tmp_path / "a.bmp"), str(tmp_path / "b.png")]) == 1
    assert "1 of 10 pixels differ, box x 3..3 y 0..0" in capsys.readouterr().out


# ---- S1-3: right eye, timing, held connection, levers, sendtest, burst, neutral, keycheck -----------------------------
class Scripted(StubLink):
    """A stub link that records what was asked and answers the debug SELFTEST forms."""

    log: list = []
    connects = 0

    def __init__(self, plan: list | None = None, *, selftest_error: int | None = None, shot_flags: int = 0) -> None:
        super().__init__(plan if plan is not None else [])
        self.selftest_error = selftest_error
        self.shot_flags = shot_flags
        self.connect_ms = {"tcp": 3.0, "hello_auth": 4.0}

    def __enter__(self) -> Scripted:
        Scripted.connects += 1
        return self

    def shot(self, wanted: int, **_kw: object) -> link_client.ShotResult:
        Scripted.log.append(("shot", wanted))
        pix = Pixels(4, 2, bytes([9]) * 24)
        pixels = {"top": pix}
        heads = {"top": frames.ImageHeader(0, 1, 240, 400, 720, self.shot_flags, 288000, 5)}
        if wanted & frames.SCREEN_RIGHT_EYE and self.shot_flags & frames.IMAGE_FLAG_3D:
            pixels["top_right"], heads["top_right"] = pix, frames.ImageHeader(2, 1, 240, 400, 720, 0, 288000, 5)
        return link_client.ShotResult(pixels, heads, True, False, 288000,
                                      phases={"request_to_header": 5.0, "body_to_end": 20.0, "convert": 2.0})

    def selftest_small(self, selector: int, argument: int, *, read_data: bool = False, deadline_s: float = 120.0):
        Scripted.log.append(("selftest", selector, argument))
        if self.selftest_error is not None:
            raise link_client.ConsoleError(self.selftest_error, 0)
        body = bytes(argument) if selector == frames.SELFTEST_SENDTEST else (b"R" * 64 if selector == frames.SELFTEST_TIMING else b"B" * 100)
        return link_client.SelftestReply(b"", body if read_data else b"", True, 1000.0)

    def ping(self) -> None:
        Scripted.log.append(("ping",))

    def status(self) -> bytes:
        return b""


@pytest.fixture(autouse=True)
def _reset_scripted() -> None:
    Scripted.log = []
    Scripted.connects = 0


def _main(args: list[str], **kw) -> int:
    return shots.main(args, connect=lambda: Scripted(**kw), connect_bulk=lambda: Scripted(**kw))


def test_right_eye_default_off_and_flag_sets_mask_bit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(["shots", "1", "--out", str(tmp_path)], shot_flags=frames.IMAGE_FLAG_3D) in (0, 1)
    out = capsys.readouterr().out
    assert ("shot", 3) in Scripted.log and "this shot has the left eye only; ask again with right_eye=true for both eyes" in out and "right_eye_sent=False" in out
    Scripted.log.clear()
    _main(["shots", "1", "--out", str(tmp_path), "--right-eye"], shot_flags=frames.IMAGE_FLAG_3D)
    out = capsys.readouterr().out
    assert ("shot", 7) in Scripted.log and "left eye only" not in out and "right_eye_sent=True" in out
    assert "right eye (asked): sent in 1 of 1 shots" in out
    assert (tmp_path / "shot000_top_right.png").exists()


def test_right_eye_on_a_bottom_only_run_is_not_asked(tmp_path: Path) -> None:
    _main(["shots", "1", "--out", str(tmp_path), "--screens", "bottom", "--right-eye"])
    assert ("shot", 2) in Scripted.log


def test_timing_csv_has_one_row_per_shot_and_the_columns(tmp_path: Path) -> None:
    _main(["shots", "3", "--out", str(tmp_path), "--timing"])
    lines = (tmp_path / "timing.csv").read_text().splitlines()
    assert lines[0] == ",".join(shots.TIMING_COLUMNS) and len(lines) == 4
    first = dict(zip(shots.TIMING_COLUMNS, lines[1].split(","), strict=True))
    assert first["connect_tcp_ms"] == "3.0" and first["hello_auth_ms"] == "4.0" and first["request_to_header_ms"] == "5.0"
    assert first["body_to_end_ms"] == "20.0" and first["convert_ms"] == "2.0" and first["bytes"] == "288000"


def test_hold_connection_opens_once_for_all_shots(tmp_path: Path) -> None:
    _main(["shots", "4", "--out", str(tmp_path), "--hold-connection", "--timing"])
    assert Scripted.connects == 2  # one held connection for the shots, one more afterwards to read the timing record
    rows = (tmp_path / "timing.csv").read_text().splitlines()[1:]
    assert [r.split(",")[3] for r in rows] == ["3.0", "0.0", "0.0", "0.0"]  # only the first shot paid for the connect
    Scripted.connects = 0
    _main(["shots", "4", "--out", str(tmp_path)])
    assert Scripted.connects == 4


def test_levers_run_sets_the_mask_reads_the_record_and_writes_the_ladder_row(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = _main(["shots", "10", "--out", str(tmp_path), "--levers", "5", "--sendtest", "4194304", "--label", "s2-off-1"])
    out = capsys.readouterr().out
    assert code == 1 or code == 0  # the stub's picture is tiny; H1a-2's own verdict is not under test here
    selftests = [e[1:] for e in Scripted.log if e[0] == "selftest"]
    assert selftests[0] == (frames.SELFTEST_LEVERS, 5) and (frames.SELFTEST_TIMING, 0) in selftests
    assert selftests[-1] == (frames.SELFTEST_SENDTEST, 4194304)
    assert "levers: mask 5 set (s1=1 s2=0 s3=1 s4=0)" in out and "line-rate ceiling" in out
    rows = (tmp_path / "levers.csv").read_text().splitlines()
    assert rows[0] == ",".join(shots.LEVERS_COLUMNS) and len(rows) == 2
    row = dict(zip(shots.LEVERS_COLUMNS, rows[1].split(","), strict=True))
    assert row["label"] == "s2-off-1" and row["mask"] == "5" and row["shots_ok"] == "10" and row["sendtest_bytes"] == "4194304"
    assert float(row["shot_rate_KBps"]) > 0 and float(row["sendtest_rate_KBps"]) == 4096.0 and row["record_file"] == "record-s2-off-1.bin"
    assert (tmp_path / "record-s2-off-1.bin").read_bytes() == b"R" * 64


def test_levers_on_a_release_build_fail_and_take_no_shot(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = _main(["shots", "3", "--out", str(tmp_path), "--levers", "1"], selftest_error=int(frames.ErrorCode.UNSUPPORTED))
    assert code == 1 and not any(e[0] == "shot" for e in Scripted.log)
    assert "FAIL levers" in capsys.readouterr().out


def test_levers_mask_out_of_range_is_refused(tmp_path: Path) -> None:
    assert _main(["shots", "1", "--out", str(tmp_path), "--levers", "16"]) == 1 and Scripted.log == []


def test_sendtest_alone_prints_rate_and_checks_the_byte_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(["shots", "0", "--out", str(tmp_path), "--sendtest", "1048576"]) == 0
    assert "sendtest: 1048576 bytes in 1000 ms = 1024 KB/s" in capsys.readouterr().out
    assert _main(["shots", "0", "--out", str(tmp_path), "--sendtest", str(frames.SENDTEST_MAX + 1)]) == 1


def test_burst_says_press_nothing_then_burst_sent_and_watches_ping_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(["shots", "0", "--out", str(tmp_path), "--burst", "29:top"]) == 0
    out = capsys.readouterr().out
    assert out.index("press nothing until the burst is sent") < out.index("burst sent\n") < out.index("PASS H1c-5")
    assert ("selftest", frames.SELFTEST_BURST, frames.pack_burst_arg(0, False, 29)) in Scripted.log


def test_burst_spec_parsing_and_bad_specs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert shots.parse_burst("116:top:half") == (0, True, 116)
    assert shots.parse_burst("5:bottom") == (1, False, 5)
    assert _main(["shots", "0", "--out", str(tmp_path), "--burst", "many"]) == 1
    assert _main(["shots", "0", "--out", str(tmp_path), "--burst", "3:wide"]) == 1
    assert "FAIL burst" in capsys.readouterr().out and not any(e[0] == "selftest" for e in Scripted.log)


def test_burst_error_does_not_say_burst_sent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = _main(["shots", "0", "--out", str(tmp_path), "--burst", "4"], selftest_error=int(frames.ErrorCode.LOW_MEMORY))
    out = capsys.readouterr().out
    assert code == 1 and "burst sent" not in out and "check STATUS" in out


def test_neutral_command_sends_the_step_then_prints_the_off_line(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(shots, "resolve_host", lambda override: "198.51.100.7")
    monkeypatch.setattr(shots, "send_neutral_udp", lambda host, port: calls.append((host, port)) or 3)
    assert shots.main(["neutral"]) == 0
    out = capsys.readouterr().out
    assert calls == [("198.51.100.7", 4950)] and out.index("neutral step done") < out.index("now turn input off")
    assert "198.51.100.7" not in out  # the host is never printed


def test_keycheck_equal_and_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(shots.time, "sleep", lambda s: None)

    class Pair(StubLink):
        def __init__(self, fills: list[int]) -> None:
            super().__init__([])
            self.fills = fills

        def shot(self, _wanted: int, **_kw: object) -> link_client.ShotResult:
            fill = self.fills.pop(0)
            return link_client.ShotResult({"bottom": Pixels(4, 2, bytes([fill]) * 24)}, {}, True, False, 24)

    same = Pair([5, 5])
    assert shots.cmd_keycheck(lambda: same, tmp_path) == 0 and "PASS keycheck" in capsys.readouterr().out
    moved = Pair([5, 6])
    assert shots.cmd_keycheck(lambda: moved, tmp_path) == 1 and "CHANGED keycheck: 8 pixels differ" in capsys.readouterr().out


def test_pack_burst_arg_is_the_cores_packing() -> None:
    # screen bits 0-1 (0 top, 1 bottom, 2 right eye), half size bit 2, frames bits 8-23, every other bit 0
    assert frames.pack_burst_arg(0, False, 29) == 29 << 8
    assert frames.pack_burst_arg(1, True, 116) == 1 | 4 | (116 << 8)
    assert frames.pack_burst_arg(2, False, 0xFFFF) == 2 | (0xFFFF << 8)
    assert frames.pack_burst_arg(1, True, 5) & ~(3 | 4 | (0xFFFF << 8)) == 0
    for bad in ((3, False, 1), (-1, False, 1), (0, False, 0), (0, False, 0x10000)):
        with pytest.raises(frames.FrameError):
            frames.pack_burst_arg(*bad)


def test_timing_csv_carries_split_gap_and_held_at_take(tmp_path: Path) -> None:
    assert shots.TIMING_COLUMNS[-3:] == ("split_gap_ms", "held_at_take", "error")
    gap = 268_111_856 // 100  # 10 ms of ticks
    pix = Pixels(4, 2, bytes([1]) * 24)
    flags = frames.IMAGE_FLAG_SPLIT
    heads = {"top": frames.ImageHeader(0, 1, 240, 400, 720, flags, 288000, 1000 + gap), "bottom": frames.ImageHeader(1, 1, 240, 320, 720, flags, 230400, 1000)}
    split = link_client.ShotResult({"top": pix, "bottom": pix}, heads, True, False, 518400, held_at_take=1_501_440)
    whole = _result(3)
    plan = [split, whole]
    shots.main(["shots", "2", "--out", str(tmp_path), "--timing"], connect=lambda: StubLink(plan))
    rows = [dict(zip(shots.TIMING_COLUMNS, line.split(","), strict=True)) for line in (tmp_path / "timing.csv").read_text().splitlines()[1:]]
    assert float(rows[0]["split_gap_ms"]) == pytest.approx(10.0, abs=0.01) and rows[0]["held_at_take"] == "1501440"
    assert rows[1]["split_gap_ms"] == "" and rows[1]["held_at_take"] == ""


def test_timing_run_decodes_the_record_into_the_csv_and_fills_held_at_take(tmp_path: Path) -> None:
    from tests.link.test_timing_record import hand_built

    class WithRecord(Scripted):
        def selftest_small(self, selector, argument, *, read_data=False, deadline_s=120.0):
            if selector == frames.SELFTEST_TIMING:
                return link_client.SelftestReply(b"", hand_built(held=1_501_440), True, 1.0)
            return super().selftest_small(selector, argument, read_data=read_data, deadline_s=deadline_s)

    shots.main(["shots", "2", "--out", str(tmp_path), "--timing"], connect=lambda: WithRecord())
    rows = [dict(zip(shots.TIMING_COLUMNS, line.split(","), strict=True)) for line in (tmp_path / "timing.csv").read_text().splitlines()[1:]]
    assert rows[0]["rec_mode"] == "" and rows[0]["held_at_take"] == ""  # the record describes the last shot only
    assert rows[1]["rec_mode"] == "split" and rows[1]["held_at_take"] == "1501440" and rows[1]["rec_send_calls"] == "7"
    assert (tmp_path / "record-run.bin").read_bytes() == hand_built(held=1_501_440)  # the raw record is kept


def test_timing_run_with_a_record_that_does_not_decode_still_writes_the_csv(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _main(["shots", "1", "--out", str(tmp_path), "--timing"])  # the stub answers 64 bytes of 'R'
    assert "timing record not decoded" in capsys.readouterr().out
    row = dict(zip(shots.TIMING_COLUMNS, (tmp_path / "timing.csv").read_text().splitlines()[1].split(","), strict=True))
    assert row["rec_mode"] == "" and row["held_at_take"] == ""
