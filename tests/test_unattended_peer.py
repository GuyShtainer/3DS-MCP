"""``read_peer``: what the kernel says of the program on the other end of the keeper's socket (brief UN-U1a-2).

Each test names the change that must turn it red.
"""

import os
import socket
import subprocess
import sys

import pytest

from threeds_mcp.unattended import peer as peer_module
from threeds_mcp.unattended.peer import read_peer
from threeds_mcp.unattended.rules import Peer

CONNECT_AND_WAIT = "import socket,sys\ns=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]);s.recv(1)\n"


@pytest.fixture
def pair():
    first, second = socket.socketpair()
    yield first
    first.close()
    second.close()


def test_peer_is_read_from_the_kernel(pair):
    """Red when a fact is not read, or read from anywhere but the socket."""
    assert read_peer(pair) == Peer(os.getpid(), os.getuid(), os.path.realpath(os.getcwd()))


def test_peer_of_a_second_process_has_its_pid_and_folder(isolated_env):
    """Red when our own folder (or pid) is returned."""
    folder = isolated_env / "elsewhere"
    folder.mkdir()
    path = str(isolated_env / "p.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(path)
        server.listen(1)
        server.settimeout(15)
        child = subprocess.Popen([sys.executable, "-I", "-c", CONNECT_AND_WAIT, path], cwd=folder,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)  # fmt: skip
        try:
            conn, _ = server.accept()
            with conn:
                assert read_peer(conn) == Peer(child.pid, os.getuid(), os.path.realpath(folder))
        finally:
            child.wait(15)


def test_a_pid_that_changes_during_the_read_is_no_peer(pair, monkeypatch):
    """Red when the pid is not read again after the user and the folder."""
    pids = iter([os.getpid(), os.getpid() + 1])
    monkeypatch.setattr(peer_module, "peer_pid", lambda sock: next(pids))
    assert read_peer(pair) is None


def test_no_pid_is_no_peer(pair):
    """Red when a closed or pid-less socket raises or gives a peer."""
    pair.close()
    assert read_peer(pair) is None


def test_a_folder_that_cannot_be_read_is_none(pair, monkeypatch):
    """Red when another user's process raises, or its unread folder comes back as text. Pid 1 belongs to root."""
    if os.getuid() == 0:
        pytest.skip("root can read every folder")
    monkeypatch.setattr(peer_module, "peer_pid", lambda sock: 1)
    assert read_peer(pair) == Peer(1, os.getuid(), None)
