"""Test isolation (PLAN section 3.1): no real home, no real console, no real network.

Autouse: HOME, XDG_CONFIG_HOME, XDG_STATE_HOME and the three THREEDS_MCP_* variables
point into a per-test temp dir, and any connect/sendto/sendmsg to a non-loopback
address fails the test. ``n3ds_status``'s ping is pointed at a program that does not exist, so no test pings.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest


NOTES = Path(__file__).resolve().parent.parent / "docs" / "status"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """The public copy leaves the work notes out, so tests that read them are skipped there and only there."""
    if NOTES.is_dir():
        return
    for item in items:
        if item.get_closest_marker("notes"):
            item.add_marker(pytest.mark.skip(reason="the work notes are not in this copy"))


class NetworkFence(AssertionError):
    """A test tried to reach a non-loopback address."""


# Every violation, from any thread; the autouse fixture asserts the list is empty at teardown
# (a worker thread would otherwise swallow the exception together with itself).
VIOLATIONS: list[str] = []


def _check_address(address: object) -> None:
    """Raise NetworkFence unless ``address`` is a Unix path or a loopback IP."""
    if isinstance(address, (str, bytes, bytearray, Path)):
        return  # AF_UNIX path
    if not isinstance(address, tuple) or not address:
        VIOLATIONS.append(f"unrecognised socket address {address!r}")
        raise NetworkFence(f"unrecognised socket address {address!r}")
    host = address[0]
    if host == "localhost":
        return
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    try:
        loopback = ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        VIOLATIONS.append(f"non-loopback address {address!r}")
        raise NetworkFence(f"test tried to reach non-loopback address {address!r}")


def _install_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_sendto = socket.socket.sendto
    original_sendmsg = socket.socket.sendmsg

    def connect(self, address):  # type: ignore[no-untyped-def]
        _check_address(address)
        return original_connect(self, address)

    def connect_ex(self, address):  # type: ignore[no-untyped-def]
        _check_address(address)
        return original_connect_ex(self, address)

    def sendto(self, data, *args):  # type: ignore[no-untyped-def]
        if args:
            _check_address(args[-1])
        return original_sendto(self, data, *args)

    def sendmsg(self, buffers, *args):  # type: ignore[no-untyped-def]
        if len(args) >= 3 and args[2] is not None:
            _check_address(args[2])
        return original_sendmsg(self, buffers, *args)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket.socket, "sendmsg", sendmsg)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch):
    """Point every path variable into a fresh short temp dir and fence the network."""
    # A short root: Unix socket paths are limited to ~104 bytes on macOS.
    root = Path(tempfile.mkdtemp(prefix="t3m-"))
    home = root / "home"
    config = root / "cfg"
    state = root / "st"
    for directory in (home, config, state):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("THREEDS_MCP_CONFIG_DIR", str(config))
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(state))
    monkeypatch.setenv("THREEDS_MCP_GUARD_SOCK", str(state / "g.sock"))
    for variable in ("THREEDS_MCP_IR_PORT", "THREEDS_MCP_GDB_PORT", "THREEDS_MCP_VFILE_PORT", "THREEDS_MCP_FTP_PORT",
                     "THREEDS_MCP_TOOLS"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("THREEDS_MCP_ALLOW_LOOPBACK", "1")  # tests aim at 127.0.0.1
    VIOLATIONS.clear()
    _install_fence(monkeypatch)
    monkeypatch.setattr("threeds_mcp.link.lannet.PRESENCE_PING", str(root / "no-ping"))  # no test sends a ping
    yield root
    shutil.rmtree(root, ignore_errors=True)
    assert not VIOLATIONS, f"network fence violations: {VIOLATIONS}"


@pytest.fixture(autouse=True)
def _close_what_servers_hold(monkeypatch: pytest.MonkeyPatch):
    """Close the files a test's servers left open. A server holds its console lock and its transcript for its whole life
    (``MachineLock`` and ``RunStore`` keep raw descriptors, no finaliser), so every test that drops one adds open files to
    the pytest process until ``select()`` fails at number 1024. The public ``release`` of the lock is not called, so a test
    that records or patches it sees nothing extra; nothing is written and no marker is removed."""
    from threeds_mcp.run.transcript import RunStore
    from threeds_mcp.server.machinelock import MachineLock

    locks: list[MachineLock] = []
    stores: list[RunStore] = []
    acquire, make_store = MachineLock.acquire, RunStore.__init__

    def acquiring(self):  # type: ignore[no-untyped-def]
        other = acquire(self)
        if other is None:
            locks.append(self)
        return other

    def making(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        make_store(self, *args, **kwargs)
        stores.append(self)

    monkeypatch.setattr(MachineLock, "acquire", acquiring)
    monkeypatch.setattr(RunStore, "__init__", making)
    yield
    for lock in locks:
        fd, lock._fd = lock._fd, None
        if fd is not None:
            os.close(fd)  # closing drops the flock
    for store in stores:
        store._release(keep_marker=True)
        if store._norun is not None:
            store._norun.close()


class UdpReceiver:
    """A loopback UDP listener standing in for the console's InputRedirection port."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port: int = self.sock.getsockname()[1]
        self.packets: list[bytes] = []

    def drain(self, wait: float = 0.0, settle: float = 0.01) -> list[bytes]:
        """Read datagrams until ``wait`` for the first / ``settle`` after each one passes silent."""
        self.sock.settimeout(max(wait, 0.01))
        while True:
            try:
                self.packets.append(self.sock.recv(64))
            except TimeoutError:
                return self.packets
            self.sock.settimeout(settle)


@pytest.fixture
def udp_receiver():
    receiver = UdpReceiver()
    yield receiver
    receiver.sock.close()


@pytest.fixture
def fence_violations() -> list[str]:
    """The violation list, for tests that provoke the fence on purpose (they clear it)."""
    return VIOLATIONS


@pytest.fixture
def anyio_backend() -> str:
    """The async tests (``@pytest.mark.anyio``) run on asyncio only."""
    return "asyncio"


@pytest.fixture(autouse=True)
def _gates_of_this_test_only():
    """``gate._GATES`` is one chat's gates: one left by an earlier test would answer for this one until it is collected."""
    import sys  # noqa: PLC0415 - only this fixture asks

    yield
    module = sys.modules.get("threeds_mcp.server.gate")  # never imported for its own sake
    if module is not None:
        module._GATES.clear()  # noqa: SLF001


@pytest.fixture(autouse=True)
def _no_launchctl(monkeypatch: pytest.MonkeyPatch) -> None:
    """``unattended off`` and ``status`` reach the keeper's launchd job through the default parts, in any test that runs
    them. Here ``launchctl`` answers that no job is loaded; no test calls the real one."""
    from threeds_mcp.unattended import launchd

    monkeypatch.setattr(launchd, "_launchctl", lambda args: subprocess.CompletedProcess(args, 113, b"", b""))


@pytest.fixture(autouse=True)
def _no_real_rules(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads the Mac's installed rules or its off file, which any program may write: a test that clicked "Turn it
    off" switched the owner's full control off (2026-12-29). Only ``test_unattended_policy`` keeps the real names, for a
    file system it makes itself."""
    if request.module.__name__.rpartition(".")[2] == "test_unattended_policy":
        return
    from threeds_mcp.unattended import policy

    nowhere = Path("/var/empty/3ds-mcp-no-rules")
    monkeypatch.setattr(policy, "POLICY_PATH", nowhere / policy.POLICY_PATH.name)
    monkeypatch.setattr(policy, "OFF_PATH", nowhere / policy.OFF_PATH.name)


@pytest.fixture(autouse=True)
def _probe_tests_use_phase0_guards(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Phase 0 probe tests (tests/probe, not editable) build a guard and play with no hello.

    The guard is strict by default now (``guard --phase0`` opts out), so for tests under
    ``tests/probe`` only, a GuardEngine built without the argument is built in Phase 0 mode.
    """
    if "probe" not in Path(str(request.node.path)).parts:
        return
    from threeds_mcp import guard

    original = guard.GuardEngine.__init__

    def init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs.setdefault("phase0", True)
        original(self, *args, **kwargs)

    monkeypatch.setattr(guard.GuardEngine, "__init__", init)



@pytest.fixture(autouse=True)
def _vrun_mechanics_tests_see_no_application(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """LF-6a: the vRun launch, the ``k`` kill and the vKill of a caught app are refused for an SD application (title high word 00040000), and
    the test app is one. The ~60 older tests drive those mechanics (the stub, the catch session, the process list) with the test app, so
    ``GdbClient._is_application`` answers False for them. A test that pins the refusal is marked ``@pytest.mark.application_rules``."""
    if request.node.get_closest_marker("application_rules") is not None:
        return
    from threeds_mcp.gdb.client import GdbClient

    monkeypatch.setattr(GdbClient, "_is_application", staticmethod(lambda manifest: False))
