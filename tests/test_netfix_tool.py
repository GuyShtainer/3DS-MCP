"""B5 N3b1: the tool ``n3ds_net_fixture``, ``stop_async`` and the new reasons (plan rows T13, T18-T22).

The gate, the run store and the pending-UNKNOWN ledger are the real ones; the console behind them is the fake rig. The
host is the real one on loopback, or a stand-in with real timing where a stop must be unconfirmed.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.manifests import TESTAPP, FakeManifests
from tests.server_helpers import CALIBRATED, Harness, console_specs
from tests.test_netfix_steps import _facade, _given, _plan, _shipped
from tests.test_public_tool_text import banned_words_in
from threeds_mcp.config import state_dir
from threeds_mcp.install.serve import ServeError
from threeds_mcp.netfix import api, netlog
from threeds_mcp.netfix.host import FixtureHost
from threeds_mcp.netfix.tools import build_netfix_tools, stop_async
from threeds_mcp.run.transcript import RunStore
from threeds_mcp.run.unknowns import UnknownLedger
from threeds_mcp.server.app import assemble
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.groups import TOOL_GROUP, Group
from threeds_mcp.server.results import Reason
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio

TOOL = "n3ds_net_fixture"
LOOPBACK = "127.0.0.1"
NOT_OWN = Manifest(name="other", title_id="0004000000123400", process_name="OTHER", logs=(), writable=("sdmc:/x/",),
                   build_id_symbol="", frame_symbol="", regions=(), net_address_file="sdmc:/x/net.txt")


class SlowHost:
    """``api.NetHost`` with real timing: a stop takes its bound and then says whether everything ended."""

    def __init__(self, stopped: bool = False, bound_s: float = 0.5) -> None:
        self.stopped, self.bound_s = stopped, bound_s
        self.state, self.ports = "up", {"api": 1234}
        self.ended_by = ""
        self.stops: list[str] = []
        self.threads: list[str] = []
        self.start_error: BaseException | None = None
        self.phase_error: BaseException | None = None

    @property
    def running(self) -> bool:
        return self.state == "up"

    def start(self, run_folder: str, plan: Any, **_: Any) -> api.StartOutcome:
        time.sleep(0.05)
        if self.start_error is not None:
            raise self.start_error
        self.state = "up"
        return api.StartOutcome(self.ports, f"{run_folder}/net/address.txt", "0" * 40)

    def phase(self, name: str) -> None:
        time.sleep(0.05)
        if self.phase_error is not None:
            raise self.phase_error

    def counters(self) -> dict[str, Any]:
        return {"routes": {}, "unexpected": 0, "rejected": 0, "log_capped": 0}

    def stop(self, reason: str, timeout_s: float = api.STOP_BOUND_S) -> api.StopOutcome:
        self.stops.append(reason)
        self.threads.append(threading.current_thread().name)
        time.sleep(self.bound_s)
        self.state = "stopped" if self.stopped else "stop_unconfirmed"
        return api.StopOutcome(self.stopped, "stopped" if self.stopped else "a handler did not end within the bound")


class Net(Harness):
    host: Any
    store: RunStore

    def latches(self) -> list[str]:
        return self.rig.guard.latch_calls

    def lines(self) -> list[dict[str, Any]]:
        text = (Path(self.store.current().folder) / "transcript.jsonl").read_text()
        return [json.loads(line) for line in text.splitlines()]


def make(host: Any = None, *, console_ip: str | None = LOOPBACK, run: bool = True, **kwargs: Any) -> Net:
    where = state_dir()
    rig = make_rig(loaded(where, CALIBRATED))
    rig.console.manifests = FakeManifests(TESTAPP, _facade(), NOT_OWN)
    holder: list[Any] = []
    store = RunStore(where, rig.clock, inflight=lambda: holder[0].in_flight)
    rig.console.run = store
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=console_specs(),
                              directory=where)  # fmt: skip
    holder.append(gate)
    host = host if host is not None else FixtureHost()
    loop_thread = threading.current_thread()

    def from_the_host_thread(reason: str) -> None:
        # on the loop's own thread the real latch_from_thread would deadlock the server: fail the test instead
        assert threading.current_thread() is not loop_thread, "the tool body latched by itself"
        gate.latch_from_thread(reason)

    registry.add(*build_netfix_tools(rig.console, host, latch_reason=gate.latch_reason,
                                     on_unconfirmed=from_the_host_thread, console_ip=lambda: console_ip,
                                     state_dir=where, **kwargs))  # fmt: skip
    h = Net(rig, registry, gate, registry.build_mcp())
    h.host, h.store = host, store
    if run:
        store.start("net")
    return h


@pytest.fixture
def made():
    hosts: list[Any] = []

    def _made(*args: Any, **kwargs: Any) -> Net:
        h = make(*args, **kwargs)
        hosts.append(h.host)
        return h

    yield _made
    for host in hosts:
        host.stop("test end")


async def start(h: Net, script: str = "basic", app: str = "netfix") -> str:
    return await h.text(TOOL, action="start", app=app, script=script)


async def check(h: Net, **keys: Any) -> str:
    return await h.text(TOOL, action="check", check={"service": "api", **keys})


def data(text: str) -> dict[str, Any]:
    return json.loads(text[text.index("\n{") + 1:])


def http(port: int, path: str) -> bytes:
    with socket.create_connection((LOOPBACK, port), timeout=20) as sock:
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {LOOPBACK}\r\n\r\n".encode())
        out = b""
        try:
            while chunk := sock.recv(65536):
                out += chunk
        except ConnectionResetError:
            pass
    return out


def tcp_hello(port: int) -> bytes:
    with socket.create_connection((LOOPBACK, port), timeout=20) as sock:
        sock.sendall(b"HELLO")
        return sock.recv(100)


def udp_hello(port: int) -> bytes:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(20)
        sock.sendto(b"HELLO", (LOOPBACK, port))
        return sock.recv(100)


def state_script(name: str, text: str) -> None:
    folder = state_dir() / "net"
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.toml").write_text(text)


# ---------------------------------------------------------------------------- the spec, the reasons, the text

def test_the_tool_is_safety_in_the_default_group_with_the_new_reasons(made):
    h = made(run=False)
    spec = h.registry._specs[TOOL]  # noqa: SLF001
    assert spec.kind is Kind.SAFETY and TOOL_GROUP[TOOL] is Group.DEFAULT
    assert {r.value for r in spec.reasons} == set(api.REASONS)
    assert set(api.REASONS) <= {r.value for r in Reason}
    assert "a stub server on this Mac for your own app's own test server, on your own network" in " ".join(spec.description.split())
    assert banned_words_in(spec.description) == []


# ---------------------------------------------------------------------------- T13: no address anywhere

async def test_t13_no_address_in_replies_data_transcript_or_log(made, caplog):
    caplog.set_level(logging.DEBUG)
    h = made()
    replies = [await start(h)]
    ports = data(replies[0])["ports"]
    assert data(replies[0])["services"] == 3 and replies[0].startswith("OK")
    assert b"pong" in http(ports["api"], "/ping")
    assert tcp_hello(ports["raw"]) == b"OLLEH" and udp_hello(ports["echo"]) == b"OLLEH"
    http(ports["api"], f"/nope?token=abc&from={LOOPBACK}")
    replies += [await check(h, unexpected_ok=True), await h.text(TOOL, action="status"),
                await h.text(TOOL, action="phase", phase="outage"), await h.text(TOOL, action="stop"),
                await h.text(TOOL, action="log_summary")]  # fmt: skip
    assert all(r.startswith("OK") for r in replies), replies
    folder = Path(h.store.current().folder)
    log = (folder / "net" / "requests.jsonl").read_text()
    assert log.count("\n") >= 4 and data(replies[-1])["lines"] == log.count("\n")
    assert LOOPBACK in (folder / "net" / "address.txt").read_text()  # the one place it belongs
    for text in (*replies, log, (folder / "transcript.jsonl").read_text(), caplog.text):
        assert LOOPBACK not in text
    lines = [e for e in h.lines() if e.get("event") == "netfix"]
    assert [e["what"] for e in lines] == ["up", "phase", "down"] and all("class" not in e for e in lines)
    assert lines[0]["services"] == 3 and len(lines[0]["script_sha1"]) == 8


async def test_the_address_file_path_is_shown_without_the_home_folder(made, monkeypatch):
    monkeypatch.setenv("HOME", str(state_dir()))
    h = made()
    shown = data(await start(h))["address_file"]
    assert shown.startswith("~/runs/") and shown.endswith("/net/address.txt") and str(state_dir()) not in shown


# ---------------------------------------------------------------------------- T18, T19, T20: refusals

async def test_t18_a_taken_port_is_refused_and_nothing_stays_bound(made):
    h = made()
    with socket.socket() as taken:
        taken.bind((LOOPBACK, 0))
        taken.listen()
        free = socket.socket()
        free.bind((LOOPBACK, 0))
        port = free.getsockname()[1]
        free.close()
        state_script("clash", f'format = 1\n[[service]]\nname = "a"\nkind = "tcp"\nport = {port}\n'
                              f'[[service]]\nname = "b"\nkind = "tcp"\nport = {taken.getsockname()[1]}\n')  # fmt: skip
        reply = await start(h, "clash")
    assert reply.startswith("REFUSED net_port_busy"), reply
    assert not h.host.running and not (Path(h.store.current().folder) / "net" / "address.txt").exists()
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection((LOOPBACK, port), timeout=5)
    assert not h.latches()


async def test_t19_no_private_route_is_refused(made):
    def no_route(ip: str) -> str:
        raise ServeError("no route to the console")

    h = made(bind_host=no_route)
    assert (await start(h)).startswith("REFUSED net_no_route")
    assert h.host.state == "idle"


async def test_t19_an_unknown_console_address_is_refused(made):
    h = made(console_ip=None)
    assert (await start(h)).startswith("REFUSED net_no_route") and h.host.state == "idle"


async def test_t20_start_is_refused_without_a_run_latched_busy_or_for_another_title(made):
    h = made(run=False)
    assert (await start(h)).startswith("REFUSED net_no_run")
    h.store.start("net")
    assert (await start(h, app="other")).startswith("REFUSED net_not_own_build")
    h.gate.memory_latch = "a test latch"
    latched = await start(h)
    assert "REFUSED latch_set" in latched and h.host.state == "idle"
    h.gate.memory_latch = None
    assert (await start(h)).startswith("OK")
    assert (await start(h)).startswith("REFUSED busy")


@pytest.mark.parametrize(("arguments", "word"), [
    ({"app": "nope", "script": "basic"}, "no manifest"),
    ({"app": "testapp", "script": "basic"}, "no net key"),
    ({"app": "netfix", "script": "../basic"}, "script name"),
    ({"app": "netfix", "script": "absent"}, "no script"),
    ({"app": "netfix", "script": "broken"}, "script line"),
])  # fmt: skip
async def test_start_refuses_a_bad_app_or_script(made, arguments, word):
    state_script("broken", "format = 9\n")
    h = made()
    reply = await h.text(TOOL, action="start", **arguments)
    assert reply.startswith("REFUSED bad_argument") and word in reply, reply
    assert h.host.state == "idle"


async def test_a_start_that_did_not_roll_back_is_unknown_and_an_os_error_is_failed(made):
    host = SlowHost()
    host.state = "idle"
    host.start_error = OSError(5, f"cannot write near {LOOPBACK}")
    h = made(host)
    reply = await start(h)
    assert reply.startswith("FAILED internal") and LOOPBACK not in reply and not h.latches()
    host.start_error = api.NetRefused("net_stop_unconfirmed", "a start was not undone")
    reply = await start(h)
    assert "UNKNOWN net_stop_unconfirmed" in reply and len(h.latches()) == 1


@pytest.mark.parametrize(("kind", "params"), [
    ("http", "first_byte_ms = 5"), ("http", "rate_bps = 5000"), ("udp", "first_byte_ms = 5"),
], ids=["http-delay-only", "http-rate-only", "udp"])  # fmt: skip
async def test_a_slow_fault_with_one_parameter_starts(made, kind, params):
    route = '[[service.route]]\npath = "/x"\n' if kind == "http" else '[[service.exchange]]\nname = "x"\nexpect = "HELLO"\n'
    reply = '{ fault = "slow", %s%s }' % (params, "" if kind == "http" else ', data = "y"')
    state_script("one", f'format = 1\n[[service]]\nname = "a"\nkind = "{kind}"\n{route}replies = [{reply}]\n')
    h = made()
    text = await start(h, "one")
    assert text.startswith("OK"), text


# ---------------------------------------------------------------------------- phase and check

async def test_check_counts_windows_and_faults(made):
    h = made()
    ports = data(await start(h))["ports"]
    reply = await check(h, route="GET /ping")
    assert reply.startswith("FAILED net_check_failed") and data(reply)["requests"] == 0
    http(ports["api"], "/ping")
    assert (await check(h, route="GET /ping", count={"op": "eq", "value": 1})).startswith("OK")
    assert (await check(h, route="GET /ping", since="last")).startswith("FAILED")  # nothing since the previous check
    http(ports["api"], "/data")
    http(ports["api"], "/data")
    reply = await check(h, route="* /data", count={"op": "eq", "value": 2}, faults_served={"op": "eq", "value": 1})
    assert reply.startswith("OK") and data(reply)["faults_served"] == 1, reply
    assert data(await check(h))["requests"] == 3  # no route: the whole service
    assert (await check(h, count={"op": "le", "value": 2})).startswith("FAILED")
    http(ports["api"], "/nope")
    assert data(await check(h, since="last", count={"op": "ge", "value": 0}, unexpected_ok=True))["unexpected"] == 1
    assert (await check(h)).startswith("FAILED net_check_failed")  # off-script since the start
    assert (await check(h, since="last", count={"op": "eq", "value": 0})).startswith("OK")
    assert tcp_hello(ports["raw"]) == b"OLLEH"
    reply = await h.text(TOOL, action="check", check={"service": "raw", "exchange": "hello", "unexpected_ok": True})
    assert reply.startswith("OK"), reply
    await h.text(TOOL, action="stop")
    assert (await check(h, unexpected_ok=True)).startswith("OK")  # the counters are kept after the stop


@pytest.mark.parametrize(("op", "result"), [("eq", "FAILED"), ("ge", "OK")], ids=["no-false-ok", "no-false-fail"])
async def test_a_check_of_one_service_does_not_move_the_mark_of_another(made, op, result):
    h = made()
    ports = data(await start(h))["ports"]
    assert tcp_hello(ports["raw"]) == b"OLLEH"
    assert b"pong" in http(ports["api"], "/ping")
    assert (await check(h, since="last")).startswith("OK")
    keys = {"service": "raw", "since": "last", "count": {"op": op, "value": 0 if op == "eq" else 1}}
    reply = await h.text(TOOL, action="check", check=keys)
    assert reply.startswith(result), reply


@pytest.mark.parametrize("keys", [
    {}, {"service": "nope"}, {"service": "api", "route": "GET /nope"}, {"service": "api", "exchange": "x", "route": "GET /ping"},
    {"service": "api", "what": 1}, {"service": "api", "since": "then"}, {"service": "api", "unexpected_ok": 1},
    {"service": "api", "count": {"op": "gt", "value": 1}}, {"service": "api", "count": {"op": "ge"}},
    {"service": "api", "faults_served": {"op": "ge", "value": True}},
])  # fmt: skip
async def test_check_refuses_a_bad_table(made, keys):
    h = made()
    await start(h)
    assert (await h.text(TOOL, action="check", check=keys)).startswith("REFUSED bad_argument")


async def test_check_and_log_summary_need_a_fixture_of_this_run(made):
    h = made()
    for action in ("check", "log_summary", "phase"):
        assert (await h.text(TOOL, action=action, check={"service": "api"})).startswith("REFUSED net_not_running")
    assert (await h.text(TOOL, action="stop")).startswith("OK")
    await start(h)
    assert (await h.text(TOOL, action="log_summary")).startswith("REFUSED bad_argument")  # still up
    await h.text(TOOL, action="stop")
    h.store.end("UNPROVEN")
    h.store.start("next")
    for action in ("check", "log_summary"):
        assert (await h.text(TOOL, action=action, check={"service": "api"})).startswith("REFUSED net_not_running")


async def test_phase_switches_and_clears_and_a_failed_rebind_is_failed(made):
    h = made()
    ports = data(await start(h))["ports"]
    assert (await h.text(TOOL, action="phase", phase="outage")).startswith("OK")
    assert http(ports["api"], "/ping") == b""
    assert (await h.text(TOOL, action="phase")).startswith("OK")
    assert b"pong" in http(ports["api"], "/ping")
    assert (await h.text(TOOL, action="phase", phase="nope")).startswith("REFUSED bad_argument")


async def test_a_phase_that_cannot_rebind_is_failed_and_one_that_cannot_stop_is_unknown(made):
    host = SlowHost()
    host.state = "idle"
    h = made(host)
    await start(h)
    host.phase_error = api.NetRefused("net_port_busy", "the port is taken; the fixture stopped")
    assert (await h.text(TOOL, action="phase")).startswith("FAILED net_port_busy") and not h.latches()
    host.phase_error = api.NetRefused("net_stop_unconfirmed", "the old listeners did not close")
    assert "UNKNOWN net_stop_unconfirmed" in await h.text(TOOL, action="phase") and len(h.latches()) == 1


@pytest.mark.parametrize("name", ["net", "net-slow"])
async def test_the_shipped_recipes_planned_calls_are_accepted(made, name):
    h = made()
    calls = [args for tool, args in [(c.tool, _given(c.args)) for p in _plan(_shipped(name), name=name).steps for c in p.calls]
             if tool == TOOL]  # fmt: skip
    assert calls
    for args in calls:
        reply = await h.text(TOOL, **args)
        assert reply.startswith(("OK", "FAILED net_check_failed")), (args, reply)  # no traffic here: a check may fail


async def test_a_check_fails_after_the_fixture_stopped_by_itself_and_not_after_a_stop_by_hand(made):
    h = made()
    real = h.host.start
    h.host.start = lambda *args, **kwargs: real(*args, **{**kwargs, "lifetime_s": 0.5})
    await start(h)
    deadline = time.monotonic() + 20
    while h.host.state != "stopped":
        assert time.monotonic() < deadline, h.host.state
        await anyio.sleep(0.02)
    none = {"op": "eq", "value": 0}
    reply = await check(h, count=none)
    assert reply.startswith("FAILED net_check_failed") and "stopped by itself (lifetime)" in reply, reply
    h.host.start = real
    assert (await start(h)).startswith("OK")  # a new start forgets the old reason
    await h.text(TOOL, action="stop")
    reply = await check(h, count=none)
    assert reply.startswith("OK"), reply


# ---------------------------------------------------------------------------- a cancelled caller, a second start

@pytest.mark.parametrize("through", ["stop_async", "tool"])
async def test_a_caller_that_is_already_cancelled_still_stops_the_fixture(made, through):
    h = made()
    await start(h)
    with anyio.CancelScope() as scope:
        scope.cancel()
        if through == "tool":
            await h.registry._specs[TOOL].fn(None, action="stop")  # noqa: SLF001
        else:
            await stop_async(h.host, h.gate, "n1", "server exit")
    assert h.host.state == "stopped"


async def test_a_second_start_counts_since_last_from_the_new_fixture(made):
    h = made()
    for _ in range(2):
        ports = data(await start(h))["ports"]
        assert b"pong" in http(ports["api"], "/ping")
        reply = await check(h, since="last")
        assert reply.startswith("OK"), reply
        await h.text(TOOL, action="stop")


# ---------------------------------------------------------------------------- the log read after the stop

async def test_log_summary_says_how_many_lines_were_lost(made, monkeypatch):
    real, failed_once = netlog.LogWriter.append, []

    def append(self, record):
        if not failed_once:
            failed_once.append(True)
            return "error"
        return real(self, record)

    monkeypatch.setattr(netlog.LogWriter, "append", append)
    h = made()
    ports = data(await start(h))["ports"]
    http(ports["api"], "/ping")
    http(ports["api"], "/ping")
    await h.text(TOOL, action="stop")
    reply = await h.text(TOOL, action="log_summary")
    assert reply.startswith("OK: 1 log line(s), 1 lost") and data(reply)["lost"] == 1, reply


async def test_a_torn_log_is_unknown_and_latches(made):
    h = made()
    ports = data(await start(h))["ports"]
    http(ports["api"], "/ping")
    await h.text(TOOL, action="stop")
    with open(netlog.log_path(h.store.current().folder), "ab") as handle:
        handle.write(b'{"t_ms":1')
    reply = await h.text(TOOL, action="log_summary")
    assert "UNKNOWN net_log_unreadable" in reply and len(h.latches()) == 1


# ---------------------------------------------------------------------------- T21, T22: UNKNOWN through the real gate

async def test_t21_an_unconfirmed_stop_latches_without_hanging(made):
    host = SlowHost(bound_s=0.5)
    h = made(host)
    assert (await h.text("n3ds_t_press")).startswith("OK")  # sets the gate's loop token
    before = UnknownLedger(state_dir()).state().count
    began = time.monotonic()
    reply = await h.text(TOOL, action="stop")
    assert time.monotonic() - began < 2.0
    assert "UNKNOWN net_stop_unconfirmed" in reply, reply
    assert len(h.latches()) == 1 and h.rig.guard.latch_reason
    assert UnknownLedger(state_dir()).state().count == before + 1
    assert host.threads != [threading.current_thread().name]  # the blocking stop ran off the loop


async def test_t22_stop_and_status_work_while_latched(made):
    good = made(SlowHost(stopped=True, bound_s=0.05))
    good.gate.memory_latch = "a test latch"
    status = await good.text(TOOL, action="status")
    assert "OK" in status and "latch_set" not in status and data(status)["state"] == "up"
    stop = await good.text(TOOL, action="stop")
    assert "OK" in stop and "latch_set" not in stop and good.host.stops
    bad = made(SlowHost(bound_s=0.05), run=False)
    bad.gate.memory_latch = "a test latch"
    assert "UNKNOWN net_stop_unconfirmed" in await bad.text(TOOL, action="stop")
    assert "stop_unconfirmed" in await bad.text(TOOL, action="status")


@pytest.mark.parametrize("stopped", [False, True])
async def test_stop_async_latches_only_an_unconfirmed_stop(made, stopped):
    host = SlowHost(stopped=stopped, bound_s=0.2)
    h = made(host)
    outcome = await stop_async(host, h.gate, "n1", "server exit")
    assert outcome.stopped is stopped and host.stops == ["server exit"]
    assert host.threads != [threading.current_thread().name]
    assert len(h.latches()) == (0 if stopped else 1)
    assert stopped or "net_stop_unconfirmed" in h.latches()[0]


# ---------------------------------------------------------------------------- the latch class of the fixture's latches
# A latch of the fixture is of class ``network_fix``: it has no automatic check, so a keeper's recovery leaves it to a person.
# As ``other`` the recovery could clear it after checks that never look at the fixture.

def _classes(guard) -> list[str]:
    seen: list[str] = []
    real = guard.latch

    async def latch(console_id: str, reason: str, *, cls: str = "other") -> bool:
        seen.append(cls)
        return await real(console_id, reason, cls=cls)

    guard.latch = latch
    return seen


async def test_the_tools_unconfirmed_stop_latches_as_network_fix(made):
    h = made(SlowHost(bound_s=0.05))
    seen = _classes(h.rig.guard)
    assert "UNKNOWN net_stop_unconfirmed" in await h.text(TOOL, action="stop")
    assert seen == ["network_fix"]


async def test_a_torn_log_latches_as_network_fix(made):
    h = made()
    seen = _classes(h.rig.guard)
    ports = data(await start(h))["ports"]
    http(ports["api"], "/ping")
    await h.text(TOOL, action="stop")
    with open(netlog.log_path(h.store.current().folder), "ab") as handle:
        handle.write(b'{"t_ms":1')
    assert "UNKNOWN net_log_unreadable" in await h.text(TOOL, action="log_summary")
    assert seen == ["network_fix"]


async def test_stop_asyncs_latch_is_of_class_network_fix(made):
    h = made(SlowHost(stopped=False, bound_s=0.05))
    seen = _classes(h.rig.guard)
    await stop_async(h.host, h.gate, "n1", "run end")
    assert seen == ["network_fix"]
