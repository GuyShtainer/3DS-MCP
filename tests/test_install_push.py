"""Lane A: the FBI push against the fake listener (loopback only)."""

from __future__ import annotations

import socket
import struct

import pytest

from tests.fakes.fbi_net import HOST, FbiListener
from threeds_mcp.install.push import NoListener, NotFbi, PushConnection, frame

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.7:8080/tokentokentokentoken/app.cia"


def test_frame_is_u32_be_length_url_newline() -> None:
    raw = frame(URL)
    assert raw[:4] == struct.pack(">I", len(URL) + 1)
    assert raw[4:] == URL.encode() + b"\n"


@pytest.mark.parametrize("bad", ["", "a\nb", "a\rb", "x" * 9000])
def test_frame_rejects_bad_urls(bad: str) -> None:
    with pytest.raises(ValueError):
        frame(bad)


async def test_push_and_ack() -> None:
    async with FbiListener(ack_delay_s=0.0) as fbi:
        conn = await PushConnection.open(HOST, 100, port=fbi.port)
        await conn.send(URL)
        result = await conn.ack(3)
        await conn.close()
        assert result.kind == "ack" and result.data == b"\x00"
        assert fbi.urls == [URL]
        assert fbi.frames[0] == frame(URL)


async def test_banner_means_not_fbi() -> None:
    async with FbiListener(banner=b"220 ftpd ready\r\n") as fbi:
        with pytest.raises(NotFbi) as exc:
            await PushConnection.open(HOST, 500, port=fbi.port)
        assert exc.value.first.startswith(b"220")
        assert fbi.urls == []  # nothing was pushed


async def test_any_byte_means_not_fbi() -> None:
    async with FbiListener(banner=b"\x00") as fbi:
        with pytest.raises(NotFbi):
            await PushConnection.open(HOST, 500, port=fbi.port)


def test_refused_connect_is_no_listener() -> None:
    import asyncio

    with socket.socket() as s:
        s.bind((HOST, 0))
        port = s.getsockname()[1]
    with pytest.raises(NoListener):
        asyncio.run(PushConnection.open(HOST, 50, port=port))


async def test_early_ack_none_before_ack_and_set_after() -> None:
    async with FbiListener(ack_delay_s=0.4) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        assert conn.early_ack() is None
        late = await conn.ack(3)
        assert late.kind == "ack"
        assert conn.early_ack() is not None and conn.early_ack().kind == "ack"  # type: ignore[union-attr]
        await conn.close()


async def test_early_ack_sees_an_immediate_ack() -> None:
    async with FbiListener(ack_delay_s=0.0) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        import asyncio

        await asyncio.sleep(0.2)
        early = conn.early_ack()
        assert early is not None and early.kind == "ack"
        await conn.close()


async def test_late_ack_waits_through_timeouts() -> None:
    async with FbiListener(ack_delay_s=0.5) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        first = await conn.ack(0.1)
        assert first.kind == "timeout" and first.data == b""
        second = await conn.ack(3)  # the connection survived the timeout
        assert second.kind == "ack"
        await conn.close()


async def test_no_ack_times_out() -> None:
    async with FbiListener(ack_delay_s=None) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        assert (await conn.ack(0.2)).kind == "timeout"
        assert conn.early_ack() is None
        await conn.close()


async def test_dropped_connection_is_closed_not_ack() -> None:
    async with FbiListener(drop_after_frame=True) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        result = await conn.ack(3)
        assert result.kind == "closed" and result.data == b""
        await conn.close()


async def test_ack_before_send_is_an_error() -> None:
    from threeds_mcp.install.push import PushError

    async with FbiListener() as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        with pytest.raises(PushError):
            await conn.ack(0.1)
        await conn.close()


async def test_close_is_idempotent_and_cancels_reader() -> None:
    async with FbiListener(ack_delay_s=None) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        await conn.close()
        await conn.close()


async def test_ack_byte_is_the_only_proof_not_content() -> None:
    # FBI's ack is a single zero byte for success, failure and No alike (remoteinstall.c l.106): any byte counts.
    async with FbiListener(ack_byte=b"\x01") as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        result = await conn.ack(3)
        assert result.kind == "ack" and result.data == b"\x01"
        await conn.close()


async def test_push_then_fetch_through_one_shot_server(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The fake FBI fetches the pushed URL; the server delivers; the ack follows (the whole §4.2 network path)."""
    from threeds_mcp.install.serve import OneShotServer

    cia = tmp_path / "a.cia"
    cia.write_bytes(b"Z" * 50000)
    async with OneShotServer(cia, HOST, HOST, 30) as server:
        async with FbiListener(fetch="GET", fetch_delay_s=0.1, ack_delay_s=0.2) as fbi:
            conn = await PushConnection.open(HOST, 50, port=fbi.port)
            await conn.send(server.url)
            assert await server.wait_get(5)
            delivery = await server.wait_done(5)
            assert delivery.complete
            assert (await conn.ack(5)).kind == "ack"
            assert fbi.fetch_body == b"Z" * 50000
            await conn.close()


async def test_fetch_with_head_is_not_a_delivery(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from threeds_mcp.install.serve import OneShotServer

    cia = tmp_path / "a.cia"
    cia.write_bytes(b"Z" * 100)
    async with OneShotServer(cia, HOST, HOST, 30) as server:
        async with FbiListener(fetch="HEAD", ack_delay_s=0.0) as fbi:
            conn = await PushConnection.open(HOST, 50, port=fbi.port)
            await conn.send(server.url)
            assert await server.wait_get(0.5) is False
            assert server.rejected == 1
            await conn.close()


async def test_a8_second_send_refused() -> None:
    from threeds_mcp.install.push import PushError

    async with FbiListener(ack_delay_s=None) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        with pytest.raises(PushError):
            await conn.send(URL)
        await conn.close()


async def test_a9_early_result_can_be_closed_not_ack() -> None:
    import asyncio

    async with FbiListener(drop_after_frame=True) as fbi:
        conn = await PushConnection.open(HOST, 50, port=fbi.port)
        await conn.send(URL)
        await asyncio.sleep(0.3)
        early = conn.early_ack()
        assert early is not None and early.kind == "closed"
        await conn.close()
