"""P0.5 vFile (sitting 1 row 3): port 4002, nothing attached.

RTT of 200 ``exists``; a stat-only sharing check on edges.csv while the app holds it open; on a FRESH
connection with the probe-only ``max_opens`` override, 32 opens of boot.txt then the 33rd (EMFILE
expected); reconnect and open again; pipelined stats (5 per write) checked against sequential answers;
``exists`` on sdmc:/3ds-mcp/, then a generated 256 KB probe.bin written (O_TRUNC), read back in 4 KB and
64 KB reads, SHA-1 compared, unlinked.  Every open follows a successful stat (rule 7).
"""
from __future__ import annotations

import hashlib
import random
import statistics

from probe.rsp import ERRNO_EMFILE, VFileError
from probe.scripts import _common as c

RTT_SAMPLES = 200
FILE_BYTES = 256 * 1024
WRITE_CHUNK = 512
BOOT = f"{c.TEST_APP_DIR}/boot.txt"
EDGES = f"{c.TEST_APP_DIR}/edges.csv"
PROBE_BIN = "sdmc:/3ds-mcp/probe.bin"


def timed(clock, fn):
    t0 = clock.mono()
    value = fn()
    return value, (clock.mono() - t0) * 1000.0


def run(probe: c.Probe) -> None:
    clock = probe.deps.clock
    client = probe.vfile_client()
    vfile = client.vfile
    rtts = [timed(clock, lambda: vfile.exists("sdmc:/3ds-mcp"))[1] for _ in range(RTT_SAMPLES)]
    ordered = sorted(rtts)
    probe.note("rtt_ms", {"n": len(rtts), "median": statistics.median(rtts), "p95": ordered[int(0.95 * len(rtts))],
                          "max": ordered[-1]})
    probe.attended("Make sure the test app is running (it holds edges.csv open), then continue.")
    try:
        probe.note("exists_edges_while_app_holds_open", vfile.exists(EDGES))
    except VFileError as error:
        probe.note("exists_edges_while_app_holds_open", f"error errno {error.errno}")
    probe.attended("Close the test app so boot.txt is complete, then continue.")

    # One client per port: Luma answers a port that is already in use with a closed connection, so the
    # first client is closed before the fresh one opens and reopened after it is closed.
    probe.release(client)
    fresh = probe.vfile_client()  # fresh connection: the override is refused on any other
    fresh.vfile.exists(BOOT)
    fresh.vfile.set_probe_max_opens(100)
    opened = 0
    for _ in range(32):
        fresh.vfile.close(fresh.vfile.open(BOOT))
        opened += 1
    try:
        fresh.vfile.open(BOOT)
        probe.note("open_33", "unexpectedly succeeded")
    except VFileError as error:
        probe.note("open_33", {"errno": error.errno, "is_emfile": error.errno == ERRNO_EMFILE})
    probe.note("opens_before_failure", opened)
    fresh.reconnect()
    fresh.vfile.close(fresh.vfile.open(BOOT))
    probe.note("open_after_reconnect", "ok")
    probe.release(fresh)
    client = probe.vfile_client()

    paths = [BOOT, "sdmc:/3ds-mcp/absent-a", "sdmc:/3ds-mcp", "sdmc:/3ds-mcp/absent-b", EDGES]
    sequential = [client.vfile.exists(p) for p in paths]
    piped = client.vfile.exists_many(paths, per_write=5)
    probe.note("pipelined_stats", {"in_order_and_equal": piped == sequential, "answers": piped})

    probe.note("exists_3ds_mcp_dir", client.vfile.exists("sdmc:/3ds-mcp/"))
    blob = random.Random(1).randbytes(FILE_BYTES)
    _, write_ms = timed(clock, lambda: client.vfile.write_file(PROBE_BIN, blob, chunk=WRITE_CHUNK))
    reads = {}
    for label, chunk in (("4k", 4096), ("64k", 65536)):
        back, ms = timed(clock, lambda chunk=chunk: client.vfile.read_file(PROBE_BIN, chunk=chunk))
        reads[label] = {"ms": ms, "bytes": len(back), "sha1_match": hashlib.sha1(back).digest() == hashlib.sha1(blob).digest(),
                        "kb_per_s": len(back) / 1024 / max(ms / 1000, 1e-9)}
    probe.note("file_roundtrip", {"write_ms": write_ms, "write_kb_per_s": FILE_BYTES / 1024 / max(write_ms / 1000, 1e-9),
                                  "reads": reads})
    client.vfile.unlink(PROBE_BIN, owned={PROBE_BIN})


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p05_vfile", run, argv, deps, __doc__.splitlines()[0])


if __name__ == "__main__":
    raise SystemExit(main())
