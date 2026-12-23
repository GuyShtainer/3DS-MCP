"""``tools/lnprobe/lnprobe.py``: the Local Network probe, with fake sockets and a fake clock. No packet leaves the machine.

Each test's docstring names the change that must turn it red. What the probe is for, macOS's real answer, only a real run shows.
"""

from __future__ import annotations

import errno
import plistlib
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from threeds_mcp.config import ConfigError
from threeds_mcp.ir import IR_PORT, NEUTRAL_PACKET
from threeds_mcp.link import client
from tools.lnprobe import lnprobe

PRIVATE_HOST = ".".join(("10", "11", "12", "13"))  # built at run time: no private address in a tracked file
VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"


def clock() -> datetime:
    return datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class FakeConnection:
    def __init__(self, net: FakeNet) -> None:
        self.net = net

    def send(self, data: bytes) -> int:
        self.net.tcp_sent += data
        return len(data)

    sendall = send

    def close(self) -> None:
        self.net.tcp_closed += 1


class FakeUdp:
    def __init__(self, net: FakeNet) -> None:
        self.net = net

    def __enter__(self) -> FakeUdp:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.net.udp_closed += 1

    def sendto(self, data: bytes, address: tuple[str, int]) -> int:
        if self.net.udp_error:
            raise self.net.udp_error
        self.net.udp_sent.append((data, address))
        return len(data)


class FakeNet:
    """The two injected socket makers, recording what was opened and sent."""

    def __init__(self, *, tcp_error: OSError | None = None, udp_error: OSError | None = None) -> None:
        self.tcp_error, self.udp_error = tcp_error, udp_error
        self.connects: list[tuple[tuple[str, int], float]] = []
        self.udp_sent: list[tuple[bytes, tuple[str, int]]] = []
        self.tcp_sent = b""
        self.tcp_closed = self.udp_closed = self.udp_opened = 0

    def tcp_connect(self, address: tuple[str, int], timeout: float) -> FakeConnection:
        self.connects.append((address, timeout))
        if self.tcp_error:
            raise self.tcp_error
        return FakeConnection(self)

    def udp_socket(self) -> FakeUdp:
        self.udp_opened += 1
        return FakeUdp(self)

    def probe(self, host: str) -> str:
        return lnprobe.probe(host, console_id="n1", mode="terminal", tcp_connect=self.tcp_connect, udp_socket=self.udp_socket, clock=clock)

    def main(self, *argv: str) -> int:
        return lnprobe.main(list(argv), tcp_connect=self.tcp_connect, udp_socket=self.udp_socket, clock=clock)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "state & <more>"  # the XML escaping is on the render path
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(folder))
    return folder


def test_render(tmp_path: Path, state: Path) -> None:
    """Red when a placeholder stays in the rendered file."""
    out = tmp_path / "job.plist"
    assert FakeNet().main("render", "--out", str(out)) == 0
    job = plistlib.loads(out.read_bytes())
    assert job["Label"] == "org.threeds-mcp.lnprobe"
    assert job["ProgramArguments"] == [sys.executable, str(Path(lnprobe.__file__).resolve()), "probe", "--mode", "launchd"]
    assert job["RunAtLoad"] is True and "KeepAlive" not in job
    assert job["StandardOutPath"] == job["StandardErrorPath"] == str(state / "lnprobe.stderr")
    assert "@" not in "".join([*job["ProgramArguments"], job["StandardOutPath"], job["StandardErrorPath"]])
    assert str(Path.home()) not in lnprobe.TEMPLATE.read_text(encoding="utf-8")


def test_render_never_overwrites(tmp_path: Path, state: Path) -> None:
    """Red when the existence check goes."""
    out = tmp_path / "job.plist"
    out.write_bytes(b"mine")
    assert FakeNet().main("render", "--out", str(out)) == 1
    assert out.read_bytes() == b"mine"


def test_reached() -> None:
    """Red when a login (any byte) is sent on the link connection."""
    net = FakeNet()
    line = net.probe(PRIVATE_HOST)
    assert line == f"2026-01-02T03:04:05Z console=n1 mode=terminal py={VERSION} tcp_link=ok udp_ir=ok"
    assert net.connects == [((PRIVATE_HOST, lnprobe.LINK_PORT), 3.0)]
    assert net.tcp_sent == b"" and net.tcp_closed == 1
    assert net.udp_sent == [(NEUTRAL_PACKET, (PRIVATE_HOST, IR_PORT))] and net.udp_closed == 1


def test_denied(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Red when the UDP error is let through."""
    monkeypatch.setattr(lnprobe, "resolve_host", lambda _override, _console_id: PRIVATE_HOST)
    net = FakeNet(tcp_error=OSError(errno.ECONNREFUSED, "no"), udp_error=OSError(errno.EHOSTUNREACH, "no"))
    assert net.main("probe", "--mode", "launchd", "--console", "n1") == 0
    line = (state / "lnprobe.log").read_text(encoding="utf-8")
    assert f"tcp_link=errno={errno.ECONNREFUSED} ECONNREFUSED" in line
    assert f"udp_ir=errno={errno.EHOSTUNREACH} EHOSTUNREACH" in line


def test_timeout() -> None:
    """Red when the ``TimeoutError`` branch goes."""
    line = FakeNet(tcp_error=TimeoutError()).probe(PRIVATE_HOST)
    assert "tcp_link=timeout udp_ir=ok" in line and "errno" not in line


def test_two_consoles(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Red when the run stops at the first console."""

    def resolve(_override: None, console_id: str) -> str:
        if console_id == "n1":
            raise ConfigError("unreadable")
        return PRIVATE_HOST

    monkeypatch.setattr(lnprobe, "resolve_host", resolve)
    monkeypatch.setattr(lnprobe, "enabled_ids", lambda: ["n1", "o3"])
    net = FakeNet()
    assert net.main("probe", "--mode", "terminal") == 0
    first, second = (state / "lnprobe.log").read_text(encoding="utf-8").splitlines()
    assert "console=n1 " in first and first.endswith("host=unreadable")
    assert "console=o3 " in second and second.endswith("tcp_link=ok udp_ir=ok")
    assert len(net.connects) == 1 and net.udp_opened == 1


def test_private(state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Red when the host is logged."""
    monkeypatch.setattr(lnprobe, "resolve_host", lambda _override, _console_id: PRIVATE_HOST)
    assert FakeNet().main("probe", "--mode", "terminal", "--console", "n1") == 0
    log = (state / "lnprobe.log").read_text(encoding="utf-8")
    assert "console=n1 " in log
    assert PRIVATE_HOST not in log + capsys.readouterr().out


@pytest.mark.parametrize("host", ["8.8.8.8", "127.0.0.1"], ids=["public", "loopback"])
def test_refused_host(host: str) -> None:
    """Red when the host check goes."""
    net = FakeNet()
    assert net.probe(host).endswith("host=refused")
    assert net.connects == [] and net.udp_opened == 0


def test_no_drift() -> None:
    """No red proof: it compares two constants, and goes red the day one changes."""
    assert lnprobe.LINK_PORT == client.DEFAULT_PORT
