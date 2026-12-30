import pytest

from tests.test_guard_server import LiveGuard, wait_until
from threeds_mcp import __version__
from threeds_mcp.cli import main, send_neutral
from threeds_mcp.config import console_toml_path, guard_socket_path, read_console_config
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.script import Step


@pytest.fixture
def port(monkeypatch, udp_receiver):
    monkeypatch.setenv("THREEDS_MCP_IR_PORT", str(udp_receiver.port))
    return udp_receiver.port


def test_version():
    assert __version__ == "0.1.0"


def test_setup_writes_console_toml(capsys):
    assert main(["setup", "--host", "127.0.0.1"]) == 0
    cfg = read_console_config()
    assert (cfg.host, cfg.combo) == ("127.0.0.1", "L+DOWN+SELECT")
    assert str(console_toml_path()) in capsys.readouterr().out


def test_setup_rejects_a_hostname(capsys):
    assert main(["setup", "--host", "my-3ds.example"]) == 2
    assert not console_toml_path().exists()


def test_neutral_sends_three_exact_packets(port, udp_receiver):
    assert main(["--host", "127.0.0.1", "neutral"]) == 0
    assert udp_receiver.drain(0.5) == [NEUTRAL_PACKET] * 3


def test_neutral_uses_console_toml_and_global_host_overrides_it(port, udp_receiver):
    assert main(["neutral"]) == 2  # no config yet
    main(["setup", "--host", "127.0.0.2"])  # loopback, but not where the receiver listens
    assert main(["--host", "127.0.0.1", "neutral"]) == 0
    assert len(udp_receiver.drain(0.5)) == 3


def test_neutral_to_a_real_looking_console_is_blocked_by_the_fence(fence_violations):
    from tests.conftest import NetworkFence

    with pytest.raises(NetworkFence):
        main(["--host", "203.0.113.9", "neutral"])
    assert len(fence_violations) == 1
    fence_violations.clear()


def test_stop_without_a_guard_still_sends_neutral(port, udp_receiver, capsys):
    assert main(["--host", "127.0.0.1", "stop"]) == 0
    assert "not reachable" in capsys.readouterr().out
    assert udp_receiver.drain(0.5) == [NEUTRAL_PACKET] * 3


def test_stop_aborts_a_live_guard_then_sends_neutral_directly(port, udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as guard:
        guard.engine.grant(1)
        play, _ = guard.engine.start_play([Step(("A",), 2000)])
        assert wait_until(lambda: guard.engine.status()["playing"])
        assert main(["--host", "127.0.0.1", "stop"]) == 0
        assert play.finished.wait(1) and play.status == "aborted"
        assert udp_receiver.drain(0.3)[-1] == NEUTRAL_PACKET


def test_send_neutral_counts(port):
    assert send_neutral("127.0.0.1", port, repeats=2) == 2


def test_guard_command_needs_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: False})())
    main(["setup", "--host", "127.0.0.1"])
    assert main(["guard"]) == 2


def test_unknown_command_exits_nonzero():
    with pytest.raises(SystemExit):
        main(["power"])
