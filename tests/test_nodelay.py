"""Phase 2 Amendment 1, lane TD (7.3): ``TCP_NODELAY`` toward the console. Everything binds 127.0.0.1 only.

Real loopback sockets, read back with ``getsockopt``. The default connector is exercised on purpose: the files fake's
own connector sets the option on its client socket and would hide it. The wiring (``files/service.py`` ``_client``,
``wiring._port_connector``, ``gdb/client.py`` ``_tcp_connect``) is covered at the end of the file.
"""

from __future__ import annotations

import asyncio
import io
import socket

import pytest

from tests.fakes.files import FakeVFileStub
from threeds_mcp.calibrate import run_calibrate
from threeds_mcp.calibration import FLAG_NAMES, load_calibration
from threeds_mcp.config import state_dir
from threeds_mcp.files import vfile
from threeds_mcp.files.vfile import (
    NAGLE_ARM,
    NODELAY_ARM,
    VFileClient,
    tcp_connector,
    throughput_source_refusal,
)

PATH = "sdmc:/3ds-mcp/testapp/boot.txt"


def nodelay_of(sock: socket.socket) -> int:
    # macOS reports a set TCP_NODELAY as 4 (its flag bit), Linux as 1.
    return 1 if sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) else 0


@pytest.fixture
def stub():
    s = FakeVFileStub({PATH: b"hello"})
    yield s
    s.close()


@pytest.fixture
def listener():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    yield sock
    sock.close()


# ---- the default connector, on a real socket pair -----------------------------------------------------------------
def test_a_fresh_socket_runs_with_nagle(listener):
    """The baseline the next tests are measured against (Linux and macOS both default to TCP_NODELAY = 0)."""
    plain = socket.create_connection(listener.getsockname(), 2.0)
    try:
        assert nodelay_of(plain) == 0
    finally:
        plain.close()


def test_the_default_connector_sets_nodelay_when_the_flag_is_on(stub):
    client = VFileClient("127.0.0.1", port=stub.port, pause_s=0.0, nodelay=True)  # no connect=: the real default
    try:
        client.reconnect()
        assert client._sock is not None and nodelay_of(client._sock) == 1
        assert client.stat(PATH).exists  # and it still speaks vFile
    finally:
        client.close()


def test_the_default_connector_leaves_the_socket_alone_when_the_flag_is_off(stub):
    client = VFileClient("127.0.0.1", port=stub.port, pause_s=0.0)  # the flag defaults off
    try:
        client.reconnect()
        assert client._sock is not None and nodelay_of(client._sock) == 0
        assert client.nodelay is False
    finally:
        client.close()


def test_every_reconnect_of_the_default_connector_sets_it_again(stub):
    client = VFileClient("127.0.0.1", port=stub.port, pause_s=0.0, nodelay=True, max_opens=1)
    try:
        client.reconnect()
        first = client._sock
        client.reconnect()
        assert client._sock is not first and client._sock is not None and nodelay_of(client._sock) == 1
        assert client.connections == 2
    finally:
        client.close()


def test_a_connector_passed_in_is_used_as_is(stub):
    """With ``nodelay`` off a connector handed in is the caller's own (a test double) and is used as is."""
    seen: list[int] = []

    def mine(host: str, port: int, timeout: float) -> socket.socket:
        sock = stub.connect(host, port, timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 0)
        seen.append(port)
        return sock

    client = VFileClient("127.0.0.1", connect=mine, pause_s=0.0)
    try:
        client.reconnect()
        assert seen and client._sock is not None and nodelay_of(client._sock) == 0
    finally:
        client.close()


def test_nodelay_together_with_a_connector_is_refused_not_dropped(stub):
    """Pre-review m2: the flag used to vanish silently when a connector was passed as well."""
    with pytest.raises(ValueError, match="tcp_connector"):
        VFileClient("127.0.0.1", connect=stub.connect, nodelay=True)
    VFileClient("127.0.0.1", connect=tcp_connector(nodelay=True), pause_s=0.0).close()  # the supported way


@pytest.mark.parametrize("flag", [True, False])
def test_tcp_connector_with_a_port_override_dials_that_port(listener, flag):
    connect = tcp_connector(nodelay=flag, port=listener.getsockname()[1])
    sock = connect("127.0.0.1", 1, 2.0)  # the asked-for port 1 is ignored
    try:
        assert nodelay_of(sock) == (1 if flag else 0)
    finally:
        sock.close()


class _Sock:
    """A socket double whose ``setsockopt`` can fail; records ``close`` and every option set."""

    def __init__(self, fail: bool) -> None:
        self.fail, self.closed, self.options = fail, False, []

    def setsockopt(self, level: int, name: int, value: int) -> None:
        if self.fail:
            raise OSError(22, "invalid argument")
        self.options.append((level, name, value))

    def close(self) -> None:
        self.closed = True


def test_a_failing_setsockopt_closes_the_socket_and_raises(monkeypatch):
    sock = _Sock(fail=True)
    monkeypatch.setattr(vfile.socket, "create_connection", lambda *a, **k: sock)
    with pytest.raises(OSError):
        tcp_connector(nodelay=True)("127.0.0.1", 4002, 1.0)
    assert sock.closed


def test_off_touches_no_option(monkeypatch):
    sock = _Sock(fail=True)  # would raise if anything were set
    monkeypatch.setattr(vfile.socket, "create_connection", lambda *a, **k: sock)
    assert tcp_connector(nodelay=False)("127.0.0.1", 4002, 1.0) is sock
    assert sock.options == [] and not sock.closed


def test_the_failure_reaches_the_client_as_a_transport_error_with_no_socket_kept(monkeypatch):
    monkeypatch.setattr(vfile.socket, "create_connection", lambda *a, **k: _Sock(fail=True))
    client = VFileClient("127.0.0.1", pause_s=0.0, nodelay=True)
    with pytest.raises(OSError):
        client.reconnect()
    assert client._sock is None and client.connections == 0


# ---- the calibration coupling (7.3) -------------------------------------------------------------------------------
def test_the_arm_names_are_the_plan_s_strings():
    assert (NAGLE_ARM, NODELAY_ARM) == ("P0.5n nagle", "P0.5n nodelay")


@pytest.mark.parametrize(
    ("flag", "source", "refused"),
    [
        (False, NODELAY_ARM, True),  # too generous for a client that still runs Nagle
        (False, "P0.5n nodelay, median of 4", True),
        (True, NODELAY_ARM, False),
        (True, NAGLE_ARM, False),  # only cautious
        (False, NAGLE_ARM, False),
        (False, "P0.5 first sitting", False),  # an older number that names no arm
        (False, "P0.5n nodelayed", True),  # a near miss of the arm's name fails closed (pre-review m1)
        (False, "P0.5n NoDelay", True),
        (False, "P0.5n no-delay", True),
        (False, "P0.5n  nodelay", True),
        (False, "P0.5n nagle, median of 4", True),  # only the exact Nagle string is let through
        (False, "P0.5n", True),
        (False, "p0.5N NODELAY", True),
        (False, "P0.5n nagle", False),
        (False, "P0.5N NAGLE", False),  # the Nagle arm is matched case-insensitively
        (False, "  P0.5n nagle ", False),  # calibrate strips the source
        (True, "P0.5n nodelayed", False),  # flag on: the rule only stops a too-generous number
        (False, "P0.5, P0.6", False),  # older sources that never name P0.5n
    ],
)
def test_the_throughput_source_must_match_the_arm_the_flag_picks(flag, source, refused):
    reason = throughput_source_refusal(flag, source)
    assert (reason is not None) is refused
    if refused:
        assert "vfile_nodelay" in reason and "P0.5n" in reason


@pytest.mark.parametrize("source", [NAGLE_ARM, NODELAY_ARM])
def test_both_arm_strings_pass_calibrate_s_source_check(source):
    """The arm names must survive `calibrate`'s privacy filter (a dotted probe id is not a hostname)."""
    from threeds_mcp.calibrate import _check_source  # noqa: PLC0415

    assert _check_source("vfile_throughput_bps", source) == source


# ---- the GDB client (gdb/client.py _tcp_connect) -----------------------------------------------------------
def test_the_gdb_connector_has_nodelay_set_on_a_real_stream(listener):
    """True today by asyncio's own doing; the wiring makes it explicit. Either way a real stream has it."""
    from threeds_mcp.gdb.client import _tcp_connect  # noqa: PLC0415
    from anyio.abc import SocketAttribute  # noqa: PLC0415

    async def go() -> int:
        stream = await _tcp_connect("127.0.0.1", listener.getsockname()[1])
        try:
            return nodelay_of(stream.extra(SocketAttribute.raw_socket))
        finally:
            await stream.aclose()

    assert asyncio.run(go()) == 1


class _NoRawStream:
    """A test double stream with no ``raw_socket`` attribute."""

    def extra(self, attribute, default=None):
        return default


class _BadRawStream:
    def __init__(self) -> None:
        self.raw = _Sock(fail=True)

    def extra(self, attribute, default=None):
        return self.raw


def test_a_gdb_stream_without_raw_socket_is_skipped_and_a_failing_setsockopt_raises(monkeypatch):
    from threeds_mcp.gdb import client  # noqa: PLC0415

    streams = iter([_NoRawStream(), _BadRawStream()])

    async def fake_connect_tcp(host, port):
        return next(streams)

    monkeypatch.setattr(client.anyio, "connect_tcp", fake_connect_tcp)

    async def go() -> None:
        assert isinstance(await client._tcp_connect("127.0.0.1", 1), _NoRawStream)  # skipped, no error
        with pytest.raises(OSError):  # on a real TCP stream a failing setsockopt raises (review M9)
            await client._tcp_connect("127.0.0.1", 1)

    asyncio.run(go())


# ---- wiring._port_connector -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("flag", [True, False])
def test_the_wiring_port_connector_follows_the_flag(listener, flag):
    from threeds_mcp.server import wiring  # noqa: PLC0415

    sock = wiring._port_connector(listener.getsockname()[1], nodelay=flag)("127.0.0.1", 1, 2.0)
    try:
        assert nodelay_of(sock) == (1 if flag else 0)
    finally:
        sock.close()


# ---- the real path: calibrate -> flag set by hand -> load -> accept (pre-review M1) -----------------------------------
GOOD_STAMP = 'cleared = "RESULTS.md 2026-11-02"'


def results_with(source: str, value: int = 20000) -> str:
    return (
        "# P0 results\n\n```toml calibration\n"
        f'vfile_throughput_bps = {{ value = {value}, source = "{source}" }}\n'
        '```\n'
    )


def calibrate(tmp_path, source: str) -> tuple[int, str, str]:
    results = tmp_path / "RESULTS.md"
    results.write_text(results_with(source), encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    code = run_calibrate(results, False, out, err)
    return code, out.getvalue(), err.getvalue()


def test_calibrate_writes_the_source_as_data_and_the_loader_reads_it_back(tmp_path):
    code, _out, err = calibrate(tmp_path, NAGLE_ARM)
    assert code == 0, err
    text = (state_dir() / "calibration.toml").read_text()
    assert '[sources]\nvfile_throughput_bps = "P0.5n nagle"' in text and "# P0.5n nagle" in text  # data and comment
    cal = load_calibration()
    assert not cal.inert and cal.param("vfile_throughput_bps") == 20000
    assert cal.source_note("vfile_throughput_bps") == NAGLE_ARM and cal.source_note("press_gap_ms") is None


def test_a_nodelay_throughput_is_refused_at_load_until_the_flag_is_cleared_by_hand_and_then_accepted(tmp_path):
    from threeds_mcp.server.calaccept import is_accepted, record_acceptance  # noqa: PLC0415

    code, out, err = calibrate(tmp_path, NODELAY_ARM)
    assert code == 0, err  # calibrate cannot know the flag, so it writes the file ...
    assert "vfile_nodelay" in out and "stays inert" in out  # ... and says what is still to do
    # 1. the file as calibrate wrote it (flag off): inert, with the reason, defaults in force, nothing to accept
    cal = load_calibration()
    assert cal.inert and "vfile_nodelay" in cal.reason and "P0.5n" in cal.reason
    assert cal.param("vfile_throughput_bps") == 8192 and not cal.flag("vfile_nodelay")
    assert not is_accepted(cal, state_dir())
    # 2. the flag set by hand, as a person edits the file: it loads, and is accepted by its digest like any change
    path = state_dir() / "calibration.toml"
    path.write_text(path.read_text() + f"\n[flags.vfile_nodelay]\non = true\n{GOOD_STAMP}\n", encoding="utf-8")
    cal = load_calibration()
    assert not cal.inert and cal.flag("vfile_nodelay") and cal.param("vfile_throughput_bps") == 20000
    assert cal.source_note("vfile_throughput_bps") == NODELAY_ARM
    assert not is_accepted(cal, state_dir())  # a change: the guard question is still needed
    record_acceptance(cal, state_dir())
    assert is_accepted(cal, state_dir())
    # 3. the flag turned off again (or never given the stamp): inert once more
    path.write_text(path.read_text().replace("on = true", "on = false"), encoding="utf-8")
    assert load_calibration().inert and "vfile_nodelay" in load_calibration().reason


def test_a_near_miss_source_is_refused_at_load_while_the_flag_is_off(tmp_path):
    for source in ("P0.5n nodelayed", "P0.5n no-delay", "P0.5n nagle, median of 4"):
        code, out, err = calibrate(tmp_path, source)
        assert code == 0, err
        cal = load_calibration()
        assert cal.inert and "vfile_nodelay" in cal.reason, source
        assert "stays inert" in out  # calibrate tells the operator at write time


def test_a_nagle_or_older_source_loads_with_the_flag_off_and_a_nagle_source_with_it_on(tmp_path):
    for source in (NAGLE_ARM, "P0.5 first sitting"):
        code, out, err = calibrate(tmp_path, source)
        assert code == 0 and "vfile_nodelay" not in out, err
        assert not load_calibration().inert
    path = state_dir() / "calibration.toml"
    calibrate(tmp_path, NAGLE_ARM)
    path.write_text(path.read_text() + f"\n[flags.vfile_nodelay]\non = true\n{GOOD_STAMP}\n", encoding="utf-8")
    assert not load_calibration().inert  # a nagle number with the flag on is only cautious


def test_a_file_without_sources_loads_as_before_and_a_bad_sources_table_is_refused():
    path = state_dir() / "calibration.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[params]\nvfile_throughput_bps = 20000\n", encoding="utf-8")
    assert not load_calibration().inert  # the older shape (hand-written, no [sources]) is unchanged
    for body in ('[sources]\nmystery = "x"\n', "[sources]\nvfile_throughput_bps = 5\n", 'sources = "x"\n'):
        path.write_text("[params]\nvfile_throughput_bps = 20000\n" + body, encoding="utf-8")
        assert load_calibration().inert, body


def test_the_flag_exists_and_is_off_by_default():
    assert "vfile_nodelay" in FLAG_NAMES
    path = state_dir() / "calibration.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[params]\nvfile_throughput_bps = 20000\n", encoding="utf-8")
    assert load_calibration().flag("vfile_nodelay") is False


# ---- the wiring: the flag reaches the vFile socket through the real build path -----------------------------------------
def _calibration(flag_on: bool):
    path = state_dir() / "calibration.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = f'\n[flags.vfile_nodelay]\non = true\n{GOOD_STAMP}\n' if flag_on else ""
    path.write_text("[params]\nvfile_throughput_bps = 20000\n" + flags, encoding="utf-8")
    return load_calibration()


@pytest.mark.parametrize("flag", [True, False])
def test_the_loopback_vfile_connector_of_the_wiring_follows_the_flag(listener, monkeypatch, flag):
    from threeds_mcp.config import ENV_VFILE_PORT  # noqa: PLC0415
    from threeds_mcp.server import wiring  # noqa: PLC0415

    monkeypatch.setenv(ENV_VFILE_PORT, str(listener.getsockname()[1]))
    connect = wiring._vfile_connect("127.0.0.1", nodelay=_calibration(flag).flag("vfile_nodelay"))
    assert connect is not None
    sock = connect("127.0.0.1", 1, 2.0)
    try:
        assert nodelay_of(sock) == (1 if flag else 0)
    finally:
        sock.close()


def test_the_real_port_gets_the_default_connector_whatever_the_flag(monkeypatch):
    from threeds_mcp.config import ENV_VFILE_PORT  # noqa: PLC0415
    from threeds_mcp.server import wiring  # noqa: PLC0415

    monkeypatch.delenv(ENV_VFILE_PORT, raising=False)
    assert wiring._vfile_connect("127.0.0.1", nodelay=True) is None


@pytest.mark.parametrize("flag", [True, False])
def test_sdfiles_builds_its_default_client_from_the_flag(flag):
    from threeds_mcp.files import SdFiles  # noqa: PLC0415

    files = SdFiles("127.0.0.1", manifests=None, run=None, gdb=None, calibration=_calibration(flag),  # type: ignore[arg-type]
                    read_paths=lambda: (), lister=None, record_reader=lambda *a, **k: None)  # type: ignore[arg-type]
    assert files._client().nodelay is flag


def test_sdfiles_with_a_connector_leaves_the_flag_to_that_connector():
    """The loopback path routes the flag through `_port_connector`; `VFileClient` refuses both, so `_client` must not pass it."""
    from threeds_mcp.files import SdFiles  # noqa: PLC0415

    files = SdFiles("127.0.0.1", manifests=None, run=None, gdb=None, calibration=_calibration(True),  # type: ignore[arg-type]
                    connect=tcp_connector(nodelay=True), read_paths=lambda: (), lister=None,  # type: ignore[arg-type]
                    record_reader=lambda *a, **k: None)
    assert files._client().nodelay is False
