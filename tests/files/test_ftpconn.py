"""FTP-F1: the FTP client module against the loopback model of ftpd (FTP-PLAN section 6: T1 client half, T2, T4, and the fake's own switches)."""

from __future__ import annotations

import os
import random
import resource
import threading
import time

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from threeds_mcp.files import ftpconn
from threeds_mcp.files.ftpconn import Absent, Done, Entry, Fault, FtpConn

BIG = random.Random(7).randbytes(300 * 1024)  # more than ftpd's 256 KiB write buffer


@pytest.fixture
def card():
    with ModelFtpd({"/3ds/a.3dsx": b"abc", "/3ds/sub/b.txt": b"b" * 10}, {"/empty"}) as fake:
        yield fake


def conn_to(fake: ModelFtpd, **kw) -> FtpConn:
    kw.setdefault("login", None)
    opened = FtpConn.open("127.0.0.1", fake.port, **kw)
    assert isinstance(opened, Done), opened
    return opened.value


# --- T1: the look -----------------------------------------------------------------------------------------------------


def test_t1_finds_ftpd_and_prepares_the_session(card):
    conn = conn_to(card)
    assert card.verbs == ["USER", "FEAT", "TYPE", "OPTS"]
    conn.close()


def test_t1_a_silent_listener_gets_one_look_and_no_bytes():
    with ModelFtpd(silent=True) as fake:
        opened = FtpConn.open("127.0.0.1", fake.port, login=None)
        assert isinstance(opened, Fault) and opened.kind == ftpconn.SILENT
        time.sleep(0.1)
        assert fake.connections == 1 and fake.bytes_received == 0


def test_t1_a_wrong_banner_is_not_ftpd():
    import socket

    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    threading.Thread(target=lambda: (lambda c: (c[0].sendall(b"220 ProFTPD ready\r\n"), time.sleep(0.3), c[0].close()))(server.accept()),
                     daemon=True).start()
    opened = FtpConn.open("127.0.0.1", port, login=None)
    server.close()
    assert isinstance(opened, Fault) and opened.kind == "not_ftpd"


def test_t1_nothing_listening_is_unreachable():
    import socket

    probe = socket.create_server(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    opened = FtpConn.open("127.0.0.1", port, login=None)
    assert isinstance(opened, Fault) and opened.kind == "unreachable"


def test_t1_a_server_that_has_no_mlst_is_not_ftpd(card, monkeypatch):
    monkeypatch.setattr(ModelFtpd.__dict__["__init__"].__globals__["_Session"], "do_feat", lambda self, arg: self.reply("211-Features\r\n UTF8\r\n211 End"))
    opened = FtpConn.open("127.0.0.1", card.port, login=None)
    assert isinstance(opened, Fault) and opened.kind == "not_ftpd"


# --- T2: the login ----------------------------------------------------------------------------------------------------


def test_t2_a_wrong_password_is_refused_and_never_shown(caplog):
    with ModelFtpd(login=("guy", "s3cr3t-pw")) as fake:
        opened = FtpConn.open("127.0.0.1", fake.port, login=("guy", "wrong-pw-9"))
    assert isinstance(opened, Fault) and opened.kind == "login" and opened.code == 430
    shown = repr(opened) + opened.text + caplog.text
    assert "wrong-pw-9" not in shown and "s3cr3t-pw" not in shown


def test_t2_a_login_of_530_is_a_login_fault_too():
    with ModelFtpd(login=("guy", "x"), login_code=530) as fake:
        opened = FtpConn.open("127.0.0.1", fake.port, login=("guy", "y"))
    assert isinstance(opened, Fault) and opened.kind == "login" and opened.code == 530


def test_t2_the_right_login_works_and_the_connection_shows_no_password():
    with ModelFtpd(login=("guy", "s3cr3t-pw")) as fake:
        conn = conn_to(fake, login=("guy", "s3cr3t-pw"))
        assert "s3cr3t-pw" not in repr(conn) and "s3cr3t-pw" not in repr(vars(conn))
        assert isinstance(conn.stat("/3ds"), Done | Absent)
        conn.close()


def test_t2_the_login_comes_from_the_env_when_config_is_asked(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "guy")
    monkeypatch.setenv("THREEDS_MCP_FTP_PASS", "envpw-77")
    with ModelFtpd(login=("guy", "envpw-77")) as fake:
        opened = FtpConn.open("127.0.0.1", fake.port)
        assert isinstance(opened, Done)
        opened.value.close()


def test_t2_half_a_login_is_a_config_fault_without_the_user_name(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "guyuser")
    opened = FtpConn.open("127.0.0.1", 1)
    assert isinstance(opened, Fault) and opened.kind == "config" and "guyuser" not in opened.text


# --- T4: only its verbs -----------------------------------------------------------------------------------------------


def test_t4_every_call_uses_only_the_fixed_verbs(card):
    conn = conn_to(card)
    conn.stat("/3ds/a.3dsx")
    conn.size("/3ds/a.3dsx")
    conn.list("/3ds")
    conn.read_all("/3ds/a.3dsx", limit=100)
    conn.store("/3ds/new.bin", b"zz")
    conn.mkdir("/3ds/d")
    conn.rename_raw("/3ds/new.bin", "/3ds/new2.bin")
    conn.delete("/3ds/new2.bin")
    conn.rmdir("/3ds/d")
    conn.close()
    assert set(card.verbs) <= ftpconn.VERBS
    assert not {"SITE", "ABOR", "NLST", "EPSV"} & set(card.verbs)
    assert {"MLST", "SIZE", "MLSD", "RETR", "STOR", "MKD", "RNFR", "RNTO", "DELE", "RMD", "PASV"} <= set(card.verbs)


def test_t4_a_verb_outside_the_set_is_a_programming_error(card):
    conn = conn_to(card)
    with pytest.raises(AssertionError):
        conn._command("SITE", "X")


# --- operations ------------------------------------------------------------------------------------------------------


def test_stat_file_folder_and_the_one_absent_answer(card):
    conn = conn_to(card)
    assert conn.stat("/3ds/a.3dsx") == Done(Entry("a.3dsx", False, 3))
    assert conn.stat("/3ds") == Done(Entry("3ds", True, None))
    assert conn.stat("/3ds/none") == Absent()


def test_stat_a_550_with_other_words_is_a_fault_not_absent(card):
    conn = conn_to(card)
    fake_rules = card.fail_rules
    from tests.fakes.ftpd_model import _Rule

    fake_rules.append(_Rule("MLST", 550))
    card.error_text = lambda code: "Permission denied"  # type: ignore[method-assign]
    result = conn.stat("/3ds/a.3dsx")
    assert isinstance(result, Fault) and result.kind == "error" and result.code == 550 and not conn.alive


def test_a_bare_450_is_a_fault_never_absent(card):
    from tests.fakes.ftpd_model import _Rule

    card.fail_rules.append(_Rule("MLST", 450))
    result = conn_to(card).stat("/3ds/a.3dsx")
    assert isinstance(result, Fault) and result.code == 450


def test_list_skips_the_cdir_line_and_gives_raw_names(card):
    conn = conn_to(card)
    result = conn.list("/3ds")
    assert result == Done(ftpconn.Listing((Entry("a.3dsx", False, 3), Entry("sub", True, None))))


def test_list_cuts_at_500_and_says_so():
    files = {f"/d/f{i:04}": b"" for i in range(520)}
    with ModelFtpd(files) as fake:
        conn = conn_to(fake)
        result = conn.list("/d")
        assert isinstance(result, Done) and result.value.truncated and len(result.value.entries) == ftpconn.MAX_ENTRIES
        assert not conn.alive


def test_a_name_that_is_not_text_is_a_fault_not_an_exception():
    with ModelFtpd({"/d/bad\udcff": b"x"}) as fake:
        result = conn_to(fake).list("/d")
    assert isinstance(result, Fault) and result.kind == "error"


def test_a_line_break_in_a_path_is_unsafe_and_nothing_is_sent(card):
    conn = conn_to(card)
    result = conn.stat("/3ds/a\nDELE /3ds/a.3dsx")
    assert isinstance(result, Fault) and result.kind == "unsafe"
    assert card.path_commands() == [] and "/3ds/a.3dsx" in card.files


def test_read_all_returns_every_byte_and_checks_the_length():
    with ModelFtpd({"/f.bin": BIG}) as fake:
        conn = conn_to(fake)
        assert conn.read_all("/f.bin", limit=len(BIG)) == Done(BIG)


def test_read_all_over_the_limit_is_too_big_with_no_retr():
    with ModelFtpd({"/f.bin": BIG}) as fake:
        conn = conn_to(fake)
        result = conn.read_all("/f.bin", limit=len(BIG) - 1)
        assert isinstance(result, Fault) and result.kind == "too_big" and result.size == len(BIG)
        assert "RETR" not in fake.verbs


def test_read_all_cut_half_way_with_a_226_returns_no_bytes():
    with ModelFtpd({"/f.bin": BIG}, cut_at=("RETR", "data")) as fake:
        result = conn_to(fake).read_all("/f.bin", limit=len(BIG))
    assert isinstance(result, Fault) and result.kind == "short" and not isinstance(result, Done)


def test_read_all_of_a_missing_file_is_a_fault_with_450(card):
    result = conn_to(card).read_all("/none", limit=10)
    assert isinstance(result, Fault) and result.code == 550  # SIZE says 550; RETR is never reached


def test_store_empties_the_target_and_writes_everything():
    with ModelFtpd({"/d/x": b"old"}, {"/d"}) as fake:
        conn = conn_to(fake)
        assert conn.store("/d/x", BIG) == Done(None)
        assert fake.files["/d/x"] == BIG


def test_store_226_does_not_prove_the_tail_and_lose_tail_shows_it():
    with ModelFtpd({}, {"/d"}, lose_tail=True) as fake:
        assert conn_to(fake).store("/d/x", BIG) == Done(None)
        assert len(fake.files["/d/x"]) < len(BIG)


def test_mkdir_accepts_257_and_250_and_reports_550_for_an_existing_name():
    for v321 in (False, True):
        with ModelFtpd({}, {"/d"}, v321=v321) as fake:
            conn = conn_to(fake)
            assert conn.mkdir("/d/new") == Done(None)
            again = conn_to(fake).mkdir("/d/new")
            assert isinstance(again, Fault) and again.code == 550


def test_rmdir_of_a_full_folder_is_550_and_delete_and_rename_work(card):
    conn = conn_to(card)
    full = conn.rmdir("/3ds")
    assert isinstance(full, Fault) and full.code == 550
    assert conn_to(card).delete("/3ds/a.3dsx") == Done(None)
    assert conn_to(card).rename_raw("/3ds/sub/b.txt", "/3ds/c.txt") == Done(None)
    assert card.files == {"/3ds/c.txt": b"b" * 10}


def test_rename_over_an_existing_file_deletes_it_first_in_the_fake(card):
    assert conn_to(card).rename_raw("/3ds/sub/b.txt", "/3ds/a.3dsx") == Done(None)
    assert card.files == {"/3ds/a.3dsx": b"b" * 10}


# --- cuts and the switches: what the module reports -------------------------------------------------------------------


def test_a_lost_answer_to_a_changing_command_says_the_effect_is_unknown():
    with ModelFtpd({"/a": b"1"}, cut_at=("DELE", "after")) as fake:
        result = conn_to(fake).delete("/a")
        assert isinstance(result, Fault) and result.kind == "lost" and result.effect_unknown
        assert "/a" not in fake.files


def test_a_lost_rnfr_answer_says_nothing_was_sent_to_change():
    with ModelFtpd({"/a": b"1"}, cut_at=("RNFR", "before")) as fake:
        result = conn_to(fake).rename_raw("/a", "/b")
        assert isinstance(result, Fault) and not result.effect_unknown and "/a" in fake.files


@pytest.mark.real_time
def test_a_silent_answer_waits_three_seconds_for_a_changing_command():
    with ModelFtpd({"/a": b"1"}, late_command=("DELE", 1.0)) as fake:
        started = time.monotonic()
        result = conn_to(fake).delete("/a")
        took = time.monotonic() - started
    assert isinstance(result, Fault) and result.effect_unknown
    assert ftpconn.CHANGE_WAIT_S - 0.3 < took < ftpconn.CHANGE_WAIT_S + 1.0


def test_a_cut_store_leaves_a_short_file_and_a_fault_with_the_effect_unknown():
    with ModelFtpd({}, {"/d"}, cut_at=("STOR", "data"), cut_bytes=50_000) as fake:
        result = conn_to(fake, total_s=4).store("/d/x", BIG)
        assert isinstance(result, Fault) and result.effect_unknown
        assert len(fake.files["/d/x"]) == 50_000


def test_the_deadline_is_one_for_the_whole_connection(card):
    now = [100.0]
    conn = conn_to(card, total_s=10, clock=lambda: now[0])
    now[0] = 111.0
    result = conn.stat("/3ds")
    assert isinstance(result, Fault) and result.kind == "deadline"
    assert "MLST" not in card.verbs


def test_hard_close_resets_and_the_next_call_is_a_fault_not_an_exception(card):
    conn = conn_to(card)
    conn.hard_close()
    result = conn.stat("/3ds")
    assert isinstance(result, Fault) and result.kind == "lost"


def test_a_reconnect_can_be_refused_and_is_a_fault():
    with ModelFtpd(refuse_reconnect=True) as fake:
        first = conn_to(fake)
        second = FtpConn.open("127.0.0.1", fake.port, login=None)
        assert isinstance(second, Fault) and second.kind in ("lost", "not_ftpd", "silent", "unreachable")
        first.close()


def test_a_command_during_a_transfer_is_503_and_closes_in_the_fake(card):
    import socket

    ctl = socket.create_connection(("127.0.0.1", card.port))
    ctl.settimeout(2)
    file = ctl.makefile("rwb")
    file.readline()
    file.write(b"PASV\r\n")
    file.flush()
    reply = file.readline().decode()
    nums = reply[reply.index("(") + 1:reply.index(")")].split(",")
    data = socket.create_connection(("127.0.0.1", int(nums[4]) * 256 + int(nums[5])))
    file.write(b"STOR /3ds/z\r\n")
    file.flush()
    assert file.readline().startswith(b"150")
    file.write(b"MLST /\r\n")
    file.flush()
    assert file.readline().startswith(b"503")
    try:
        assert file.readline() == b""
    except ConnectionResetError:
        pass  # the fake closes with a reset
    data.close()
    ctl.close()


def test_stor_503_has_already_cut_the_file(card):
    import socket

    ctl = socket.create_connection(("127.0.0.1", card.port))
    file = ctl.makefile("rwb")
    file.readline()
    file.write(b"STOR /3ds/a.3dsx\r\n")
    file.flush()
    assert file.readline().startswith(b"503")
    assert card.files["/3ds/a.3dsx"] == b""
    ctl.close()


def test_the_old_session_writes_its_tail_late_after_a_cut_store():
    with ModelFtpd({}, {"/d"}, cut_at=("STOR", "data"), cut_bytes=20_000) as fake:
        conn_to(fake, total_s=3).store("/d/t1", BIG)
        assert len(fake.files["/d/t1"]) == 20_000
        time.sleep(0.2)
        fake.release_tail()
        assert fake.files["/d/t1"] == BIG[: len(fake.files["/d/t1"])] and len(fake.files["/d/t1"]) > 20_000


def test_close_is_quiet_when_the_server_is_gone(card):
    conn = conn_to(card)
    card.close()
    conn.close()
    assert not conn.alive


def test_a_socket_numbered_over_1024_is_not_taken_for_a_reply_nobody_asked_for(card):
    """``select.select`` raises for such a socket, and the raise read as "ftpd sent a reply that no command asked for"."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 1400
    if soft != resource.RLIM_INFINITY and soft < want:
        if hard != resource.RLIM_INFINITY and hard < want:
            pytest.skip("this machine does not allow 1,400 open files")
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    held: list[int] = []
    try:
        while not held or held[-1] < 1100:
            held.append(os.open(os.devnull, os.O_RDONLY))
        opened = FtpConn.open("127.0.0.1", card.port)
        assert isinstance(opened, Done), opened
        conn = opened.value
        assert conn._ftp.sock.fileno() > 1024
        assert isinstance(conn.list("/"), Done)
        card._sessions[-1].reply("226 late")  # the guard itself still works up there
        time.sleep(0.2)
        late = conn.list("/")
        assert isinstance(late, Fault) and late.kind == "lost" and "no command asked for" in late.text
        conn.hard_close()
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
