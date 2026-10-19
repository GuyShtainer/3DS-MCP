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
