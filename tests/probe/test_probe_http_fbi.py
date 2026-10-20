import time
import urllib.error
import urllib.request

import pytest

from probe import fbipush, httpserve


def test_httpserve_serves_one_file_once_and_closes(tmp_path):
    payload = b"x" * 70_000
    target = tmp_path / "app.bin"
    target.write_bytes(payload)
    served = httpserve.serve_file(target, "127.0.0.1")
    try:
        assert httpserve.is_issued(served.url)
        with urllib.request.urlopen(str(served.url)) as response:
            assert response.read() == payload
        assert served.finished.wait(5)
        assert served.bytes_sent == len(payload) and served.complete
        with pytest.raises(OSError):
            urllib.request.urlopen(str(served.url), timeout=1)  # closed after the transfer
    finally:
        served.close()


def test_wrong_path_is_denied(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    with httpserve.serve_file(target, "127.0.0.1") as served:
        base = str(served.url).rsplit("/", 1)[0]
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + "/guess", timeout=2)
        assert error.value.code == 404
        assert served.bytes_sent == 0


def test_bind_must_be_lan_and_file_must_exist(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    with pytest.raises(httpserve.ServeError):
        httpserve.serve_file(target, "0.0.0.0")
    with pytest.raises(httpserve.ServeError):
        httpserve.serve_file(target, "8.8.8.8")
    with pytest.raises(httpserve.ServeError):
        httpserve.serve_file(tmp_path / "missing", "127.0.0.1")


def test_timeout_closes_server(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    served = httpserve.serve_file(target, "127.0.0.1", timeout_s=0.2)
    served._thread.join(3)
    assert not served._thread.is_alive()


def test_url_object_cannot_be_forged(tmp_path):
    forged = httpserve.LocalFileUrl("http://127.0.0.1:1/x")
    assert not httpserve.is_issued(forged)
    with pytest.raises(fbipush.RefusedUrl):
        fbipush.push("127.0.0.1", forged, connect=lambda *a: pytest.fail("opened"))


def test_url_is_refused_after_the_server_closed(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    served = httpserve.serve_file(target, "127.0.0.1")
    url = served.url
    assert httpserve.is_issued(url)
    served.close()
    assert not httpserve.is_issued(url)


def test_fbipush_sends_u32_length_and_url(tmp_path):
    from probe_fakes import FakeFbi

    fbi = FakeFbi()
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    try:
        with httpserve.serve_file(target, "127.0.0.1") as served:
            fbipush.push("127.0.0.1", served.url, port=fbi.port)
            for _ in range(100):
                if fbi.received:
                    break
                time.sleep(0.02)
            assert fbi.received == [str(served.url).encode() + b"\n"]
    finally:
        fbi.close()


@pytest.mark.parametrize("bad", ["http://127.0.0.1:9/x", b"http://127.0.0.1:9/x", None, 5])
def test_fbipush_refuses_everything_else(bad):
    opened = []
    with pytest.raises(fbipush.RefusedUrl):
        fbipush.push("127.0.0.1", bad, connect=lambda *a: opened.append(a))
    assert opened == []


def test_fbipush_refuses_a_lookalike_subclass():
    class Fake(str):
        pass

    with pytest.raises(fbipush.RefusedUrl):
        fbipush.push("127.0.0.1", Fake("http://127.0.0.1:9/x"))


def test_fbipush_refuses_public_console_address(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    with httpserve.serve_file(target, "127.0.0.1") as served:
        with pytest.raises(fbipush.RefusedUrl):
            fbipush.push("8.8.8.8", served.url)


# ---- Phase 2 errata E4: request log, held push, throttle ---------------------------------------------------
def test_httpserve_logs_time_peer_method_headers_and_range(tmp_path):
    target = tmp_path / "app.bin"
    target.write_bytes(b"y" * 40_000)
    ticks = iter(range(100, 200))
    served = httpserve.serve_file(target, "127.0.0.1", timer=lambda: float(next(ticks)))
    try:
        request = urllib.request.Request(str(served.url), headers={"Range": "bytes=0-9", "X-Probe": "1"})
        with urllib.request.urlopen(request) as response:
            assert len(response.read()) == 40_000                      # the server ignores Range (A12 measures it)
        assert served.finished.wait(5)
        (record,) = served.log
        assert record.t == 100.0 and record.peer == "127.0.0.1" and record.method == "GET" and record.path_ok
        assert record.range == "bytes=0-9" and record.headers["X-Probe"] == "1"
        assert record.status == 200 and record.bytes_sent == 40_000
        assert served.log_dicts()[0]["method"] == "GET"
        assert served.token not in repr(served.log_dicts())            # the token is never logged
    finally:
        served.close()


def test_httpserve_logs_a_denied_request_and_a_head(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    with httpserve.serve_file(target, "127.0.0.1") as served:
        base = str(served.url).rsplit("/", 1)[0]
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/guess", timeout=2)
        urllib.request.urlopen(urllib.request.Request(str(served.url), method="HEAD"), timeout=2).read()
        assert [(r.method, r.path_ok, r.status) for r in served.log] == [("GET", False, 404), ("HEAD", True, 200)]
        assert served.bytes_sent == 0 and not served.complete          # a HEAD is not a delivery


def test_httpserve_throttle_spreads_the_body(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"z" * (httpserve.CHUNK * 4))
    pauses: list[float] = []
    served = httpserve.serve_file(target, "127.0.0.1", throttle_s=12.0, sleep=pauses.append)
    try:
        with urllib.request.urlopen(str(served.url)) as response:
            response.read()
        assert served.finished.wait(5)
        assert len(pauses) == 3 and abs(sum(pauses) - 9.0) < 1e-6      # 3 gaps of 3 s between 4 chunks (12 s per 4)
    finally:
        served.close()


def test_held_push_keeps_the_connection_and_logs_the_ack(tmp_path):
    from probe_fakes import FakeFbi

    fbi = FakeFbi(fetch=True, ack=True, gated=True)
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    ticks = iter(range(10, 99))
    try:
        with httpserve.serve_file(target, "127.0.0.1") as served:
            held = fbipush.push("127.0.0.1", served.url, port=fbi.port, hold=True, timer=lambda: float(next(ticks)))
            assert held.t_push == 10.0
            assert held.wait_ack(0.2) is None                           # nothing before the user answers
            fbi.release("yes")
            ack = held.wait_ack(5)
            assert ack.byte == 0 and not ack.closed and ack.t == 11.0
            assert held.wait_ack(0.1) is ack                            # the same record afterwards
            assert served.finished.wait(5) and fbi.acks_sent == ["yes"]
            held.close()
    finally:
        fbi.close()


def test_held_push_after_no_gets_the_ack_and_no_request(tmp_path):
    from probe_fakes import FakeFbi

    fbi = FakeFbi(fetch=True, ack=True, gated=True)
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    try:
        with httpserve.serve_file(target, "127.0.0.1") as served:
            with fbipush.push("127.0.0.1", served.url, port=fbi.port, hold=True) as held:
                fbi.release("no")
                assert held.wait_ack(5).byte == 0
            assert served.log == [] and fbi.fetches == [] and fbi.acks_sent == ["no"]
    finally:
        fbi.close()


def test_held_push_sees_a_connection_closed_without_a_byte(tmp_path):
    import socket as _socket
    listener = _socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    with httpserve.serve_file(target, "127.0.0.1") as served:
        held = fbipush.push("127.0.0.1", served.url, port=listener.getsockname()[1], hold=True)
        conn, _ = listener.accept()
        conn.close()
        ack = held.wait_ack(2)
        assert ack.byte is None and ack.closed
        held.close()
    listener.close()


def test_a_plain_push_still_closes_and_returns_nothing(tmp_path):
    from probe_fakes import FakeFbi

    fbi = FakeFbi()
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    try:
        with httpserve.serve_file(target, "127.0.0.1") as served:
            assert fbipush.push("127.0.0.1", served.url, port=fbi.port) is None
    finally:
        fbi.close()
