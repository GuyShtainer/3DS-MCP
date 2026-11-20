"""tools/rosalina_probe.py, the SN-1 sensor drivers: recorded fake logs (made data only), the numbers-only rule, the ping watch."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "rosalina_probe.py"
GLUE = ROOT / "rosalina-mcp" / "src" / "glue" / "mcp_probe.c"
_spec = importlib.util.spec_from_file_location("rosalina_probe_sense", TOOL)
assert _spec is not None and _spec.loader is not None
probe = importlib.util.module_from_spec(_spec)
sys.modules["rosalina_probe_sense"] = probe
_spec.loader.exec_module(probe)

PASS, FAIL, NOT_RUN = probe.PASS, probe.FAIL, probe.NOT_RUN


def _log(row: str, name: str, *lines: str, done: bool = True) -> str:
    body = [f"{row} probe {name} start", *[f"{row} {name} {line}" for line in lines]]
    if done:
        body.append(f"{row} probe {name} done")
    return "\n".join(body) + "\n"


def _verdicts(checks: list[probe.Check]) -> dict[str, str]:
    return {name: verdict for name, verdict, _ in checks}


def _all(checks: list[probe.Check], verdict: str) -> bool:
    return all(v == verdict for _, v, _ in checks)


HOLD = _log(
    "H1b-15", "sense-hold",
    "begin title_known=1 home_idle=1 free_kb=21000",
    *[f"port p={p} bit={b} steal=0x09401bfe verdict=0 detail=0x00000000" for p, b in ((0, 0), (1, 0), (2, 0), (3, 0), (4, 3))],
    *[f"fill p={p} opened=1 res=0xd0401834 class=1 verdict=0" for p in range(5)],
    *[f"canary i={i} before=0x09401bfe open=0x00000000 after=0x00000000" for i in range(7)],
    "canary-end detail=0x00000000 reliable=1",
    "arena res=0x00000000 free_kb=21000 up=1",
    "arena-test pages_ok=150 pages=150",
    "arena-free res=0x00000000",
    "end",
)


def test_hold_good_log_passes_everything() -> None:
    checks = probe.judge_sense("sense-hold", HOLD)
    assert _all(checks, PASS), checks


def test_hold_unreliable_canary_fails() -> None:
    text = HOLD.replace("canary-end detail=0x00000000 reliable=1", "canary-end detail=0x00000002 reliable=0")
    verdicts = _verdicts(probe.judge_sense("sense-hold", text))
    assert verdicts["(f) the canary: fs:USER found and a fresh session found"] == FAIL


def test_hold_arena_not_freed_fails() -> None:
    text = HOLD.replace("arena-free res=0x00000000", "arena-free res=0xe0e01bf5")
    verdicts = _verdicts(probe.judge_sense("sense-hold", text))
    assert verdicts["the arena was zeroed and given back"] == FAIL


def test_hold_missing_done_fails() -> None:
    text = HOLD.replace("H1b-15 probe sense-hold done\n", "")
    assert _verdicts(probe.judge_sense("sense-hold", text))["the probe ran to its done line"] == FAIL


@pytest.mark.parametrize("field", ["tag=04aabbccdd", "ssid=home", "uid=0x04aabbccddeeff", "ip=1.2.3", "n=", "x=1 x=2"])
def test_a_non_number_in_a_line_fails_the_numbers_only_rule(field: str) -> None:
    text = HOLD.replace("arena-test pages_ok=150 pages=150", f"arena-test pages_ok=150 pages=150 {field}")
    verdicts = _verdicts(probe.judge_sense("sense-hold", text))
    assert verdicts["every result line holds numbers only"] == FAIL


def test_a_key_the_console_never_writes_fails() -> None:
    text = HOLD.replace("arena-test pages_ok=150 pages=150", "arena-test pages_ok=150 pages=150 steps=4821")
    assert _verdicts(probe.judge_sense("sense-hold", text))["every result line holds numbers only"] == FAIL


def test_the_key_set_is_the_set_the_glue_writes() -> None:
    source = GLUE.read_text(encoding="utf-8")
    section = source[source.index("#ifdef MCP_PROBE_SENSE\n/* ---- SN-1"):]
    written = set(re.findall(r'sense_line_(?:dec|sdec|hex)\(&l, "([a-z0-9_]+)"', section))
    assert written == set(probe.SENSE_KEYS)
    assert all(len(k) <= 23 for k in written)  # the writer refuses a longer key
    kinds = set(re.findall(r'SN_LINE\(l, b, row, name, "([^"]+)"', section))
    assert kinds and all(re.fullmatch(r"[A-Za-z0-9-]{1,11}", k) for k in kinds)  # the writer's word rule and length
    names = set(re.findall(r'\{"(sense-[a-z]+)", "(H1b-\d+)"', section + source))
    assert {n for n, _ in names} == set(probe.SENSE_ENTRIES)
    assert all(probe.SENSE_ENTRIES[n] == r for n, r in names)  # each page entry carries the row the driver prints
    assert all(len(n) <= 14 for n, _ in names)


def test_every_judge_kind_is_a_kind_the_glue_writes() -> None:
    source = GLUE.read_text(encoding="utf-8")
    section = source[source.index("#ifdef MCP_PROBE_SENSE\n/* ---- SN-1"):]
    kinds = set(re.findall(r'SN_LINE\(l, b, row, name, "([^"]+)"', section))
    used = set(re.findall(r'_kinds\(records, "([^"]+)"\)', TOOL.read_text(encoding="utf-8")))
    assert used <= kinds, used - kinds


CAM = _log(
    "H1b-16", "sense-cam",
    "check holder=0x00000000 canary=0x00000000",
    "arena res=0x00000000 free_kb=21000 up=1",
    "init cam=0x00000000",
    *[line for cam, port in ((1, 1), (2, 2), (3, 1), (4, 3)) for line in (
        f"shot cam={cam} act=0x00000000 size=0x00000000 start=0x00000000 recv=0x00000000 act_ms=210 busy1={int(port & 1 > 0)} busy2={int(port & 2 > 0)} recv_port={port}",
        f"frames cam={cam} got=8 ms=640 bytes=153600 sum=0x1a2b3c4d cache_same=1 mean_first_x100=2100 mean_last_x100=2600 settle=3",
    )],
    "light-frame res=0x00000000 lux_x100=41250",
    "arena-free res=0x00000000",
    "end",
)


def test_cam_good_log_passes() -> None:
    checks = probe.judge_sense("sense-cam", CAM)
    assert _all(checks, PASS), checks
    assert any("camera 3" in name for name, _, _ in checks)


def test_cam_short_run_fails_that_camera() -> None:
    text = CAM.replace("frames cam=2 got=8", "frames cam=2 got=3")
    verdicts = _verdicts(probe.judge_sense("sense-cam", text))
    assert verdicts["camera 2: 8 frames of 153600 bytes"] == FAIL


def test_cam_skipped_for_a_holder_is_not_run() -> None:
    text = _log("H1b-16", "sense-cam", "check holder=0x40001102 canary=0x00000000", "skipped: a holder or an unreliable check")
    checks = probe.judge_sense("sense-cam", text)
    assert _verdicts(checks)["the cameras ran"] == NOT_RUN


MIC = _log(
    "H1b-17", "sense-mic",
    "check verdict=0 detail=0x00000000 canary=0x00000000",
    "arena res=0x00000000 free_kb=21000 up=1",
    "mic blk=0x00000000 open=0x00000000 getpow=0x00000000 was_power=1 setpow=0x00000000 map=0x00000000 start=0x00000000 stop=0x00000000 powback=0x00000000 unmap=0x00000000",
    "result samples=16300 rate_hz=16360 rms=412 peak=2210 sampling_before_stop=1 sampling_after_stop=0",
    "arena-free res=0x00000000",
    "end",
)


def test_mic_good_log_passes() -> None:
    assert _all(probe.judge_sense("sense-mic", MIC), PASS)


def test_mic_unmap_failure_fails_and_arena_is_not_freed() -> None:
    text = MIC.replace("unmap=0x00000000", "unmap=0xd8e0c06b").replace("arena-free res=0x00000000\n", "")
    verdicts = _verdicts(probe.judge_sense("sense-mic", text))
    assert verdicts["(a) the open, block, map, start, stop and unmap codes are 0"] == FAIL
    assert verdicts["the arena was zeroed and given back"] == FAIL


def test_mic_power_not_restored_fails() -> None:
    text = MIC.replace("was_power=1", "was_power=0").replace("powback=0x00000000", "powback=0xc8a18008")
    assert _verdicts(probe.judge_sense("sense-mic", text))["the power was put back as found"] == FAIL


def test_mic_holder_is_a_clean_stop() -> None:
    text = _log("H1b-17", "sense-mic", "check verdict=1 detail=0x00003404 canary=0x00000000", "skipped: a holder or an unreliable check")
    assert all(v != FAIL for _, v, _ in probe.judge_sense("sense-mic", text))


def test_motion_steps_light_cecd_nfc_good_logs_pass() -> None:
    motion = _log("H1b-17", "sense-motion", "before reads=30 accel_changes=0 gyro_changes=0 nonzero=30",
                  "during en_accel=0x00000000 en_gyro=0x00000000 accel_was_on=0 gyro_was_on=0 reads=190 accel_per_s=60 gyro_per_s=58 nonzero=190",
                  "count dis_accel=0x00000000 dis_gyro=0x00000000 accel_still=1 gyro_still=0",
                  "restored dis_accel=0x00000000 dis_gyro=0x00000000",
                  "after accel_changes=0 gyro_changes=0", "end")
    steps = _log("H1b-18", "sense-steps", "ptm-u init=0x00000000 total=0x00000000 total_nonzero=1 hist=0x00000000 hist_nonzero=1", "end")
    light = _log("H1b-18", "sense-light", "result init=0x00000000 first=0x00000000 bad=0x00000000 ok=10 lux_min_x100=40000 lux_max_x100=40000 moved=0", "end")
    cecd = _log("H1b-20", "sense-cecd", "arena res=0x00000000 free_kb=21000 up=1", "result open=0x00000000 read=0x00000000 bytes=396 boxes=3", "arena-free res=0x00000000", "end")
    nfc = _log("H1b-19", "sense-nfc", *[f"port i={i} steal=0x09401bfe verdict=0" for i in range(6)],
               "scan init=0x00000000 start=0x00000000 polls=50 tag_seen=0 load=0xffffffff amiibo=0", "end")
    for name, text in (("sense-motion", motion), ("sense-steps", steps), ("sense-light", light), ("sense-cecd", cecd), ("sense-nfc", nfc)):
        checks = probe.judge_sense(name, text)
        assert _all(checks, PASS), (name, checks)


def test_nfc_with_a_holder_skips_the_scan() -> None:
    text = _log("H1b-19", "sense-nfc", *[f"port i={i} steal=0x00000000 verdict=1" for i in range(6)], "scan skipped: a holder")
    verdicts = _verdicts(probe.judge_sense("sense-nfc", text))
    assert verdicts["(a) the 5 s scan"] == NOT_RUN


def test_ir_not_at_home_is_steal_detect_only() -> None:
    text = _log("H1b-18", "sense-ir", *[f"port i={i} steal=0x09401bfe verdict=0 home_idle=0" for i in range(3)], "steal-detect only: a title runs or the title is unknown")
    checks = probe.judge_sense("sense-ir", text)
    assert _verdicts(checks)["the multi-open and the receive (idle HOME only)"] == NOT_RUN
    assert FAIL not in {v for _, v, _ in checks}


def test_ir_at_home_runs_the_receive() -> None:
    text = _log("H1b-18", "sense-ir", *[f"port i={i} steal=0x09401bfe verdict=0 home_idle=1" for i in range(3)],
                "fill opened=2 res=0xd0401834", "arena res=0x00000000 free_kb=21000 up=1",
                "recv init=0x00000000 start=0x00000000 signaled=0 wait=0xffffffff bytes=0 prot=0x00000000", "arena-free res=0x00000000", "end")
    assert _all(probe.judge_sense("sense-ir", text), PASS)


SCAN_UNSENT = _log("H1b-20", "sense-scan", "result open=0x00000000 layout_verified=0 sent=0 scan=0xffffffff entries=0", "end")
SCAN_SENT = _log("H1b-20", "sense-scan", "arena res=0x00000000 free_kb=21000 up=1",
                 "result open=0x00000000 layout_verified=1 sent=1 scan=0x00000000 entries=4", "arena-free res=0x00000000", "end")


def test_scan_unsent_is_not_run_and_never_a_pass() -> None:
    checks = probe.judge_sense("sense-scan", SCAN_UNSENT, silence_s=0.3)
    assert _verdicts(checks)["(a) the scan's code and entry count"] == NOT_RUN


def test_scan_silence_limit() -> None:
    assert _all(probe.judge_sense("sense-scan", SCAN_SENT, silence_s=0.4), PASS)
    verdicts = _verdicts(probe.judge_sense("sense-scan", SCAN_SENT, silence_s=2.5))
    assert verdicts["(b) the link's longest silence during the scan is under 2 s"] == FAIL
    assert _verdicts(probe.judge_sense("sense-scan", SCAN_SENT))["(b) the link's longest silence during the scan"] == NOT_RUN


def test_scan_silence_not_run_without_a_sent_scan() -> None:
    """Review S7: (b) is NOT RUN when sent=0, whatever the measured silence is (0.0 and 9.9 s both)."""
    for silence in (0.0, 9.9):
        verdicts = _verdicts(probe.judge_sense("sense-scan", SCAN_UNSENT, silence_s=silence))
        assert verdicts["(b) the link's longest silence during the scan"] == NOT_RUN
    no_result = _log("H1b-20", "sense-scan", "end")
    assert _verdicts(probe.judge_sense("sense-scan", no_result, silence_s=0.1))["(b) the link's longest silence during the scan"] == NOT_RUN


def test_scan_silence_note_makes_it_not_run() -> None:
    verdicts = _verdicts(probe.judge_sense("sense-scan", SCAN_SENT, silence_s=0.1, silence_note="server not up: run sense-hold first"))
    assert verdicts["(b) the link's longest silence during the scan"] == NOT_RUN


def _marks(polls: list[tuple[float, int, int]]) -> "probe.ScanMarks":
    m = probe.ScanMarks()
    for t, starts, ends in polls:
        text = "\n".join(["H1b-20 sense-scan scan-start"] * starts + ["H1b-20 sense-scan scan-end"] * ends)
        m.observe(text, t)
    return m


def test_scan_silence_between_the_bracketing_replies() -> None:
    # polls at 1, 2 (no start), 3 (start seen), 5 (end seen); replies every 0.5 s except a hole from 3.0 to 4.4
    marks = _marks([(1.0, 0, 0), (2.0, 0, 0), (3.0, 1, 0), (5.0, 1, 1)])
    times = [0.5, 1.0, 1.5, 2.0, 3.0, 4.4, 5.0, 5.5]
    silence, why = probe.scan_silence(times, marks, 6.0)
    assert why == "" and silence == pytest.approx(1.4)


def test_scan_silence_needs_a_reply_before_and_both_lines() -> None:
    marks = _marks([(1.0, 0, 0), (3.0, 1, 1)])
    assert probe.scan_silence([2.0, 3.5], marks, 4.0)[0] is None  # no reply at or before the last poll without the start
    assert probe.scan_silence([0.5], _marks([(1.0, 0, 0), (2.0, 0, 0)]), 3.0)[0] is None  # no scan lines at all


def test_only_the_last_run_counts() -> None:
    old = HOLD.replace("canary-end detail=0x00000000 reliable=1", "canary-end detail=0x00000002 reliable=0")
    assert _all(probe.judge_sense("sense-hold", old + HOLD), PASS)


def test_longest_silence() -> None:
    assert probe.longest_silence([], 0.0, 3.0) == 3.0
    assert probe.longest_silence([1.0, 1.1, 1.2], 0.0, 1.3) == pytest.approx(1.0)
    assert probe.longest_silence([0.5, 1.0, 1.5, 2.0, 2.5], 0.0, 3.0) == pytest.approx(0.5)
    assert probe.longest_silence([-5.0, 9.0], 0.0, 3.0) == 3.0  # replies outside the window do not count


def test_ping_watch_records_replies_and_gaps() -> None:
    now = [0.0]
    answers = iter([True, True, False, False, False, True])

    def clock() -> float:
        return now[0]

    def ping() -> bool:
        return next(answers, True)

    watch = probe.PingWatch(ping, clock=clock, sleep=lambda s: None, interval_s=0.1)
    watch.begin()
    for _ in range(100):  # let the thread use the six answers, advancing the fake clock between reads
        now[0] += 0.1
        if len(watch.times) >= 3:
            break
    watch.finish()
    assert watch.times, "the watch recorded no reply"


def test_main_with_a_logfile_prints_the_pass_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "probe.log"
    log.write_text(HOLD, encoding="utf-8")
    assert probe.main(["sense-hold", str(log)]) == 0
    out = capsys.readouterr().out
    assert "H1b-15 sense-hold pass lines" in out
    assert "FAIL" not in out


def test_main_logfile_with_a_leak_prints_fail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "probe.log"
    log.write_text(HOLD.replace("pages=150", "pages=150 tag=04aabb"), encoding="utf-8")
    assert probe.main(["sense-hold", str(log)]) == 0
    assert "FAIL    every result line holds numbers only" in capsys.readouterr().out


def test_every_sense_command_is_accepted_by_the_parser(tmp_path: Path) -> None:
    log = tmp_path / "probe.log"
    log.write_text("", encoding="utf-8")
    for name in probe.SENSE_ENTRIES:
        assert probe.main([name, str(log)]) == 0


def _motion(before: str, after: str | None) -> str:
    lines = [f"before reads=30 {before} nonzero=0",
             "during en_accel=0x00000000 en_gyro=0x00000000 accel_was_on=0 gyro_was_on=0 reads=190 accel_per_s=60 gyro_per_s=58 nonzero=190",
             "restored dis_accel=0x00000000 dis_gyro=0x00000000"]
    if after is not None:
        lines.append(f"after {after}")
    return _log("H1b-17", "sense-motion", *lines, "end")


BACK = "the enables are back as found"


def test_motion_enables_back_as_found_pass() -> None:
    for b, a in (("accel_changes=0 gyro_changes=0", "accel_changes=1 gyro_changes=2"),
                 ("accel_changes=20 gyro_changes=0", "accel_changes=18 gyro_changes=0")):
        assert _verdicts(probe.judge_sense("sense-motion", _motion(b, a)))[BACK] == PASS


def test_motion_enables_leaked_either_way_fail() -> None:
    off_then_on = _motion("accel_changes=0 gyro_changes=0", "accel_changes=30 gyro_changes=0")  # the probe's enable never undone
    on_then_off = _motion("accel_changes=0 gyro_changes=20", "accel_changes=0 gyro_changes=0")  # the sensor ended up off
    for text in (off_then_on, on_then_off):
        assert _verdicts(probe.judge_sense("sense-motion", text))[BACK] == FAIL


def test_motion_without_an_after_line_is_not_run() -> None:
    assert _verdicts(probe.judge_sense("sense-motion", _motion("accel_changes=0 gyro_changes=0", None)))[BACK] == NOT_RUN


def _run_sense_with_fakes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pings: list[bool],
                          times: list[float]) -> str:
    """run_sense for sense-scan against a fake link: ping_hello answers from `pings`, the log grows poll by poll."""
    polls = iter([
        "",  # before the pick
        _log("H1b-20", "sense-scan", "arena res=0x00000000 free_kb=21000 up=1", done=False),
        _log("H1b-20", "sense-scan", "scan-start", done=False),
        SCAN_SENT.replace("H1b-20 sense-scan arena", "H1b-20 sense-scan scan-start\nH1b-20 sense-scan scan-end\nH1b-20 sense-scan arena", 1),
    ])
    answers = iter(pings)
    clock = iter(range(1, 100))

    class FakeMarks(probe.ScanMarks):
        def observe(self, text: str, now: float) -> None:
            super().observe(text, float(next(clock)))

    class FakeWatch:
        def __init__(self, ping) -> None:  # type: ignore[no-untyped-def]
            self.times, self.end = list(times), 5.0

        def begin(self) -> None:
            pass

        def finish(self) -> None:
            pass

    def fake_pick(fetch, name, say, entry):  # type: ignore[no-untyped-def]
        text = ""
        for _ in range(4):
            text = fetch()
        return text

    monkeypatch.setattr(probe, "ping_hello", lambda host, port: next(answers))
    monkeypatch.setattr(probe, "fetch_log", lambda host, port=probe.PORT: next(polls))
    monkeypatch.setattr(probe, "ScanMarks", FakeMarks)
    monkeypatch.setattr(probe, "PingWatch", FakeWatch)
    monkeypatch.setattr(probe, "pick_then_wait", fake_pick)
    assert probe.main(["--host", "console.invalid", "sense-scan"]) == 0
    return capsys.readouterr().out


SCAN_B = "(b) the link's longest silence during the scan"


def test_run_sense_scan_wiring_gives_the_silence_verdict(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """N-E: the first ping answers False (server not up) -> NOT RUN with the note; the second run pings True -> PASS."""
    out = _run_sense_with_fakes(monkeypatch, capsys, [False], [])
    line = next(ln for ln in out.splitlines() if SCAN_B in ln)
    assert line.startswith("NOT RUN") and "server not up: run sense-hold first" in line
    out = _run_sense_with_fakes(monkeypatch, capsys, [True], [0.5, 1.5, 2.5, 3.5, 4.0])
    line = next(ln for ln in out.splitlines() if SCAN_B in ln)
    assert line.startswith("PASS") and "1.0" in line, out
