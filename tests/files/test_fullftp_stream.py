"""Full FTP lane A, the client: streaming holds little memory (T1), a refused ``REST`` (T6, the client's half is in
``test_fullftp_get.py`` with the job that acts on it) and the silence limit of a connection with no total limit."""

from __future__ import annotations

import hashlib
import tracemalloc

from tests.fakes.ftpd_model import FtpdProcess, made_bytes
from threeds_mcp.files.ftpconn import Done, FtpConn

SIZE = 24 * 1024 * 1024


def test_t1_streaming_both_ways_holds_little_memory(tmp_path):
    source = tmp_path / "up.bin"
    source.write_bytes(made_bytes(2, SIZE))
    sent_digest = hashlib.sha256(made_bytes(2, SIZE)).hexdigest()
    down_digest = hashlib.sha256(made_bytes(1, SIZE)).hexdigest()
    with FtpdProcess({"/big.bin": (1, SIZE)}) as fake:
        opened = FtpConn.open("127.0.0.1", fake.port, login=None, total_s=None)
        assert isinstance(opened, Done), opened
        conn = opened.value
        target = tmp_path / "down.bin"
        tracemalloc.start()
        try:
            with target.open("wb") as out:
                got = conn.fetch("/big.bin", out.write, stop=lambda: False)
            with source.open("rb") as handle:
                put = conn.store_from("/up.bin", handle.read, stop=lambda: False)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        conn.close()
        assert got == Done(SIZE) and put == Done(SIZE)
        assert peak < 4 * 1024 * 1024, peak
        with target.open("rb") as handle:
            assert hashlib.file_digest(handle, "sha256").hexdigest() == down_digest
        assert fake.sha256("/up.bin") == sent_digest
