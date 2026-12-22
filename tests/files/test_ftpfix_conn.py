"""FTPFIX m1 to m4, m12 and m14 on the client: a scripted bare server (to send what ftpd never would) and the model."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from threeds_mcp.files.ftpconn import Absent, Done, Fault, FtpConn


class Mini:
    """A one-connection scripted FTP server: it logs in, answers FEAT/TYPE/OPTS and hands every other line to ``script(line, send)``."""

    def __init__(self, script, *, banner: bytes = b"220 Hello!\r\n") -> None:
        self.script, self.banner = script, banner
        self.lines: list[str] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.data_listener: socket.socket | None = None
        self.ctl: socket.socket | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def __enter__(self) -> Mini:
        return self

    def __exit__(self, *exc: object) -> None:
        for sock in (self.listener, self.data_listener, self.ctl):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def send(self, data: bytes) -> None:
        assert self.ctl is not None
        self.ctl.sendall(data)

    def _run(self) -> None:
        try:
            self.ctl, _ = self.listener.accept()
            self.send(self.banner) if self.banner is not None else None
            buf = b""
            while True:
                chunk = self.ctl.recv(4096)
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode().strip("\r")
                    self.lines.append(line)
                    verb = line.split(" ")[0]
                    if verb == "USER":
                        self.send(b"230 ok\r\n")
                    elif verb == "FEAT":
                        self.send(b"211-Features\r\n MLST Type*;Size*;\r\n211 End\r\n")
                    elif verb in ("TYPE", "OPTS"):
                        self.send(b"200 ok\r\n")
                    else:
                        self.script(line, self)
        except OSError:
            return


def mlst(path: str, facts: str = "Type=file;Size=3;") -> bytes:
    return f"250-Listing\r\n {facts} {path}\r\n250 End\r\n".encode()


def open_to(port: int, **kw) -> FtpConn:
    opened = FtpConn.open("127.0.0.1", port, login=None, **kw)
    assert isinstance(opened, Done), opened
    return opened.value


# ---- m1: a reply nobody asked for -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("later", [False, True])
def test_m1_a_stray_reply_line_is_never_the_answer_to_the_next_command(later):
    def script(line, server):
        if line.startswith("MLST"):
            if later:
                server.send(mlst("/3ds/a"))
                threading.Timer(0.1, lambda: server.send(b"250 OK\r\n")).start()
            else:
                server.send(mlst("/3ds/a") + b"250 OK\r\n")
        elif line.startswith("DELE"):
            server.send(b"550 no\r\n")

    with Mini(script) as server:
        conn = open_to(server.port)
        assert isinstance(conn.stat("/3ds/a"), Done)
        time.sleep(0.4)
        gone = conn.delete("/3ds/a")
        assert isinstance(gone, Fault) and gone.kind == "lost", gone
        assert not any(line.startswith("DELE") for line in server.lines), server.lines


# ---- m2: the MLST answer is about the name asked ----------------------------------------------------------------------------------
@pytest.mark.parametrize(("answer", "good"), [("/3ds/a", True), ("/3DS/A", True), ("a", True), ("A", True), ("/other/name", False),
                                              ("/3ds/b", False), ("b", False)])
def test_m2_the_name_in_the_mlst_answer_is_compared_by_key(answer, good):
    with Mini(lambda line, server: server.send(mlst(answer)) if line.startswith("MLST") else None) as server:
        conn = open_to(server.port)
        got = conn.stat("/3ds/a")
        if good:
            assert isinstance(got, Done), got
        else:
            assert isinstance(got, Fault) and got.kind == "error" and not conn.alive, got


# ---- m3: a trickle cannot stretch the call ------------------------------------------------------------------------------------------
def test_m3_a_reply_sent_one_byte_at_a_time_ends_within_the_budget():
    def script(line, server):
        if line.startswith("MLST"):
            for byte in b"250-Listing\r\n " + b"x" * 400:
                server.send(bytes([byte]))
                time.sleep(0.1)

    with Mini(script) as server:
        conn = open_to(server.port, total_s=2.0)
        started = time.monotonic()
        got = conn.stat("/3ds/a")
        took = time.monotonic() - started
        assert isinstance(got, Fault) and got.kind in ("deadline", "lost"), got
        assert took < 3.5, took


# ---- m4: listing lines that cannot be read are counted ----------------------------------------------------------------------------
def test_m4_unread_listing_lines_are_counted_and_cdir_lines_are_not():
    body = (b"Type=cdir;Perm=el; /d\r\nType=file;Size=3; ok.txt\r\nSize=9; mystery.sav\r\nType=OS.unix=slink;Size=1; link\r\n"
            b"Type=dir; sub\r\n\r\n")

    def script(line, server):
        if line == "PASV":
            server.data_listener = socket.create_server(("127.0.0.1", 0))
            port = server.data_listener.getsockname()[1]
            server.send(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})\r\n".encode())
        elif line.startswith("MLSD"):
            server.send(b"150 here\r\n")
            data, _ = server.data_listener.accept()
            data.sendall(body)
            data.close()
            server.send(b"226 done\r\n")

    with Mini(script) as server:
        conn = open_to(server.port)
        listing = conn.list("/d")
        assert isinstance(listing, Done), listing
        assert [e.name for e in listing.value.entries] == ["ok.txt", "sub"] and listing.value.unread == 2, listing.value


# ---- m12 + the PASV answer that names another host --------------------------------------------------------------------------------
def test_m12_a_pasv_answer_naming_another_host_is_ignored_and_the_data_goes_to_the_console():
    def script(line, server):
        if line == "PASV":
            server.data_listener = socket.create_server(("127.0.0.1", 0))
            port = server.data_listener.getsockname()[1]
            server.send(f"227 Entering Passive Mode (192,0,2,7,{port >> 8},{port & 255})\r\n".encode())
        elif line.startswith("MLSD"):
            server.send(b"150 here\r\n")
            data, _ = server.data_listener.accept()
            data.sendall(b"Type=file;Size=3; ok.txt\r\n")
            data.close()
            server.send(b"226 done\r\n")

    with Mini(script) as server:
        conn = open_to(server.port)
        listing = conn.list("/d")
        assert isinstance(listing, Done) and [e.name for e in listing.value.entries] == ["ok.txt"], listing


def test_m12_a_control_timeout_during_pasv_is_not_data_port_and_a_refused_data_connect_is():
    def silent(line, server):
        pass  # PASV is never answered

    with Mini(silent) as server:
        conn = open_to(server.port, total_s=1.5)
        got = conn.list("/d")
        assert isinstance(got, Fault) and got.kind != "data_port", got

    def closed_port(line, server):
        if line == "PASV":
            probe = socket.create_server(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            probe.close()  # nothing listens there now
            server.send(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})\r\n".encode())

    with Mini(closed_port) as server:
        conn = open_to(server.port)
        got = conn.list("/d")
        assert isinstance(got, Fault) and got.kind == "data_port", got


# ---- m14: a badly formed host name ------------------------------------------------------------------------------------------------
def test_m14_a_host_name_that_cannot_be_encoded_is_a_config_fault_without_the_name():
    host = "bad..host" + "a" * 70 + ".example"
    got = FtpConn.open(host, 5000, login=None, total_s=2.0)
    assert isinstance(got, Fault) and got.kind in ("config", "unreachable"), got
    assert host not in got.text
    got = FtpConn.open("a" * 80 + ".b..c", 5000, login=None, total_s=2.0)
    assert isinstance(got, Fault) and host not in got.text
    got = FtpConn.open("", 5000, login=None, total_s=2.0)
    assert isinstance(got, Fault)
