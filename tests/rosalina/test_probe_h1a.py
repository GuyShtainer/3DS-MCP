"""tools/rosalina_probe.py, the H1a drivers: recorded fake logs, a fake 4961 server and a loopback receiver."""

from __future__ import annotations

import importlib.util
import socket
import socketserver
import sys
import threading
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "rosalina_probe.py"
_spec = importlib.util.spec_from_file_location("rosalina_probe_h1a", TOOL)
assert _spec is not None and _spec.loader is not None
probe = importlib.util.module_from_spec(_spec)
sys.modules["rosalina_probe_h1a"] = probe
_spec.loader.exec_module(probe)

AM_GOOD = """H1a-11 probe am-retest start
H1a-11 am read when=start pending=0 tickets=7 title_ticket=0
H1a-11 am call=p1_start res=0x00000000
H1a-11 am call=p1_write res=0x00000000
H1a-11 am call=p1_cancel res=0x00000000
H1a-11 am read when=p1 pending=0 tickets=7 title_ticket=0
H1a-11 am call=p2_finish res=0x00000000
H1a-11 am titles when=p2_installed present=1
H1a-11 am call=p2_delete_title res=0x00000000
H1a-11 am titles when=p2_deleted present=0
H1a-11 am read when=p2 pending=0 tickets=7 title_ticket=0
H1a-11 am call=p3_start1 res=0x00000000
H1a-11 am call=p3_cancel res=0xd8e0c06b
H1a-11 am call=p3_start2 res=0xd8e0c06b
H1a-11 probe am-retest done
"""

AM_STOPPED = """H1a-11 probe am-retest start
H1a-11 am read when=start pending=0 tickets=7 title_ticket=0
H1a-11 am call=p1_start res=0x00000000
H1a-11 am call=p1_write res=0x00000000
H1a-11 am call=p1_cancel res=0xd8e0c06b
H1a-11 am stop part 1 cancel refused
H1a-11 probe am-retest done
"""

AFTER_BOOT = AM_GOOD + """H0-6 mem when=start net=0 APP free=1 used=1 size=2 SYS free=555 used=1 size=2 BASE free=1 used=1 size=2
H1a-11 probe am-after-boot start
H1a-11 am read when=boot_start pending=0 tickets=7 title_ticket=0
H1a-11 am read when=boot_end pending=0 tickets=7 title_ticket=0
H1a-11 probe am-after-boot done
"""


def verdicts(checks: list[tuple[str, str, str]]) -> list[str]:
    return [v for _, v, _ in checks]


def test_am_retest_passes_on_a_good_log() -> None:
    checks = probe.judge_am(AM_GOOD, "am-retest")
    assert verdicts(checks) == ["PASS"] * 4
    assert "0xd8e0c06b" in checks[3][2]


def test_part1_stop_is_a_fail_and_the_later_parts_are_not_run() -> None:
    checks = probe.judge_am(AM_STOPPED, "am-retest")
    assert verdicts(checks) == ["PASS", "FAIL", "NOT RUN", "NOT RUN"]
    assert "stop rule" in checks[1][2]


def test_a_ticket_count_that_moved_fails_part1() -> None:
    log = AM_GOOD.replace("when=p1 pending=0 tickets=7 title_ticket=0", "when=p1 pending=0 tickets=8 title_ticket=1")
    checks = probe.judge_am(log, "am-retest")
    assert checks[1][1] == "FAIL" and "ticket was left" in checks[1][2]


def test_refusal_and_p3_refused_before_the_test() -> None:
    assert verdicts(probe.judge_am("H1a-11 probe am-retest start\nH1a-11 am refused title installed\n", "am-retest")) == ["FAIL"]
    log = AM_GOOD.replace("H1a-11 am call=p3_start2 res=0xd8e0c06b\n", "H1a-11 am AM refused before the test\n")
    assert "refused before the test" in probe.judge_am(log, "am-retest")[3][2]


def test_part2_failure_is_a_fail_and_2_3_entry_skips_part1() -> None:
    log = AM_GOOD.replace("p2_finish res=0x00000000", "p2_finish res=0xc8804478")
    assert probe.judge_am(log, "am-retest")[2][1] == "FAIL"
    two_three = AM_GOOD.replace("probe am-retest", "probe am-retest-2-3")
    assert verdicts(probe.judge_am(two_three, "am-retest-2-3")) == ["PASS"] * 3


def test_empty_log_is_not_run_never_pass() -> None:
    assert set(verdicts(probe.judge_am("", "am-retest"))) == {"NOT RUN"}


def test_after_boot_compares_with_the_start_read_and_reports_h1a9() -> None:
    checks = probe.judge_am(AFTER_BOOT, "am-after-boot")
    assert verdicts(checks) == ["PASS", "PASS", "PASS"]
    assert "sys.free=555" in checks[2][2]
    only_boot = "\n".join(AFTER_BOOT.splitlines()[AM_GOOD.count("\n"):])
    assert probe.judge_am(only_boot, "am-after-boot")[0][1] == "NOT RUN"


def net_log(rates: dict[str, tuple[int, int]], *, clock_same: bool = True) -> str:
    lines = ["H1a-12 probe net-levers start", "H1a-12 net map512 res=0x00000000 mapped=1"]
    for step, (r1, r2) in rates.items():
        lines += [f"H1a-12 net step={step} run=1 bytes=100 ms=10 kBps={r1}", f"H1a-12 net step={step} run=2 bytes=100 ms=10 kBps={r2}"]
    lines += ["H1a-12 net clock when=before_c sys0=268 sys1=804 sys2=0",
              f"H1a-12 net clock when=after_c sys0=268 sys1={804 if clock_same else 268} sys2=0",
              "H1a-12 net step=d0 started input=1 debugger=1", "H1a-12 net step=d second_session res=0xd8e0c06b",
              "H1a-12 probe net-levers done"]
    return "\n".join(lines) + "\n"


def test_rate_table_applies_the_20_percent_rule_and_marks_as_built() -> None:
    rates = {"a0": (44, 44), "a": (50, 52), "b": (62, 63), "c": (70, 80), "d0": (29, 30), "d": (40, 41)}
    table = probe.net_table(probe.net_rates(probe.scan(net_log(rates))))
    lines = {line[1:3].strip(): line for line in table.splitlines()[1:]}
    assert "KEEP" in lines["b"] and "not kept" in lines["c"] and "KEEP" in lines["d"]
    assert all("over (b) as built" in lines[s] for s in ("c", "d0", "d")) and "over (b)" not in lines["b"]
    assert "[H0-9: 44 KiB/s]" in lines["a0"] and "[H0-9: 29 KiB/s]" in lines["d0"]


def test_one_run_below_the_rule_is_not_kept() -> None:
    rates = {"a": (50, 50), "b": (70, 59)}
    assert "not kept" in probe.net_table(probe.net_rates(probe.scan(net_log(rates)))).splitlines()[3]


def test_net_pass_lines() -> None:
    full = {s: (50, 50) for s in probe.NET_STEPS}
    checks = probe.judge_net(net_log(full))
    assert verdicts(checks) == ["PASS"] * 5
    assert probe.judge_net(net_log(full, clock_same=False))[2][1] == "FAIL"
    partial = probe.judge_net(net_log({"a0": (44, 44)}))
    assert partial[0][1] == "FAIL" and "(a)" not in partial[0][2][:0] + ""
    assert verdicts(probe.judge_net("")) == ["NOT RUN"]


def test_step_skipped_counts_as_recorded() -> None:
    log = net_log({s: (50, 50) for s in probe.NET_STEPS if s != "c"}) + "H1a-12 net step=c skipped app running\n"
    checks = probe.judge_net(log)
    assert checks[0][1] == "PASS" and checks[2][1] == "NOT RUN"


def test_row_ids_with_a_letter_parse_and_sort() -> None:
    text = "H1a-12 net x=1\nH0-9 net y=2\nH1a-11 am z=3\n"
    headings = [line for line in probe.render_tables(probe.parse_log(text)).splitlines() if line.startswith("==")]
    assert headings == ["== H0-9", "== H1a-11", "== H1a-12"]


class _Fake4961(socketserver.BaseRequestHandler):
    calls = 0

    def handle(self) -> None:
        if self.request.recv(1) == b"L":
            type(self).calls += 1  # the first fetch is the baseline: no probe has finished yet
            self.request.sendall((AM_GOOD if type(self).calls > 1 else "").encode())


def test_pick_then_wait_fetches_after_the_done_line_appears() -> None:
    texts = iter(["", AM_GOOD.replace("probe am-retest done", ""), AM_GOOD])
    said: list[str] = []
    out = probe.pick_then_wait(lambda: next(texts), "am-retest", said.append, "am-retest", poll_s=0, sleep=lambda s: None)
    assert out == AM_GOOD and "am-retest" in said[0]


def test_pick_then_wait_survives_a_down_server_and_times_out() -> None:
    def down() -> str:
        raise ConnectionRefusedError

    ticks = iter(range(100))
    with pytest.raises(TimeoutError, match="LOGFILE"):
        probe.pick_then_wait(down, "am-retest", lambda m: None, "am-retest", timeout_s=3, sleep=lambda s: None, clock=lambda: next(ticks))


def test_cli_with_a_logfile_and_with_a_fake_server(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "probe.log"
    path.write_text(AM_GOOD)
    assert probe.main(["am-retest", str(path)]) == 0
    assert capsys.readouterr().out.count("PASS") == 4
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Fake4961) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        assert probe.main(["--host", "127.0.0.1", "--port", str(port), "am-retest"]) == 0  # waits one poll
        server.shutdown()
    assert "part 3" in capsys.readouterr().out


def test_help_lists_each_driver(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        probe.main(["--help"])
    out = capsys.readouterr().out
    assert all(name in out for name in ("am-retest", "am-retest-2-3", "am-after-boot", "net-levers"))


def _receiver(sink: list[int], slow: bool = False, stop: threading.Event | None = None) -> tuple[socket.socket, threading.Thread]:
    stop = stop or threading.Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            first = conn.recv(1)
            total = 0
            conn.settimeout(5)
            while True:
                if slow:
                    stop.wait(5)
                    break
                chunk = conn.recv(65536)
                if not chunk:
                    break
                total += len(chunk)
            sink.append(total if first == probe.NET_COMMAND else -1)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread


def test_sender_sends_8mb_to_a_loopback_receiver() -> None:
    sink: list[int] = []
    listener, thread = _receiver(sink)
    with probe.connect_retry("127.0.0.1", listener.getsockname()[1], 2.0) as sock:
        sent, _, cut = probe.send_run(sock, cut_s=30.0)
        sock.shutdown(socket.SHUT_WR)
    thread.join(5)
    listener.close()
    assert sent == probe.MB8 and not cut and sink == [probe.MB8]


def test_sender_cut_stops_a_run_against_a_receiver_that_stops_reading() -> None:
    sink: list[int] = []
    stop = threading.Event()
    listener, thread = _receiver(sink, slow=True, stop=stop)
    with probe.connect_retry("127.0.0.1", listener.getsockname()[1], 2.0) as sock:
        sent, secs, cut = probe.send_run(sock, cut_s=0.5)
    stop.set()
    listener.close()
    assert cut and sent < probe.MB8 and secs < 3.0


def test_drive_net_levers_runs_twelve_runs_and_prompts_before_d0_and_after_d(monkeypatch: pytest.MonkeyPatch) -> None:
    starts = iter([0, 1, 1])
    monkeypatch.setattr(probe, "fetch_log", lambda host, port=0: "H1a-12 probe net-levers start\n" * next(starts) + "H1a-12 probe net-levers done\n")
    runs: list[str] = []
    monkeypatch.setattr(probe, "one_net_run", lambda host, port, cut, wait: runs.append("r") or "ok")
    prompts: list[str] = []
    said: list[str] = []
    text = probe.drive_net_levers("h", 1, said.append, lambda m: prompts.append(m) or "", poll_s=0, sleep=lambda s: None)
    assert len(runs) == 12 and "net-levers" in text
    assert len(prompts) == 2 and "start input" in prompts[0] and "Stop input" in prompts[1]
    order = [m.split(" run")[0] for m in said if " run " in m]
    assert order.index("(d0)") > order.index("(c)")
