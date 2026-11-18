"""tools/rosalina_probe.py: the log parser, the tables, and the log fetch against a local fake server."""

from __future__ import annotations

import importlib.util
import socketserver
import sys
import threading
from pathlib import Path

TOOL = Path(__file__).resolve().parents[2] / "tools" / "rosalina_probe.py"
_spec = importlib.util.spec_from_file_location("rosalina_probe", TOOL)
assert _spec is not None and _spec.loader is not None
probe = importlib.util.module_from_spec(_spec)
sys.modules["rosalina_probe"] = probe
_spec.loader.exec_module(probe)

SAMPLE = """H0-6 probe mem start
H0-6 mem when=start net=0 APP free=100 used=5 size=105 SYS free=40 used=10 size=50 BASE free=7 used=3 size=10
H0-6 mem when=after_socket_block net=1 APP free=100 used=5 size=105 SYS free=36 used=14 size=50 BASE free=7 used=3 size=10
H0-9 net send4MB bytes=4194304 ms=2000 kBps=2048 rc=0
H0-8b services step=am-cancel status=ok pending_before=0 pending_after=0
junk line without a row
"""


def test_parse_keeps_regions_apart_and_skips_junk() -> None:
    records = probe.parse_log(SAMPLE)
    assert [r.row for r in records] == ["H0-6", "H0-6", "H0-6", "H0-9", "H0-8b"]
    assert records[1].fields["sys.free"] == "40" and records[1].fields["app.free"] == "100"
    assert records[2].fields["net"] == "1"


def test_one_table_per_row_in_row_order() -> None:
    text = probe.render_tables(probe.parse_log(SAMPLE))
    headings = [line for line in text.splitlines() if line.startswith("==")]
    assert headings == ["== H0-6", "== H0-8b", "== H0-9"]
    assert "kBps" in text and "sys.free" in text


class _LogHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        if self.request.recv(1) == b"L":
            self.request.sendall(SAMPLE.encode())


def test_fetch_log_reads_to_end_of_stream() -> None:
    with socketserver.TCPServer(("127.0.0.1", 0), _LogHandler) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        text = probe.fetch_log("127.0.0.1", server.server_address[1])
    assert text == SAMPLE


def test_pattern_has_the_requested_length() -> None:
    assert len(probe.pattern(100000)) == 100000
    assert probe.pattern(10)[:3] == bytes([3, 10, 17])


def test_file_reply_is_parsed_from_the_f_connection() -> None:
    digest = "ab" * 32
    assert probe.parse_file_reply(f"sha256={digest} bytes=16777216\n") == (digest, 16777216)
    assert probe.parse_file_reply("sha256= bytes=0 error=open_failed\n") == ("", 0)
    assert probe.parse_file_reply("") == ("", 0)


def test_run_file_compares_the_hash_the_console_sends_back() -> None:
    want = probe.hashlib.sha256(probe.pattern(probe.MB16)).hexdigest()

    class Handler(socketserver.BaseRequestHandler):
        reply = f"sha256={want} bytes={probe.MB16}\n"

        def handle(self) -> None:
            assert self.request.recv(1) == b"F"
            got = 0
            while got < probe.MB16:
                got += len(self.request.recv(1 << 20))
            self.request.recv(1)  # the Mac's shutdown(SHUT_WR)
            self.request.sendall(self.reply.encode())

    for reply, verdict in ((Handler.reply, "EQUAL"), (f"sha256={'0' * 64} bytes={probe.MB16}\n", "DIFFERENT")):
        Handler.reply = reply
        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.handle_request, daemon=True).start()
            assert verdict in probe.run_file("127.0.0.1", server.server_address[1])


def test_truncated_log_is_noticed_and_skipped_by_the_parser() -> None:
    text = "truncated=1\n" + SAMPLE
    assert probe.log_is_truncated(text) and not probe.log_is_truncated(SAMPLE)
    assert [r.row for r in probe.parse_log(text)] == ["H0-6", "H0-6", "H0-6", "H0-9", "H0-8b"]


def test_net_runs_the_tests_that_may_block_last_and_includes_line_1() -> None:
    assert probe.NET_ORDER[:3] == ("send", "recv", "file")
    assert set(probe.NET_ORDER) >= {"stall1", "stall2", "stall3", "unguarded"}
    assert probe.NET_ORDER[-3:] == ("stall3", "unguarded", "stall1")
    assert probe.FILE_TIMEOUT_S >= 180.0
