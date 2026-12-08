"""S1 (item mcp-337): ``ShotResult.payload_sha256`` is the SHA-256 of the DATA bytes as received, set before any decode."""

import hashlib
import struct

from threeds_mcp.link import client, frames


def test_shot_result_carries_the_hash_of_the_received_payload():
    body = bytes(range(12))
    link = client.LinkClient.__new__(client.LinkClient)
    header = frames.ImageHeader(0, 1, 2, 2, 6, 0, 12, 0)
    end = frames.Frame(frames.T_END, 0, 0, struct.pack("<Q", 12))
    result = link._finish([header], body, False, 0.0, end=end)
    assert result.payload_sha256 == hashlib.sha256(body).hexdigest()
    other = link._finish([header], bytes(reversed(body)), False, 0.0, end=end)
    assert other.payload_sha256 != result.payload_sha256


def test_the_body_is_hashed_once_per_shot(monkeypatch):
    """NN6: the END check and the payload field share one SHA-256 pass."""
    body = bytes(range(12))
    body_digest = hashlib.sha256(body).digest()
    link = client.LinkClient.__new__(client.LinkClient)
    header = frames.ImageHeader(0, 1, 2, 2, 6, 0, 12, 0)
    end = frames.Frame(frames.T_END, 0, frames.END_FLAG_HASH, struct.pack("<Q", 12) + body_digest)
    calls = []
    real = hashlib.sha256
    monkeypatch.setattr(client.hashlib, "sha256", lambda data=b"": calls.append(len(data)) or real(data))
    result = link._finish([header], body, True, 0.0, end=end)
    assert result.authenticated and result.payload_sha256 == real(body).hexdigest()
    assert calls == [12]
