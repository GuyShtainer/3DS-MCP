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

# The lines below are the format strings of rosalina-mcp/src/glue/mcp_probe.c, filled in by hand.
def _reads(when: str, tickets: int = 7, title_pending: int = 0, title_ticket: int = 0, installed: int = 0) -> str:
    return (f"H1a-11 am reads when={when} pending=0 pend_res=0x00000000 title_pending={title_pending} tickets={tickets} "
            f"tk_res=0x00000000 title_ticket={title_ticket} tkl_res=0x00000000 installed={installed} tl_res=0x00000000")


AM_GOOD = "\n".join([
    "H1a-11 probe am-retest start",
    "H1a-11 am am-retest amInit res=0x00000000",
    "H1a-11 am cia res=0x00000000 size=1048576 tid_lo=0x00000001",
    _reads("refusal_check"),
    _reads("p1_start"),
    "H1a-11 am p1 step=start begin",
    "H1a-11 am p1 step=start res=0x00000000 invalid_state=0",
    "H1a-11 am p1 step=write16k res=0x00000000 bytes=16384",
    "H1a-11 am p1 step=cancel begin",
    "H1a-11 am p1 step=cancel res=0x00000000 invalid_state=0",
    _reads("p1_after_cancel"),
    _reads("p2_start"),
    "H1a-11 am p2 step=title_db res=0x00000000 available=1",
    "H1a-11 am p2 step=start begin",
    "H1a-11 am p2 step=start res=0x00000000 invalid_state=0",
    "H1a-11 am p2 step=write res=0x00000000 bytes=1048576 of=1048576",
    "H1a-11 am p2 step=finish begin",
    "H1a-11 am p2 step=finish res=0x00000000",
    _reads("p2_after_install", installed=1, title_ticket=1),
    "H1a-11 am p2 step=delete_title res=0x00000000",
    "H1a-11 am p2 step=delete_ticket res=0x00000000",
    _reads("p2_after_delete"),
    "H1a-11 am p2 result install=0x00000000",
    _reads("p3_start"),
    "H1a-11 am p3a step=start begin",
    "H1a-11 am p3a step=start res=0x00000000 invalid_state=0",
    "H1a-11 am p3a step=cancel begin",
    "H1a-11 am p3a step=cancel res=0x00000000 invalid_state=0",
    "H1a-11 am p3 second_start res=0xd8e0c06b",
    _reads("p3_end"),
    "H1a-11 probe am-retest done",
]) + "\n"

AM_STOPPED = "\n".join([
    "H1a-11 probe am-retest start",
    _reads("refusal_check"),
    _reads("p1_start"),
    "H1a-11 am p1 step=start begin",
    "H1a-11 am p1 step=start res=0x00000000 invalid_state=0",
    "H1a-11 am p1 step=write16k res=0x00000000 bytes=16384",
    "H1a-11 am p1 step=cancel begin",
    "H1a-11 am p1 step=cancel res=0xd8e0c06b invalid_state=1",
    _reads("p1_after_cancel"),
    "H1a-11 am stop part=1 why=cancel res=0xd8e0c06b invalid_state=1: no later AM step in this boot; parts 2 and 3 run after the reboot (am-retest-2-3)",
    "H1a-11 probe am-retest done",
]) + "\n"

AFTER_BOOT = AM_GOOD + "\n".join([
    "H0-6 mem when=start net=0 APP free=1 used=1 size=2 SYS free=555 used=1 size=2 BASE free=1 used=1 size=2",
    "H1a-11 probe am-after-boot start",
    "H1a-11 am am-after-boot amInit res=0x00000000",
    _reads("boot_start"),
    _reads("boot_end"),
    "H1a-11 probe am-after-boot done",
]) + "\n"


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
    log = AM_GOOD.replace(_reads("p1_after_cancel"), _reads("p1_after_cancel", tickets=8, title_ticket=1))
    checks = probe.judge_am(log, "am-retest")
    assert checks[1][1] == "FAIL" and "ticket was left" in checks[1][2]


def test_refusal_and_p3_refused_before_the_test() -> None:
    assert verdicts(probe.judge_am("H1a-11 probe am-retest start\nH1a-11 am refused why=title_installed: no AM change was made\n", "am-retest")) == ["FAIL"]
    log = AM_GOOD.replace("H1a-11 am p3 second_start res=0xd8e0c06b\n", "H1a-11 am p3 AM refused before the test (first start answered InvalidState): no second start\n")
    assert "refused before the test" in probe.judge_am(log, "am-retest")[3][2]


def test_part2_failure_is_a_fail_and_2_3_entry_skips_part1() -> None:
    log = AM_GOOD.replace("p2 step=finish res=0x00000000", "p2 step=finish res=0xc8804478")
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


def test_after_boot_shows_refused_when_the_title_is_installed() -> None:
    log = AFTER_BOOT + "\nH1a-11 am boot step=refused installed=1"
    assert "refused" in probe.judge_am(log, "am-after-boot")[1][2]


NL = "H1a-12 net-levers"


def net_log(rates: dict[str, tuple[int, int]], *, clock_same: bool = True) -> str:
    lines = ["H1a-12 probe net-levers start",
             f"{NL} begin port=4962 cut_ms=60000 total=8388608 runs=2 recv_prio=0x21 writer_prio=0x30 core=1",
             f"{NL} arena map addr=0x0e000000 size=0x80000 res=0x00000000 got=0x0e000000", f"{NL} arena kept=0x80000 big=1"]
    for step, (r1, r2) in rates.items():
        for n, rate in ((1, r1), (2, r2)):
            lines += [f"{NL} run step={step} n={n} bytes=100 ms=10 kibps={rate} recv=100 dropped=0 cut=0",
                      f"{NL} run_detail step={step} n={n} recv_rc=0 write_res=0x00000000 writes=1 write_max_ms=5 flush=0x00000000 flush_ms=1 sess2_err=0"]
    lines += [f"{NL} clock when=before_c clk=268 higher=804 l2=0 res=0x00000000", f"{NL} clock boost svcKernelSetState(10,3) res=0x00000000",
              f"{NL} clock when=during_c clk=804 higher=804 l2=1 res=0x00000000",
              f"{NL} clock restore svcKernelSetState(10,0) res=0x00000000",
              f"{NL} clock when=after_restore clk=268 higher={804 if clock_same else 268} l2=0 res=0x00000000",
              f"{NL} clock triple_equal={1 if clock_same else 0}",
              f"{NL} gate step=d0 go=1 menu_shut=1 soc_refs=3 soc_enabled=1 buffers_set_socket_alive=1",
              f"{NL} sess2 srvGetServiceHandle res=0x00000000 handle=1 (no second SOCU_Initialize)",
              f"{NL} all steps done", "H1a-12 probe net-levers done"]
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
    log = net_log({s: (50, 50) for s in probe.NET_STEPS if s != "c"}) + f"{NL} step=c skipped: an app runs (APP used=4096)\n"
    checks = probe.judge_net(log)
    assert checks[0][1] == "PASS" and checks[2][1] == "NOT RUN"


def test_row_ids_with_a_letter_parse_and_sort() -> None:
    text = "H1a-12 net-levers x=1\nH0-9 net y=2\nH1a-11 am z=3\n"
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
            conn.sendall(b"NL1 step=a0 run=1 go\n")  # the console speaks first; the Mac sends no command byte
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
            sink.append(total)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread


def test_sender_sends_8mb_to_a_loopback_receiver() -> None:
    sink: list[int] = []
    listener, thread = _receiver(sink)
    with probe.connect_retry("127.0.0.1", listener.getsockname()[1], 2.0) as sock:
        # Read the go line first: closing with it unread makes the OS send a reset, and the receiver loses its count.
        assert probe.GO_LINE.match(probe.read_line(sock))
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


def test_net_connection_reads_the_go_line_then_sends_8mb() -> None:
    sink: list[int] = []
    listener, thread = _receiver(sink)
    kind, step, run, out = probe.net_connection("127.0.0.1", listener.getsockname()[1], 30.0, 2.0, lambda m: "")
    thread.join(5)
    listener.close()
    assert (kind, step, run) == ("run", "a0", 1) and out.startswith(f"sent {probe.MB8} bytes in ") and sink == [probe.MB8]


def test_net_connection_gate_asks_guy_then_sends_g() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    got: list[bytes] = []

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.sendall(b"NL1 gate=d0\n")
            got.append(conn.recv(1))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    prompts: list[str] = []
    res = probe.net_connection("127.0.0.1", listener.getsockname()[1], 30.0, 2.0, lambda m: prompts.append(m) or "")
    thread.join(5)
    listener.close()
    assert got == [b"g"] and "start input" in prompts[0] and res[:2] == ("gate", "d0")


def _drive(monkeypatch: pytest.MonkeyPatch, script: list[tuple[str, str, int, str]], **kw: object) -> tuple[list[str], list[str], str]:
    done_lines = iter([0, 1])  # count of `done` lines before the drive, then after it
    monkeypatch.setattr(probe, "fetch_log", lambda host, port=0: "H1a-12 probe net-levers done\n" * next(done_lines))
    it = iter(script)
    monkeypatch.setattr(probe, "net_connection", lambda host, port, cut, wait, ask: _next(it, ask))
    prompts: list[str] = []
    said: list[str] = []
    text = probe.drive_net_levers("h", 1, said.append, lambda m: prompts.append(m) or "", poll_s=0, sleep=lambda s: None, **kw)
    return said, prompts, text


def _next(it, ask):
    item = next(it)
    if item[0] == "gate":
        ask("gate")
    return item


def _script(skip_c: bool) -> list[tuple[str, str, int, str]]:
    out: list[tuple[str, str, int, str]] = []
    for step in probe.NET_STEPS:
        if skip_c and step == "c":
            continue
        if step == "d0":
            out.append(("gate", "d0", 0, "gate passed"))
        out += [("run", step, r, "ok") for r in range(1, probe.NET_RUNS_PER_STEP + 1)]
    return out


def test_drive_net_levers_runs_twelve_runs_gates_before_d0_and_prompts_after_d(monkeypatch: pytest.MonkeyPatch) -> None:
    said, prompts, text = _drive(monkeypatch, _script(False))
    assert sum(m.startswith("(") for m in said) == 12 and "net-levers" in text
    assert len(prompts) == 2 and "Stop input" in prompts[1]
    order = [m.split(" run")[0] for m in said if m.startswith("(")]
    assert order.index("(d0)") > order.index("(c)")


def test_drive_net_levers_follows_a_console_that_skips_c_and_ignores_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    said, prompts, _ = _drive(monkeypatch, _script(True), skip=("a",))
    assert sum(m.startswith("(") for m in said) == 10 and not any("(c) run" in m for m in said)
    assert any("(d0) run 2" in m for m in said) and any("(d) run 2" in m for m in said)
    assert any("--skip is ignored" in m for m in said) and "Stop input" in prompts[-1]



def test_drive_net_levers_goes_on_after_a_first_line_error_and_always_asks_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(False)
    script[-2] = ("error", "", 0, "unexpected first line ''")  # (d) run 1 sends no line
    said, prompts, _ = _drive(monkeypatch, script)
    assert any("unexpected first line" in m for m in said) and any("(d) run 2" in m for m in said)
    assert len(prompts) == 2 and "Stop input" in prompts[1]


def test_drive_net_levers_stops_on_no_connection_but_still_asks_stop_after_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    script = [("run", "a0", 1, "ok"), ("gate", "d0", 0, "gate passed"), ("noconn", "", 0, "no connection (x)")]
    said, prompts, _ = _drive(monkeypatch, script)
    assert len(prompts) == 2 and "Stop input" in prompts[1]
    _, prompts, _ = _drive(monkeypatch, [("noconn", "", 0, "no connection (x)")])
    assert prompts == []


def test_drive_net_levers_runs_the_neutral_step_before_the_stop_prompt_even_when_it_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    def neutral() -> None:
        order.append("neutral")
        raise OSError("down")

    done_lines = iter([0, 1])
    monkeypatch.setattr(probe, "fetch_log", lambda host, port=0: "H1a-12 probe net-levers done\n" * next(done_lines))
    it = iter(_script(False))
    monkeypatch.setattr(probe, "net_connection", lambda host, port, cut, wait, ask: _next(it, ask))
    prompts: list[str] = []

    def ask(m: str) -> str:
        order.append("prompt:" + m[:10])
        prompts.append(m)
        return ""

    try:
        probe.drive_net_levers("h", 1, lambda m: None, ask, poll_s=0, sleep=lambda s: None, neutral=neutral)
    except OSError:
        pass
    stop = [i for i, o in enumerate(order) if o == "neutral"]
    assert stop and any("Stop input" in p for p in prompts)
    assert order.index("neutral") < max(i for i, o in enumerate(order) if o.startswith("prompt:"))
