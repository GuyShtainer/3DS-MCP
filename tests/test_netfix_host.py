"""B5 N3a: the fixture host (T12b, T15, T16, T17, T35, and the start, phase and latch paths). Real loopback sockets.

Time limits here are generous on purpose (the suite runs on a loaded machine). What makes a check mean something is the
order of events (a stop returned while the stuck handler was still running), not a tight number of milliseconds.
"""
from __future__ import annotations

import asyncio
import errno
import json
import socket
import stat
import threading
import time
from pathlib import Path

import pytest

from threeds_mcp.netfix import host as host_mod
from threeds_mcp.netfix import netlog
from threeds_mcp.netfix import stub as stub_mod
from threeds_mcp.netfix.api import BY_HAND, NetRefused

ROOT = Path(__file__).resolve().parent.parent
PLAN = json.loads((ROOT / "tests/data/netfix/plan_basic.json").read_text())
LOOPBACK = "127.0.0.1"
PATIENCE_S = 20.0
STUCK_S = 6.0


def wait_until(condition, timeout=PATIENCE_S):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the condition never became true"
        time.sleep(0.01)


def fetch(port, path="/ping"):
    with socket.create_connection((LOOPBACK, port), timeout=PATIENCE_S) as sock:
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        chunks = b""
        while chunk := sock.recv(65536):
            chunks += chunk
    return chunks


def refused(port):
    try:
        socket.create_connection((LOOPBACK, port), timeout=PATIENCE_S).close()
    except ConnectionRefusedError:
        return True
    return False


def free_port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


@pytest.fixture
def made():
    hosts = []

    def make(note=None):
        host = host_mod.FixtureHost(note)
        hosts.append(host)
        return host
    yield make
    for host in hosts:
        host.stop("test end")


def start(host, folder, plan=PLAN, lifetime_s=600, **kwargs):
    kwargs.setdefault("bind_host", LOOPBACK)
    kwargs.setdefault("peer", LOOPBACK)
    return host.start(str(folder), plan, lifetime_s=lifetime_s, **kwargs)


class Stuck:
    """A reply handler that ignores cancel for ``STUCK_S``, as a real coroutine that swallows it would."""

    def __init__(self, monkeypatch):
        self.entered, self.finished = threading.Event(), threading.Event()

        async def deliver(stub, reader, writer, reply, data):
            self.entered.set()
            end = time.monotonic() + STUCK_S
            while time.monotonic() < end:
                try:
                    await asyncio.sleep(end - time.monotonic())
                except asyncio.CancelledError:
                    pass
            self.finished.set()
            return False
        monkeypatch.setattr(stub_mod.Stub, "_deliver", deliver)

    def hang(self, port):
        sock = socket.create_connection((LOOPBACK, port), timeout=PATIENCE_S)
        sock.sendall(b"GET /ping HTTP/1.1\r\n\r\n")
        assert self.entered.wait(PATIENCE_S)
        return sock


# ---- start and its files ---------------------------------------------------------------------------------------

def test_start_serves_and_writes_private_files(made, tmp_path):
    host = made()
    assert (host.state, host.running) == ("idle", False)
    outcome = start(host, tmp_path)
    assert (host.state, host.running) == ("up", True)
    assert set(outcome.ports) == {"api", "raw", "echo"}
    assert b"pong" in fetch(outcome.ports["api"])
    address = Path(outcome.address_file)
    assert address == (tmp_path / "net" / "address.txt").resolve() and address.is_absolute()
    lines = address.read_text(encoding="ascii").splitlines()
    assert lines[1:] == [f"{name}={LOOPBACK}:{outcome.ports[name]}" for name in ("api", "raw", "echo")]
    marker = json.loads((tmp_path / "net" / "netfix.json").read_text())
    assert marker["services"] == 3 and marker["pid"] > 0 and marker["started"] > 0
    for name in ("address.txt", "netfix.json", "requests.jsonl"):
        assert stat.S_IMODE((tmp_path / "net" / name).stat().st_mode) == 0o600
    assert len(outcome.script_sha1) == 40


def test_t35_a_fresh_nonce_per_start_changes_the_file_hash(made, tmp_path):
    fixed = dict(PLAN, services=[dict(PLAN["services"][0], port=free_port())], phases=[])
    host, seen = made(), []
    for _ in range(2):
        outcome = start(host, tmp_path, fixed)
        seen.append(Path(outcome.address_file).read_bytes())
        assert host.stop("again").stopped
    first, second = (data.decode("ascii").splitlines() for data in seen)
    assert first[1:] == second[1:]  # the same address
    for lines in (first, second):
        key, value = lines[0].split("=")
        assert key == "nonce" and len(value) == 32 and int(value, 16) >= 0
    assert first[0] != second[0] and seen[0] != seen[1]


def test_a_second_start_while_up_is_busy(made, tmp_path):
    host = made()
    ports = start(host, tmp_path).ports
    with pytest.raises(NetRefused) as caught:
        start(host, tmp_path)
    assert caught.value.reason == "busy"
    assert b"pong" in fetch(ports["api"])


@pytest.mark.parametrize("bind_host, peer", [("0.0.0.0", LOOPBACK), ("", LOOPBACK), (LOOPBACK, "")])
def test_a_wildcard_bind_or_no_peer_is_refused(made, tmp_path, bind_host, peer):
    host = made()
    with pytest.raises(NetRefused) as caught:
        start(host, tmp_path, bind_host=bind_host, peer=peer)
    assert caught.value.reason == "net_no_route" and host.state == "idle"
    assert not (tmp_path / "net").exists()


def test_a_run_folder_in_a_git_tree_is_refused_with_nothing_bound(made, tmp_path):
    (tmp_path / ".git").mkdir()
    port = free_port()
    host = made()
    with pytest.raises(NetRefused) as caught:
        start(host, tmp_path, dict(PLAN, services=[dict(PLAN["services"][0], port=port)], phases=[]))
    assert caught.value.reason == "path_policy" and refused(port)


def two_services(first_port, second_port):
    api = dict(PLAN["services"][0], port=first_port)
    other = dict(api, name="other", port=second_port)
    return dict(PLAN, services=[api, other], phases=[])


def test_a_port_clash_undoes_the_half_bind(made, tmp_path):
    first = free_port()
    with socket.socket() as taken:
        taken.bind((LOOPBACK, 0))
        taken.listen()
        host = made()
        threads = threading.active_count()
        with pytest.raises(NetRefused) as caught:
            start(host, tmp_path, two_services(first, taken.getsockname()[1]))
        assert caught.value.reason == "net_port_busy" and host.state == "idle"
        assert refused(first)
        assert not (tmp_path / "net" / "address.txt").exists()
        assert not (tmp_path / "net" / "netfix.json").exists()
        wait_until(lambda: threading.active_count() == threads)
    assert start(host, tmp_path).ports  # nothing is left over


def test_a_rollback_that_does_not_close_is_unconfirmed(made, tmp_path, monkeypatch):
    async def stop_that_leaves_listeners(stub, timeout_s=3.0):
        return True
    with socket.socket() as taken:
        taken.bind((LOOPBACK, 0))
        taken.listen()
        monkeypatch.setattr(stub_mod.Stub, "stop", stop_that_leaves_listeners)
        host = made()
        with pytest.raises(NetRefused) as caught:
            start(host, tmp_path, two_services(free_port(), taken.getsockname()[1]))
    assert caught.value.reason == "net_stop_unconfirmed" and host.state == "stop_unconfirmed"
    with pytest.raises(NetRefused) as again:
        start(host, tmp_path)
    assert again.value.reason == "busy"


def test_a_failed_address_write_stops_what_was_bound(made, tmp_path, monkeypatch):
    port = free_port()

    def fail(path, data):
        raise OSError("disk full")
    monkeypatch.setattr(host_mod, "write_evidence", fail)
    host = made()
    with pytest.raises(OSError):
        start(host, tmp_path, dict(PLAN, services=[dict(PLAN["services"][0], port=port)], phases=[]))
    assert host.state == "stopped" and refused(port)


# ---- counters and the log --------------------------------------------------------------------------------------

def test_t12b_counters_are_exact_while_requests_arrive(made, tmp_path):
    host = made()
    port = start(host, tmp_path).ports["api"]
    sent, failures = 60, []

    def send():
        try:
            for _ in range(sent):
                fetch(port)
        except Exception as error:  # reported by the main thread
            failures.append(error)
    sender = threading.Thread(target=send)
    sender.start()
    seen = []
    while len(seen) < 200 or sender.is_alive():
        seen.append(host.counters()["routes"]["api/GET /ping"]["requests"])
        time.sleep(0.001)
    sender.join(PATIENCE_S)
    assert not failures and seen == sorted(seen)
    assert host.counters()["routes"]["api/GET /ping"]["requests"] == sent
    assert host.stop("done").stopped
    assert host.counters()["routes"]["api/GET /ping"]["requests"] == sent  # kept after the stop
    log = netlog.read_log(str(tmp_path / "net" / "requests.jsonl"))
    assert log.ok and log.lines == sent


def test_log_entries_hold_placeholders_and_no_field_the_stub_cannot_know(made, tmp_path):
    host = made()
    port = start(host, tmp_path).ports["api"]
    fetch(port, f"/at/{LOOPBACK}?password=hunter2")  # the stub drops the query
    assert host.stop("done").stopped
    text = (tmp_path / "net" / "requests.jsonl").read_text()
    assert LOOPBACK not in text and "hunter2" not in text and "[fixture address]" in text
    entry = json.loads(text)
    assert entry["unexpected"] is True and entry["matched"] is None and entry["reply"] == "404"
    assert entry["peer"] == "[console address]"
    assert not {"header_names", "body_len", "body_sha256", "body_head"} & set(entry)


def test_a_full_log_counts_log_capped(made, tmp_path, monkeypatch):
    monkeypatch.setattr(netlog.LogWriter.__init__, "__defaults__", (10,))
    host = made()
    port = start(host, tmp_path).ports["api"]
    assert b"pong" in fetch(port)
    wait_until(lambda: host.counters()["log_capped"] == 1)


def test_counters_before_any_start_are_refused(made):
    with pytest.raises(NetRefused) as caught:
        made().counters()
    assert caught.value.reason == "net_not_running"


def test_the_loops_own_error_report_holds_no_address(made, tmp_path, caplog):
    host = made()
    start(host, tmp_path)
    reported = threading.Event()
    loop = host._fixture.loop  # noqa: SLF001

    def report():  # what asyncio does when accept fails with no file handles left
        loop.call_exception_handler({"message": f"socket.accept() out of system resource ({LOOPBACK})",
                                     "exception": OSError(24, f"too many open files at {LOOPBACK}"),
                                     "socket": f"<socket laddr=('{LOOPBACK}', 1)>"})  # fmt: skip
        reported.set()

    loop.call_soon_threadsafe(report)
    assert reported.wait(PATIENCE_S)
    assert "OSError" in caplog.text and LOOPBACK not in caplog.text


def test_a_path_is_scrubbed_of_the_home_folder_and_an_email_before_it_is_logged(made, tmp_path):
    email, home = "someone" + "@" + "example.com", str(Path.home().resolve())
    host = made()
    fetch(start(host, tmp_path).ports["api"], f"/x/{email}")
    fetch(host.ports["api"], f"/y{home}/notes")
    host.stop("end")
    log = (tmp_path / "net" / "requests.jsonl").read_text()
    assert log.count("\n") == 2 and email not in log and home not in log


def test_a_bind_error_never_carries_its_text_out(made, tmp_path, monkeypatch):
    async def no_bind(_self):
        raise OSError(errno.EADDRNOTAVAIL, f"cannot assign {LOOPBACK}")

    monkeypatch.setattr(stub_mod.Stub, "start", no_bind)
    with pytest.raises(OSError) as caught:
        start(made(), tmp_path)
    assert caught.value.errno == errno.EADDRNOTAVAIL and LOOPBACK not in str(caught.value)


# ---- stop ------------------------------------------------------------------------------------------------------

def test_t15_stop_closes_listeners_joins_and_is_idempotent(made, tmp_path):
    host = made()
    threads = threading.active_count()
    ports = start(host, tmp_path).ports
    with socket.create_connection((LOOPBACK, ports["api"]), timeout=PATIENCE_S) as slow:
        slow.sendall(b"GET /ping HTTP/1.1\r\n")  # never finished
        time.sleep(0.2)
        began = time.monotonic()
        outcome = host.stop("end", timeout_s=8.0)
        assert outcome.stopped and time.monotonic() - began < 5.0  # well under the 10 s idle limit of a connection
        try:
            assert slow.recv(16) == b""
        except ConnectionResetError:
            pass
    assert (host.state, host.running) == ("stopped", False)
    assert refused(ports["api"]) and refused(ports["raw"])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind((LOOPBACK, ports["echo"]))
    assert threading.active_count() == threads
    assert not (tmp_path / "net" / "netfix.json").exists()
    assert host.stop("again").stopped and host.state == "stopped"


def test_stop_of_a_host_that_never_started_is_confirmed(made):
    host = made()
    assert host.stop("end").stopped and host.state == "idle"


def test_t16_a_handler_that_ignores_cancel_leaves_the_stop_unconfirmed(made, tmp_path, monkeypatch):
    stuck = Stuck(monkeypatch)
    host = made()
    port = start(host, tmp_path).ports["api"]
    with stuck.hang(port):
        began = time.monotonic()
        outcome = host.stop("end", timeout_s=0.5)
        took = time.monotonic() - began
        assert not stuck.finished.is_set(), "stop waited for the stuck handler"
        assert not outcome.stopped and took < STUCK_S - 1.0
        assert outcome.detail and LOOPBACK not in outcome.detail
        assert (host.state, host.running) == ("stop_unconfirmed", False)
        with pytest.raises(NetRefused) as caught:
            start(host, tmp_path)
        assert caught.value.reason == "busy"
        assert stuck.finished.wait(PATIENCE_S)
    assert host.stop("again").stopped is False and host.state == "stop_unconfirmed"
    assert (tmp_path / "net" / "netfix.json").exists()
    with pytest.raises(NetRefused):
        start(host, tmp_path)


def test_stop_in_background_runs_one_helper_and_is_a_noop_once_unconfirmed(made, tmp_path, monkeypatch):
    stuck = Stuck(monkeypatch)
    monkeypatch.setattr(host_mod, "STOP_BOUND_S", 0.5)
    host, told = made(), []
    port = start(host, tmp_path).ports["api"]
    with stuck.hang(port):
        began = time.monotonic()
        for _ in range(3):
            host.stop_in_background("latch", told.append)
        assert time.monotonic() - began < 0.4 and not told  # the caller is never held
        wait_until(lambda: told)
        host.stop_in_background("latch", told.append)
        time.sleep(1.0)
        assert len(told) == 1 and host.state == "stop_unconfirmed"


def test_stop_in_background_is_a_noop_while_a_direct_stop_runs(made, tmp_path, monkeypatch):
    stuck = Stuck(monkeypatch)
    host, told, outcomes = made(), [], []
    port = start(host, tmp_path).ports["api"]
    with stuck.hang(port):
        direct = threading.Thread(target=lambda: outcomes.append(host.stop("end", timeout_s=1.0)))
        direct.start()
        wait_until(lambda: host.stopping)
        host.stop_in_background("latch", told.append)
        direct.join(PATIENCE_S)
        time.sleep(1.0)
    assert [o.stopped for o in outcomes] == [False] and told == []


# ---- lifetime bound and latch ----------------------------------------------------------------------------------

def test_t17_the_lifetime_bound_stops_through_the_helper(made, tmp_path):
    lines, callers = [], []

    def note(line):
        lines.append(line)
        callers.append(threading.current_thread().name)
    host = made(note)
    began = time.monotonic()
    port = start(host, tmp_path, lifetime_s=1).ports["api"]  # the plan says 1200 s: the argument wins
    wait_until(lambda: host.state == "stopped", timeout=10.0)
    assert time.monotonic() - began >= 1.0
    assert lines == [{"event": "netfix", "what": "lifetime"}]
    assert callers == [host_mod.HELPER_NAME]  # not on the stub's loop
    assert refused(port)


def test_an_unconfirmed_lifetime_stop_reaches_on_unconfirmed(made, tmp_path, monkeypatch):
    stuck = Stuck(monkeypatch)
    monkeypatch.setattr(host_mod, "STOP_BOUND_S", 0.5)
    told = []

    def broken_note(line):
        raise RuntimeError("no transcript")
    host = made(broken_note)
    port = start(host, tmp_path, lifetime_s=1, on_unconfirmed=told.append).ports["api"]
    with stuck.hang(port):
        wait_until(lambda: told)
    assert len(told) == 1 and host.state == "stop_unconfirmed"


def test_a_latch_reason_stops_the_fixture(made, tmp_path):
    latched, lines, asked = [], [], []

    def latch_reason():
        asked.append(1)
        return latched[0] if latched else None
    host = made(lines.append)
    port = start(host, tmp_path, latch_reason=latch_reason).ports["api"]
    wait_until(lambda: asked)
    assert host.state == "up"
    latched.append("something")
    wait_until(lambda: host.state == "stopped")
    assert refused(port) and lines == []


def test_a_latch_that_lands_during_a_start_stops_the_fixture_after_it(made, tmp_path, monkeypatch):
    host, told = made(), []
    real = host_mod.write_evidence

    def latch_mid_start(path, data):
        host.stop_in_background("latch", told.append)
        real(path, data)
    monkeypatch.setattr(host_mod, "write_evidence", latch_mid_start)
    port = start(host, tmp_path).ports["api"]
    wait_until(lambda: host.state == "stopped")
    assert refused(port) and told == []


# ---- phases ----------------------------------------------------------------------------------------------------

def test_phase_switches_and_clears(made, tmp_path):
    host = made()
    port = start(host, tmp_path).ports["api"]
    host.phase("outage")
    with pytest.raises(ConnectionResetError):
        fetch(port)
    host.phase("")
    assert b"pong" in fetch(port)
    with pytest.raises(NetRefused) as caught:
        host.phase("nothing")
    assert caught.value.reason == "bad_argument"
    assert host.stop("end").stopped
    with pytest.raises(NetRefused) as after:
        host.phase("outage")
    assert after.value.reason == "net_not_running"


def test_a_failed_rebind_stops_the_fixture(made, tmp_path):
    port = free_port()
    plan = dict(PLAN, services=[dict(PLAN["services"][0], port=port)],
                phases=[{"name": "gone", "service": "api", "fault": "refuse"}])
    host = made()
    start(host, tmp_path, plan)
    host.phase("gone")
    assert refused(port)
    with socket.socket() as taken:
        taken.bind((LOOPBACK, port))
        taken.listen()
        with pytest.raises(NetRefused) as caught:
            host.phase("")
    assert caught.value.reason == "net_port_busy" and host.state == "stopped"
    assert host.ended_by == "a failed phase change"  # a later check must not pass on what was never counted


def test_a_failed_rebind_with_a_stuck_handler_is_unconfirmed(made, tmp_path, monkeypatch):
    stuck = Stuck(monkeypatch)
    monkeypatch.setattr(host_mod, "STOP_BOUND_S", 0.5)
    port = free_port()
    plan = dict(PLAN, services=[dict(PLAN["services"][0], port=port)],
                phases=[{"name": "gone", "service": "api", "fault": "refuse"}])
    host = made()
    start(host, tmp_path, plan)
    with stuck.hang(port), socket.socket() as taken:
        host.phase("gone")
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        taken.bind((LOOPBACK, port))
        taken.listen()
        with pytest.raises(NetRefused) as caught:
            host.phase("")
        assert caught.value.reason == "net_stop_unconfirmed" and host.state == "stop_unconfirmed"
        assert host.ended_by == "a failed phase change"


def test_a_failed_restart_keeps_why_the_last_fixture_ended(made, tmp_path):
    host = made()
    start(host, tmp_path, lifetime_s=0.3)
    wait_until(lambda: host.state == "stopped")
    why = host.ended_by
    assert why
    with socket.socket() as taken:
        taken.bind((LOOPBACK, 0))
        taken.listen()
        with pytest.raises(NetRefused):
            start(host, tmp_path, two_services(free_port(), taken.getsockname()[1]))
    assert host.ended_by == why  # its counters are still what a check reads
    start(host, tmp_path)
    assert host.ended_by == ""


def test_only_the_tools_own_stop_leaves_no_reason(made, tmp_path):
    host = made()
    start(host, tmp_path)
    assert host.stop(BY_HAND).stopped and host.ended_by == ""
    start(host, tmp_path)
    assert host.stop("run end").stopped and host.ended_by == "run end"


def test_a_dead_server_thread_is_a_reason(made, tmp_path):
    host = made()
    start(host, tmp_path)
    real = host._fixture.thread
    host._fixture.thread = threading.Thread(target=lambda: None)  # never started: not alive
    try:
        assert host.state == "up" and host.ended_by == "its thread died"
    finally:
        host._fixture.thread = real
