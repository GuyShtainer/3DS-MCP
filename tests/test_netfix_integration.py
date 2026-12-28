"""B5 I1: the real pieces of the network fixture together (plan rows T34 and the log half of T13).

A real host on loopback (the console is loopback too), the real tool, the real gate and the real run store in a hand run.
Only the guard and the hook fence are fakes (the shipped netfix manifest is accepted through the fake
guard), plus one console tool that sends nothing. The loopback address stands for a secret one: it may be in the address file
and nowhere else under the runs folder.

The scenario runs on its own thread with its own event loop, so a lock-order hang fails the test: a timeout on the loop
could not fire while the loop's thread is the one that is stuck.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import pytest

from tests.fakes.fence import FakeFence
from tests.fakes.guard import FakeGuard
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.server import app
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession, ServerIdentity
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.wiring import build_wiring

LOOPBACK = "127.0.0.1"  # the "secret" address of this test
TOOL = "n3ds_net_fixture"
WHOLE_TEST_S = 10.0
STOP_SEEN_S = 1.0


async def _no_neutral() -> int:
    raise AssertionError("nothing here sends neutral")


async def n3ds_t_look(session: GateSession) -> ToolResult:
    return ok("looked")


def _http(port: int, path: str) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=2)
    try:
        conn.request("GET", path)
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


def _udp(port: int, data: bytes) -> bytes:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.sendto(data, (LOOPBACK, port))
        return sock.recv(1024)


def _app_requests(address_file: Path) -> tuple[dict[str, int], socket.socket]:
    """What the app under test does: read the address file, talk to every service, keep one TCP connection open."""
    lines = dict(line.split("=", 1) for line in address_file.read_text("ascii").splitlines())
    ports = {name: int(value.rsplit(":", 1)[1]) for name, value in lines.items() if name != "nonce"}
    # The address goes into a request, so the log has to scrub it and not merely never see it.
    assert _http(ports["api"], f"/ping?seen={LOOPBACK}") == (200, b"pong")
    assert _http(ports["api"], f"/nowhere/{LOOPBACK}")[0] == 404
    assert _udp(ports["echo"], b"HELLO") == b"OLLEH"
    held = socket.create_connection((LOOPBACK, ports["raw"]), timeout=2)
    held.sendall(b"HELLO")
    assert held.recv(5) == b"OLLEH"
    return ports, held


def _still_accepts(port: int) -> bool:
    try:
        socket.create_connection((LOOPBACK, port), timeout=0.2).close()
    except OSError:
        return False
    return True


async def _scenario(seen: dict[str, Any]) -> None:
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig(LOOPBACK, "L+Y"))
    wiring = build_wiring(neutral=_no_neutral, fence=FakeFence())
    wiring.console.guard = FakeGuard()
    registry, gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    # A console call that sends nothing: the real input tools need a proven screen context no fake gives here.
    registry.add(ToolSpec("n3ds_t_look", n3ds_t_look, Kind.CONSOLE, "test look", ToolBudget.of(4.0)))
    host = seen["host"] = wiring.net_host
    replies: list[ToolResult] = []
    accepted = await wiring.console.manifests.accept("netfix", wiring.console.guard)  # the human's yes (the fake guard's)
    assert accepted.accepted, accepted

    async def call(name: str, **kwargs: Any) -> ToolResult:
        replies.append(await registry.invoke(name, kwargs))
        return replies[-1]

    out = await call("n3ds_run_start", label="net")
    assert out.cls is ResultClass.OK, out.text
    folder = Path(wiring.console.run.current().folder)
    # One console call first: without it PASS is refused for "no console call", whatever the latch does.
    out = await call("n3ds_t_look")
    assert out.cls is ResultClass.OK, out.text
    out = await call(TOOL, action="start", app="netfix", script="basic")
    assert out.cls is ResultClass.OK, out.text
    ports, held = await anyio.to_thread.run_sync(_app_requests, folder / "net" / "address.txt")

    with held:
        assert host.state == "up"
        latcher = threading.Thread(target=gate.latch_from_thread, args=("x",), daemon=True)
        began = time.monotonic()
        latcher.start()
        while host.state != "stopped" or latcher.is_alive():  # the latch hops onto this loop: never block it here
            assert time.monotonic() - began < STOP_SEEN_S, f"after the latch: state {host.state}"
            await anyio.sleep(0.01)
        held.settimeout(STOP_SEEN_S)
        try:
            assert await anyio.to_thread.run_sync(held.recv, 16) == b"", "the open connection was answered"
        except ConnectionResetError:
            pass  # aborted: closed either way
        for name in ("api", "raw"):
            assert not await anyio.to_thread.run_sync(_still_accepts, ports[name]), name
    # No lock-order hang: another thread can still use the run store after the latch.
    await anyio.to_thread.run_sync(wiring.console.run.records, "netfix")

    out = await call("n3ds_run_end", verdict="PASS")
    assert (out.cls, out.reason) == (ResultClass.REFUSED, Reason.LATCH_SET), out.text
    out = await call(TOOL, action="stop")
    assert out.cls is ResultClass.OK, out.text
    out = await call(TOOL, action="log_summary")
    assert out.cls is ResultClass.OK, out.text
    out = await call("n3ds_run_end", verdict="UNPROVEN")
    assert out.cls is ResultClass.OK, out.text
    seen.update(folder=folder, replies=replies)


def _stacks() -> str:
    names = {t.ident: t.name for t in threading.enumerate()}
    return "".join(f"\n--- {names.get(ident, ident)}\n{''.join(traceback.format_stack(frame))}"
                   for ident, frame in sys._current_frames().items())  # noqa: SLF001


@pytest.mark.real_time
def test_t34_and_t13_a_latch_mid_serve_on_the_real_pieces(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    seen: dict[str, Any] = {}
    failures: list[BaseException] = []

    def run() -> None:
        try:
            anyio.run(_scenario, seen)
        except BaseException as error:  # noqa: BLE001 - raised again on the test's thread
            failures.append(error)

    scenario = threading.Thread(target=run, name="t34-scenario", daemon=True)
    scenario.start()
    scenario.join(WHOLE_TEST_S)
    hung = scenario.is_alive()
    stacks = _stacks() if hung else ""
    if "host" in seen:
        seen["host"].stop("test end")
    assert not hung, f"a lock-order hang: not done in {WHOLE_TEST_S} s{stacks}"
    if failures:
        raise failures[0]

    # ---- T13, the log half: what was written and logged over start, serve, latch, stop -----------
    folder: Path = seen["folder"]
    log = (folder / "net" / "requests.jsonl").read_text("ascii")
    rows = [json.loads(line) for line in log.splitlines()]
    assert {row["service"] for row in rows} == {"api", "raw", "echo"}
    assert any("[fixture address]" in row["path"] for row in rows), "the address never reached the log's scrubber"
    transcript = (folder / "transcript.jsonl").read_text("utf-8")
    assert '"netfix"' in transcript and json.loads(transcript.splitlines()[-1])["verdict"] == "UNPROVEN"
    holding = sorted(str(path.relative_to(folder.parent)) for path in folder.parent.rglob("*")
                     if path.is_file() and LOOPBACK.encode() in path.read_bytes())  # fmt: skip
    assert holding == [f"{folder.name}/net/address.txt"]
    assert not [reply.render() for reply in seen["replies"] if LOOPBACK in reply.render()]
    assert not [r.name for r in caplog.records if LOOPBACK in r.getMessage()]
