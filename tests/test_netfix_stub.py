"""B5 N1a: the HTTP stub (T1-T5, T9 for stub.py, T14 for every netfix module). Real loopback sockets."""
from __future__ import annotations

import ast
import asyncio
import base64
import copy
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from threeds_mcp.netfix import script
from threeds_mcp.netfix import stub as stub_mod
from threeds_mcp.netfix.stub import PlanError, Stub, StubFailed

ROOT = Path(__file__).resolve().parent.parent
PLAN = json.loads((ROOT / "tests/data/netfix/plan_basic.json").read_text())
NETFIX = ROOT / "threeds_mcp" / "netfix"


class Harness:
    """A stub on its own thread and loop, the way the host will run it."""

    def __init__(self, plan, log=None):
        self.stub = Stub(plan, log=log)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.ports = self.call(self.stub.start())

    def call(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self):
        self.call(self.stub.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture
def harness():
    made = []

    def make(plan=PLAN, log=None):
        item = Harness(plan, log)
        made.append(item)
        return item
    yield make
    for item in made:
        item.close()


def one_service_plan(replies, then="repeat_last", method="*", phases=()):
    return {"format": 1, "max_s": 60, "services": [
        {"name": "api", "kind": "http", "port": 0, "routes": [
            {"id": "r", "method": method, "path": "/x", "then": then, "replies": replies}]}],
        "phases": list(phases)}


def request(port, path="/data", method="GET", timeout=5.0, extra=b""):
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall(f"{method} {path} HTTP/1.1\r\nHost: x\r\n".encode() + extra + b"\r\n")
    return sock


def read_all(sock):
    chunks = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def fetch(port, path="/data", method="GET"):
    with request(port, path, method) as sock:
        raw = read_all(sock)
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), head, body


def test_t1_routes_reply_in_order_then_repeat_last(harness):
    api = harness().ports["api"]
    got = [fetch(api)[0] for _ in range(3)]
    assert got == [503, 200, 200]
    status, head, body = fetch(api)
    assert body == b'{"items": [1, 2, 3]}' and b"Connection: close" in head
    assert fetch(api, "/data", "POST")[0] == 200          # method "*" matches POST
    assert fetch(api, "/ping", "POST")[0] == 404          # a GET-only route does not


def test_unmatched_route_is_404_and_counted_unexpected(harness):
    item = harness()
    assert fetch(item.ports["api"], "/nope")[0] == 404
    assert item.stub.counters()["unexpected"] == 1


def test_chunked_request_body_gets_400_and_counts_unexpected(harness):
    item = harness()
    with request(item.ports["api"], "/ping", "POST", extra=b"Transfer-Encoding: chunked\r\n") as sock:
        assert read_all(sock).startswith(b"HTTP/1.1 400")
    assert item.stub.counters()["unexpected"] == 1


def test_oversize_header_is_refused(harness):
    item = harness()
    with request(item.ports["api"], "/ping", extra=b"X-Pad: " + b"a" * 20000 + b"\r\n") as sock:
        assert read_all(sock).startswith(b"HTTP/1.1 431")


def test_log_hook_is_called_once_per_request(harness):
    seen = []
    item = harness(log=seen.append)
    fetch(item.ports["api"], "/ping")
    assert len(seen) == 1 and seen[0]["route"] == "GET /ping" and seen[0]["status"] == 200


def test_t2_timeout_holds_with_no_byte(harness):
    item = harness(one_service_plan([{"fault": "timeout"}]))
    sock = request(item.ports["api"], "/x", timeout=0.5)
    received = b""
    with pytest.raises(socket.timeout):
        received = sock.recv(100)
    sock.close()
    assert received == b""
    assert item.stub.counters()["routes"]["api/r"]["faults_served"] == 1


def test_t3_slow_paces_first_byte_and_rate(harness):
    body = base64.b64encode(b"z" * 880).decode()
    item = harness(one_service_plan([{"fault": "slow", "first_byte_ms": 300, "rate_bps": 2000,
                                      "status": 200, "body_b64": body}]))
    started = time.monotonic()
    sock = request(item.ports["api"], "/x", timeout=10)
    first = sock.recv(1)
    first_s = time.monotonic() - started
    raw = first + read_all(sock)
    total_s = time.monotonic() - started
    sock.close()
    assert len(raw) >= 900
    assert first_s >= 0.3
    assert 0.8 <= total_s < 5.0


def test_t4_drop_sends_n_bytes_then_rst(harness):
    item = harness(one_service_plan([{"fault": "drop", "after_bytes": 10, "status": 200, "body_b64": ""}]))
    sock = request(item.ports["api"], "/x")
    time.sleep(0.4)
    assert sock.recv(10) == b"HTTP/1.1 2"
    with pytest.raises(ConnectionResetError):
        sock.recv(10)
    sock.close()


def test_t5_refuse_closes_and_clear_reopens(harness):
    phase = {"name": "off", "service": "api", "fault": "refuse"}
    item = harness(one_service_plan([{"status": 200}], phases=[phase]))
    port = item.ports["api"]
    item.stub.set_phase("off")
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=2)
    item.stub.set_phase("")
    assert fetch(port, "/x")[0] == 200
    assert item.ports["api"] == port


def test_t5_failed_rebind_is_failed_and_stops_the_stub(harness):
    phase = {"name": "off", "service": "api", "fault": "refuse"}
    item = harness(one_service_plan([{"status": 200}], phases=[phase]))
    port = item.ports["api"]
    item.stub.set_phase("off")
    taker = socket.socket()
    taker.bind(("127.0.0.1", port))
    taker.listen(1)
    try:
        with pytest.raises(StubFailed) as caught:
            item.stub.set_phase("")
    finally:
        taker.close()
    assert caught.value.reason == "net_port_busy"
    assert item.stub.state == "failed" and item.stub.failed_reason == "net_port_busy"


def test_phase_fault_overrides_the_route_until_cleared(harness):
    item = harness()
    api = item.ports["api"]
    item.stub.set_phase("outage")
    with request(api, "/ping") as sock:
        sock.settimeout(2)
        time.sleep(0.2)
        with pytest.raises(ConnectionResetError):
            sock.recv(10)
    item.stub.set_phase("")
    assert fetch(api, "/ping")[2] == b"pong"


def test_unknown_phase_is_refused(harness):
    item = harness()
    with pytest.raises(PlanError):
        item.stub.set_phase("nope")


def _bad(mutate):
    plan = copy.deepcopy(PLAN)
    mutate(plan)
    with pytest.raises(PlanError) as caught:
        Stub(plan)
    assert caught.value.reason == "bad_argument"


def test_faults_that_do_not_fit_are_refused_at_load():
    _bad(lambda p: p["services"][2]["exchanges"][0]["replies"].__setitem__(0, {"fault": "drop", "after_bytes": 1}))
    _bad(lambda p: p["services"][1]["exchanges"][0]["replies"].__setitem__(0, {"fault": "status", "code": 500}))
    _bad(lambda p: p["services"][0]["routes"][0]["replies"].__setitem__(0, {"fault": "status", "code": 200}))
    _bad(lambda p: p["services"][0]["routes"][0]["replies"].__setitem__(0, {"fault": "refuse"}))
    _bad(lambda p: p["phases"].append({"name": "u", "service": "echo", "fault": "refuse"}))
    _bad(lambda p: p["services"][0]["routes"][0]["replies"].__setitem__(0, {"body_b64": "!!"}))


def test_then_takes_only_repeat_last():
    _bad(lambda p: p["services"][0]["routes"][1].update(then="fault", then_fault={"fault": "status", "code": 503}))
    _bad(lambda p: p["services"][0]["routes"][1].update(then="unexpected"))
    _bad(lambda p: p["services"][1]["exchanges"][0].update(then="fault"))
    _bad(lambda p: p["services"][0]["routes"][1].update(then="repeat_last", then_fault={"fault": "status", "code": 503}))


def test_stub_then_equals_the_loader_then():
    assert stub_mod.THEN == script.THEN == ("repeat_last",)


def test_the_basic_plan_loads():
    Stub(PLAN)


STDLIB_OK = {"__future__", "asyncio", "base64", "binascii", "socket", "struct", "threading", "time", "typing"}


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module.split(".")[0]


def test_t9_stub_is_stdlib_only_and_python_310_safe():
    source = (NETFIX / "stub.py").read_text()
    tree = ast.parse(source, feature_version=(3, 10))
    compile(source, "stub.py", "exec", dont_inherit=True)
    assert set(_imports(tree)) <= STDLIB_OK


BANNED_CALLS = {"create_connection", "connect", "connect_ex", "getaddrinfo", "open_connection",
                "create_datagram_endpoint", "urlopen", "gethostbyname"}
BANNED_MODULES = {"urllib", "http", "ftplib", "smtplib", "requests", "httpx", "aiohttp"}


@pytest.mark.parametrize("path", sorted(NETFIX.glob("*.py")), ids=lambda p: p.name)
def test_t14_no_outbound_code_path(path):
    tree = ast.parse(path.read_text())
    assert not (set(_imports(tree)) & BANNED_MODULES)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert name not in BANNED_CALLS, f"{path.name}:{node.lineno} calls {name}"
