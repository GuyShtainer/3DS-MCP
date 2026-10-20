"""Lane A: the one-shot CIA server on loopback (no LAN, no console)."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.fakes.fbi_net import HOST, http_request
from threeds_mcp.install.serve import (
    OneShotServer,
    ServeError,
    bind_host_for,
    copy_for_serving,
    delete_copy,
)

pytestmark = pytest.mark.anyio


def ip(*octets: str) -> str:
    """A synthetic test address built from parts (never a real LAN address)."""
    return ".".join(octets)

PAYLOAD = bytes(range(256)) * 400  # ~100 KB


@pytest.fixture
def cia(tmp_path: Path) -> Path:
    path = tmp_path / "serve.cia"
    path.write_bytes(PAYLOAD)
    return path


def make(cia: Path, **kw) -> OneShotServer:  # type: ignore[no-untyped-def]
    return OneShotServer(cia, HOST, kw.pop("console_ip", HOST), kw.pop("bound_s", 30.0), **kw)


async def get(server: OneShotServer, **kw):  # type: ignore[no-untyped-def]
    parts = urlsplit(server.url)
    return await http_request(HOST, parts.port or 0, kw.pop("path", parts.path), **kw)


async def test_one_get_delivers_whole_file_and_closes(cia: Path) -> None:
    async with make(cia) as server:
        head, body = await get(server)
        delivery = await server.wait_done(5)
        assert head.startswith(b"HTTP/1.1 200")
        assert body == PAYLOAD
        assert delivery.complete and delivery.bytes_sent == len(PAYLOAD)
        assert delivery.sha1 == hashlib.sha1(PAYLOAD).hexdigest()
        assert server.closed


async def test_url_has_token_and_neutral_basename(cia: Path) -> None:
    async with make(cia) as server:
        path = urlsplit(server.url).path
        token, name = path.strip("/").split("/")
        assert name == "app.cia" and len(token) == 32 and int(token, 16) >= 0


async def test_tokens_differ_per_server(cia: Path) -> None:
    async with make(cia) as a, make(cia) as b:
        assert a.path != b.path


async def test_custom_basename(cia: Path) -> None:
    async with make(cia, basename="x.cia") as server:
        assert server.url.endswith("/x.cia")


async def test_wait_get_true_after_get(cia: Path) -> None:
    async with make(cia) as server:
        task = asyncio.create_task(get(server))
        assert await server.wait_get(5) is True
        await task


async def test_wait_get_false_on_timeout(cia: Path) -> None:
    async with make(cia) as server:
        assert await server.wait_get(0.1) is False


async def test_other_peer_closed_with_no_bytes_and_counted(cia: Path) -> None:
    async with make(cia, console_ip=ip("10", "0", "0", "9")) as server:
        head, body = await get(server)
        assert head == b"" and body == b""
        assert server.rejected == 1
        assert await server.wait_get(0.1) is False


async def test_head_closed_with_no_bytes(cia: Path) -> None:
    async with make(cia) as server:
        head, body = await get(server, method="HEAD")
        assert head == b"" and body == b""
        assert server.rejected == 1
        assert not server.closed  # not a delivery; the GET can still come


async def test_range_closed_with_no_bytes(cia: Path) -> None:
    async with make(cia) as server:
        head, _ = await get(server, headers={"Range": "bytes=0-9"})
        assert head == b"" and server.rejected == 1


async def test_wrong_path_closed_with_no_bytes(cia: Path) -> None:
    async with make(cia) as server:
        head, _ = await get(server, path="/wrong/app.cia")
        assert head == b"" and server.rejected == 1
        head, _ = await get(server, path=server.path.replace("app.cia", "other.cia"))
        assert head == b"" and server.rejected == 2


async def test_post_closed_with_no_bytes(cia: Path) -> None:
    async with make(cia) as server:
        head, _ = await get(server, method="POST")
        assert head == b""


async def test_rejects_do_not_consume_the_delivery(cia: Path) -> None:
    async with make(cia) as server:
        await get(server, method="HEAD")
        head, body = await get(server)
        assert head.startswith(b"HTTP/1.1 200") and body == PAYLOAD


async def test_second_get_after_delivery_refused(cia: Path) -> None:
    async with make(cia) as server:
        await get(server)
        await server.wait_done(5)
        with pytest.raises(OSError):
            head, _ = await get(server)
            if head == b"":
                raise OSError("closed")


async def test_short_delivery_when_client_aborts(tmp_path: Path) -> None:
    big = tmp_path / "big.cia"
    big.write_bytes(os.urandom(8 << 20))
    async with make(big) as server:
        parts = urlsplit(server.url)
        reader, writer = await asyncio.open_connection(HOST, parts.port)
        writer.write(f"GET {parts.path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await writer.drain()
        await reader.read(1000)
        writer.transport.abort()
        delivery = await server.wait_done(10)
        assert delivery.complete is False and delivery.sha1 is None
        assert delivery.bytes_sent < 8 << 20
        assert server.closed


async def test_bound_closes_server(cia: Path) -> None:
    async with make(cia, bound_s=0.2) as server:
        delivery = await server.wait_done(3)
        assert delivery.complete is False and delivery.bytes_sent == 0
        assert server.closed


async def test_exit_closes_server_on_cancel(cia: Path) -> None:
    server = make(cia)

    async def body() -> None:
        async with server:
            await asyncio.sleep(30)

    task = asyncio.create_task(body())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert server.closed


async def test_exit_closes_server_on_exception(cia: Path) -> None:
    server = make(cia)
    with pytest.raises(RuntimeError):
        async with server:
            raise RuntimeError("boom")
    assert server.closed


@pytest.mark.parametrize("bad", ["0.0.0.0", "8.8.8.8", "::", "::1", "example.com", ""])
def test_public_or_wildcard_bind_refused(cia: Path, bad: str) -> None:
    with pytest.raises(ServeError):
        OneShotServer(cia, bad, HOST, 5)


def test_public_console_ip_refused(cia: Path) -> None:
    with pytest.raises(ServeError):
        OneShotServer(cia, HOST, "8.8.8.8", 5)


@pytest.mark.parametrize("name", ["", "a/b"])
def test_bad_basename_refused(cia: Path, name: str) -> None:
    with pytest.raises(ServeError):
        OneShotServer(cia, HOST, HOST, 5, basename=name)


def test_bind_host_for_loopback() -> None:
    assert bind_host_for("127.0.0.1") == "127.0.0.1"


def test_bind_host_for_public_refused() -> None:
    with pytest.raises(ServeError):
        bind_host_for("8.8.8.8")
    with pytest.raises(ServeError):
        bind_host_for("not an ip")


def test_copy_for_serving_hashes_and_deletes(cia: Path, tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    copy, digest = copy_for_serving(cia, run)
    assert digest == hashlib.sha1(PAYLOAD).hexdigest() and copy.read_bytes() == PAYLOAD
    delete_copy(copy)
    assert not copy.exists()
    delete_copy(copy)  # idempotent


def test_copy_for_serving_refuses_symlink_and_dir(cia: Path, tmp_path: Path) -> None:
    link = tmp_path / "l.cia"
    os.symlink(cia, link)
    with pytest.raises(ServeError):
        copy_for_serving(link, tmp_path)
    with pytest.raises(ServeError):
        copy_for_serving(tmp_path, tmp_path)


# ---- pre-review fixes (A1, A2, A3, A6, A7, A10) -------------------------------------------------------------------


async def _raw_get(server: OneShotServer, extra: str = ""):  # type: ignore[no-untyped-def]
    parts = urlsplit(server.url)
    reader, writer = await asyncio.open_connection(HOST, parts.port)
    return reader, writer, f"GET {parts.path} HTTP/1.1\r\nHost: x\r\n{extra}\r\n".encode()


async def _drain_and_close(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
    data = await asyncio.wait_for(reader.read(-1), 5)
    writer.close()
    return data


async def test_a1_two_preopened_connections_only_one_is_served(cia: Path) -> None:
    async with make(cia) as server:
        r1, w1, req = await _raw_get(server)
        r2, w2, _ = await _raw_get(server)
        w1.write(req)
        w2.write(req)
        await w1.drain()
        await w2.drain()
        got = await asyncio.gather(_drain_and_close(r1, w1), _drain_and_close(r2, w2))
        served = [g for g in got if g.startswith(b"HTTP/1.1 200")]
        assert len(served) == 1 and got.count(b"") == 1
        assert server.rejected == 1


async def test_a1_preopened_connection_after_delivery_gets_nothing(cia: Path) -> None:
    async with make(cia) as server:
        r2, w2, req = await _raw_get(server)  # opened before the delivery
        await get(server)
        delivery = await server.wait_done(5)
        assert delivery.complete
        w2.write(req)
        await w2.drain()
        assert await _drain_and_close(r2, w2) == b""
        assert (await server.wait_done(0.1)) == delivery  # not overwritten by a second send


async def test_a2_small_file_abort_is_not_complete(cia: Path) -> None:
    import socket
    import struct

    async with make(cia) as server:
        parts = urlsplit(server.url)
        loop = asyncio.get_running_loop()
        sock = socket.socket()
        sock.setblocking(False)
        await loop.sock_connect(sock, (HOST, parts.port))
        await loop.sock_sendall(sock, f"GET {parts.path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await loop.sock_recv(sock, 1000)  # the rest of the 100 KB file sits unread in the kernel
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close -> RST
        sock.close()
        delivery = await server.wait_done(5)
        assert delivery.complete is False and delivery.sha1 is None


async def test_a2_client_that_never_closes_is_not_complete(cia: Path) -> None:
    async with make(cia, close_wait_s=0.3) as server:
        reader, writer, req = await _raw_get(server)
        writer.write(req)
        await writer.drain()
        await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(len(PAYLOAD))
        delivery = await server.wait_done(5)  # we hold the connection open: no orderly close
        assert delivery.complete is False and delivery.sha1 is None
        assert delivery.bytes_sent == len(PAYLOAD)
        writer.close()


async def test_a2_orderly_close_after_full_read_is_complete(cia: Path) -> None:
    async with make(cia) as server:
        head, body = await get(server)
        delivery = await server.wait_done(5)
        assert body == PAYLOAD and delivery.complete and delivery.sha1 == hashlib.sha1(PAYLOAD).hexdigest()


async def test_a3_bound_mid_transfer_aborts_and_reports_real_bytes(tmp_path: Path) -> None:
    big = tmp_path / "big.cia"
    big.write_bytes(os.urandom(32 << 20))
    server = make(big, bound_s=0.4)
    async with server:
        reader, writer, req = await _raw_get(server)
        writer.write(req)
        await writer.drain()
        await reader.read(10)  # then stop reading: the sender stalls on a full buffer
        delivery = await server.wait_done(5)
        assert delivery.complete is False and delivery.sha1 is None
        assert 0 < delivery.bytes_sent < 32 << 20
        assert server._tasks == set() and server._writers == set()
        writer.close()


async def test_a3_exit_mid_transfer_leaves_no_task(tmp_path: Path) -> None:
    big = tmp_path / "big.cia"
    big.write_bytes(os.urandom(32 << 20))
    server = make(big)
    async with server:
        reader, writer, req = await _raw_get(server)
        writer.write(req)
        await writer.drain()
        await reader.read(10)
        await asyncio.sleep(0.1)
    assert server._tasks == set() and server._writers == set()
    assert (await server.wait_done(0.1)).complete is False
    writer.close()


@pytest.mark.parametrize("bad", [ip("169", "254", "1", "1"), ip("192", "0", "2", "5"), ip("198", "18", "0", "1"), ip("240", "0", "0", "1"), ip("0", "1", "2", "3"), ip("172", "32", "0", "1")])
def test_a6_only_rfc1918_and_loopback(cia: Path, bad: str) -> None:
    with pytest.raises(ServeError):
        OneShotServer(cia, bad, HOST, 5)
    with pytest.raises(ServeError):
        OneShotServer(cia, HOST, bad, 5)


@pytest.mark.parametrize("ok", [ip("10", "1", "2", "3"), ip("172", "16", "0", "1"), ip("172", "31", "255", "1"), ip("192", "168", "1", "1"), ip("127", "0", "0", "2")])
def test_a6_allowed_ranges(cia: Path, ok: str) -> None:
    OneShotServer(cia, ok, ok, 5)


def test_a7_copy_size_cap_and_no_partial(cia: Path, tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(ServeError, match="larger"):
        copy_for_serving(cia, run, max_bytes=1000)
    assert list(run.iterdir()) == []


def test_a7_copy_sha_mismatch_removes_copy(cia: Path, tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(ServeError, match="changed"):
        copy_for_serving(cia, run, expected_sha1="0" * 40)
    assert list(run.iterdir()) == []
    copy, _ = copy_for_serving(cia, run, expected_sha1=hashlib.sha1(PAYLOAD).hexdigest())
    assert copy.exists()


@pytest.mark.parametrize("name", ["a/b", "..", "", "x\0y", "a\\b"])
def test_a7_copy_name_checked(cia: Path, tmp_path: Path, name: str) -> None:
    with pytest.raises(ServeError):
        copy_for_serving(cia, tmp_path, name)


async def test_a10_if_range_and_absolute_uri_closed(cia: Path) -> None:
    async with make(cia) as server:
        head, _ = await get(server, headers={"If-Range": "x"})
        assert head == b""
        parts = urlsplit(server.url)
        head, _ = await get(server, path=f"http://{HOST}:{parts.port}{parts.path}")
        assert head == b""
        assert server.rejected == 2 and not server.closed
