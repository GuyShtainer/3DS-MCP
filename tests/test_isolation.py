import os
import socket
from pathlib import Path

import pytest

from tests.conftest import NetworkFence


def test_env_points_into_a_temp_dir(isolated_env):
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "THREEDS_MCP_CONFIG_DIR",
                 "THREEDS_MCP_STATE_DIR", "THREEDS_MCP_GUARD_SOCK"):  # fmt: skip
        assert Path(os.environ[name]).is_relative_to(isolated_env)


@pytest.mark.parametrize("host", ["203.0.113.7", "8.8.8.8", "example.invalid"])
def test_non_loopback_sends_and_connects_are_blocked(host, fence_violations):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        with pytest.raises(NetworkFence):
            sock.sendto(b"x", (host, 4950))
        with pytest.raises(NetworkFence):
            sock.sendto(b"x", 0, (host, 4950))
        with pytest.raises(NetworkFence):
            sock.sendmsg([b"x"], [], 0, (host, 4950))
        with pytest.raises(NetworkFence):
            sock.connect((host, 4950))
        with pytest.raises(NetworkFence):
            sock.connect_ex((host, 4950))
    assert len(fence_violations) == 5
    fence_violations.clear()


def test_loopback_still_works(udp_receiver):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"hi", ("127.0.0.1", udp_receiver.port))
    assert udp_receiver.drain(1.0) == [b"hi"]
