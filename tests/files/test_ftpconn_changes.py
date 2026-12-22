"""FTP-F3 part a, step 2: a changing command that was sent and not clearly refused is "effect unknown" (FTP-PLAN 4.4).

Only an answer that starts with 4 or 5 and three digits proves "not done". ftpd's model cannot send a stranger's reply, so these tests
use a one-client raw server that greets like ftpd and answers one verb with the bytes given."""

from __future__ import annotations

import socket
import threading

import pytest

from threeds_mcp.files.ftpconn import Done, Fault, FtpConn

LOGIN_REPLIES = {
    "USER": b"230 OK\r\n", "FEAT": b"211-Features\r\n MLST Type*;Size*;\r\n211 End\r\n", "TYPE": b"200 OK\r\n", "OPTS": b"200 OK\r\n",
    "RNFR": b"350 Ready\r\n", "MKD": b"257 made\r\n", "RMD": b"250 OK\r\n", "DELE": b"250 OK\r\n", "RNTO": b"250 OK\r\n",
}


class OddServer:
    """Greets ``220 Hello!``, answers the session set-up like ftpd, and answers the verbs in ``odd`` with the raw bytes given."""

    def __init__(self, odd: dict[str, bytes]) -> None:
        self.replies = {**LOGIN_REPLIES, **odd}
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.seen: list[str] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        try:
            client, _ = self.listener.accept()
        except OSError:
            return
        with client:
            client.sendall(b"220 Hello!\r\n")
            pending = b""
            while True:
                try:
                    chunk = client.recv(4096)
                except OSError:  # the client reset the connection (a dead FtpConn does)
                    return
                if not chunk:
                    return
                pending += chunk
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    verb = line.decode("utf-8", "replace").split(" ")[0].strip().upper()
                    self.seen.append(verb)
                    client.sendall(self.replies.get(verb, b"200 OK\r\n"))

    def close(self) -> None:
        self.listener.close()


def conn_to(server: OddServer) -> FtpConn:
    opened = FtpConn.open("127.0.0.1", server.port, login=None, total_s=10)
    assert isinstance(opened, Done), opened
    return opened.value


ODD_REPLIES = [pytest.param(b"garbage\r\n", id="garbage"), pytest.param(b"250 \xff\xfe not text\r\n", id="undecodable"), pytest.param(b"150 hm\r\n", id="150")]


@pytest.mark.parametrize("reply", ODD_REPLIES)
def test_a_doubtful_answer_to_dele_says_the_effect_is_unknown(reply):
    server = OddServer({"DELE": reply})
    result = conn_to(server).delete("/a")
    server.close()
    assert isinstance(result, Fault) and result.effect_unknown, result
    assert server.seen[-1] == "DELE"


@pytest.mark.parametrize("reply", ODD_REPLIES)
def test_a_doubtful_answer_to_rnto_says_the_effect_is_unknown(reply):
    server = OddServer({"RNTO": reply})
    result = conn_to(server).rename_raw("/a", "/b")
    server.close()
    assert isinstance(result, Fault) and result.effect_unknown, result
    assert server.seen[-2:] == ["RNFR", "RNTO"]


@pytest.mark.parametrize("verb,call", [("MKD", lambda c: c.mkdir("/d")), ("RMD", lambda c: c.rmdir("/d"))])
def test_a_doubtful_answer_to_mkd_or_rmd_says_the_effect_is_unknown(verb, call):
    server = OddServer({verb: b"garbage\r\n"})
    result = call(conn_to(server))
    server.close()
    assert isinstance(result, Fault) and result.effect_unknown


@pytest.mark.parametrize("code", [b"550 nope\r\n", b"450 busy\r\n"])
def test_a_clear_refusal_of_a_changing_command_proves_it_was_not_done(code):
    for verb, call in (("DELE", lambda c: c.delete("/a")), ("RNTO", lambda c: c.rename_raw("/a", "/b"))):
        server = OddServer({verb: code})
        result = call(conn_to(server))
        server.close()
        assert isinstance(result, Fault) and not result.effect_unknown and result.code is not None, (verb, result)


@pytest.mark.parametrize("reply", ODD_REPLIES + [pytest.param(b"550 no\r\n", id="550")])
def test_rnfr_never_sets_the_effect_unknown(reply):
    server = OddServer({"RNFR": reply})
    result = conn_to(server).rename_raw("/a", "/b")
    server.close()
    assert isinstance(result, Fault) and not result.effect_unknown
    assert "RNTO" not in server.seen


def test_a_five_digit_start_that_is_not_three_digits_is_not_a_proof():
    server = OddServer({"DELE": b"5xx no\r\n"})
    result = conn_to(server).delete("/a")
    server.close()
    assert isinstance(result, Fault) and result.effect_unknown
