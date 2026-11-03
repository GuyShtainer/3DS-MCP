"""Lane F: the single vFile client and rule 7 (parent PLAN rule 7), against the socket-level fake."""

from __future__ import annotations

import pytest

from tests.fakes.files import FakeVFileStub
from threeds_mcp.files.meter import TooLarge
from threeds_mcp.files.vfile import StatResult, VFileClient, VFileError

PATH = "sdmc:/3ds-mcp/testapp/boot.txt"


@pytest.fixture
def stub():
    s = FakeVFileStub({PATH: b"hello"})
    yield s
    s.close()


def client_for(stub, **kwargs) -> VFileClient:
    return VFileClient("127.0.0.1", connect=stub.connect, pause_s=0.0, **kwargs)


def no_meter(count: int) -> None:
    return None


def test_read_stats_before_it_opens_and_never_fails_an_open(stub):
    client = client_for(stub)
    assert client.read_file(PATH, no_meter) == b"hello"
    assert [line.split(":")[1] for line in stub.log[:2]] == ["fstat", "open"]
    assert stub.violations == []


def test_a_missing_file_is_found_missing_by_stat_and_no_open_is_sent(stub):
    client = client_for(stub)
    with pytest.raises(VFileError) as caught:
        client.read_file("sdmc:/3ds-mcp/testapp/nope.txt", no_meter)
    assert caught.value.errno == 2
    assert stub.opens() == [] and stub.violations == []


def test_a_directory_cannot_be_told_by_stat_so_the_opens_errno_stops_it(stub):
    # Luma's stat body is the same for a folder and a file (tio.c) and there is no EISDIR: the open fails with a plain errno
    # (a leaked handle on hardware, flagged by the fake). The service refuses folders before sending (Policy.open_refusal).
    client = client_for(stub)
    with pytest.raises(VFileError) as caught:
        client.read_file("sdmc:/3ds-mcp/testapp", no_meter)
    assert (caught.value.op, caught.value.errno) == ("open", 2)
    assert any("open of a directory" in v for v in stub.violations)


def test_stat_is_existence_only_over_luma_s_byte_exact_reply(stub):
    client = client_for(stub)
    assert client.stat(PATH) == StatResult(True) and client.stat("sdmc:/3ds-mcp/testapp") == StatResult(True)
    assert client.stat("sdmc:/3ds-mcp/testapp/nope.txt") == StatResult(False)
    assert client.stat_many([PATH, "sdmc:/3ds-mcp/testapp/nope.txt"]) == [StatResult(True), StatResult(False)]
    assert stub.violations == []


@pytest.mark.parametrize("size", [0, 1, 2, 3, 5, 511, 512, 513, 4095, 4096, 4097, 70_000])
def test_file_size_is_learned_by_a_one_byte_read_probe_in_one_open(stub, size):
    stub.files[PATH] = b"q" * size
    client = client_for(stub)
    assert client.file_size(PATH, no_meter, limit=1 << 20) == size
    assert len(stub.opens()) == 1 and stub.violations == []
    assert len([line for line in stub.log if line.startswith("vFile:pread")]) <= 2 * (size.bit_length() + 1)


def test_file_size_stops_with_too_large_when_a_byte_lies_at_the_limit(stub):
    stub.files[PATH] = b"q" * 1000
    client = client_for(stub)
    assert client.file_size(PATH, no_meter, limit=1000) == 1000  # exactly the limit is allowed
    with pytest.raises(TooLarge):
        client.file_size(PATH, no_meter, limit=999)


def test_create_needs_an_existing_parent_and_never_opens_otherwise(stub):
    client = client_for(stub)
    with pytest.raises(VFileError):
        client.write_file("sdmc:/3ds-mcp/missing-dir/x.bin", b"x", no_meter)
    assert stub.opens() == [] and stub.violations == []
    client.write_file("sdmc:/3ds-mcp/testapp/new.bin", b"abc", no_meter)
    assert stub.files["sdmc:/3ds-mcp/testapp/new.bin"] == b"abc" and stub.violations == []


def test_reconnects_before_the_31st_open_so_the_stub_never_sees_more_than_30(stub):
    client = client_for(stub, max_opens=30)
    for _ in range(95):
        assert client.read_file(PATH, no_meter) == b"hello"
    assert stub.max_opens_seen <= 30 and stub.connections >= 4
    assert stub.violations == []


def test_the_open_limit_comes_from_the_argument(stub):
    client = client_for(stub, max_opens=5)
    for _ in range(12):
        client.read_file(PATH, no_meter)
    assert stub.max_opens_seen <= 5


def test_emfile_reconnects_logs_a_bug_and_retries_once(stub):
    bugs: list[str] = []
    client = client_for(stub, on_bug=bugs.append)
    client.read_file(PATH, no_meter)
    stub.emfile_next_opens = 1
    assert client.read_file(PATH, no_meter) == b"hello"
    assert len(bugs) == 1 and "EMFILE" in bugs[0] and PATH in bugs[0]
    assert stub.connections == 2


def test_a_second_emfile_is_not_hidden(stub):
    client = client_for(stub)
    stub.emfile_next_opens = 2
    with pytest.raises(VFileError) as caught:
        client.read_file(PATH, no_meter)
    assert caught.value.errno == 24


def test_unlink_stats_first_and_a_missing_file_is_not_unlinked(stub):
    client = client_for(stub)
    client.unlink(PATH)
    assert stub.unlinked == [PATH] and stub.violations == []
    with pytest.raises(VFileError):
        client.unlink(PATH)
    assert stub.unlinked == [PATH]


def test_binary_data_with_framing_bytes_round_trips(stub):
    data = bytes(range(256)) * 3 + b"#$}*" * 50 + b"\x01"  # a final #$*} byte cannot be read back (net.c:64), so end on a plain one
    client = client_for(stub)
    client.write_file("sdmc:/3ds-mcp/testapp/bin.dat", data, no_meter)
    assert client.read_file("sdmc:/3ds-mcp/testapp/bin.dat", no_meter) == data


def test_truncating_write_flags_and_pieces(stub):
    client = client_for(stub)
    opened = []
    client.write_file(PATH, b"x" * 1300, no_meter, lambda: opened.append(1))
    assert opened == [1] and stub.files[PATH] == b"x" * 1300
