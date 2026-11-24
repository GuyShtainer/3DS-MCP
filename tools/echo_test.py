#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Mac driver for the input echo test (sitting rows H1b-10 and H2-1; docs/rosalina-mcp/H2-GAPS.md section 1).

  echo_test.py run [--load shots|get] [--path P] [--presses N] [--seed S] [--out DIR]
        Presses X through the guard (the test app's inert key) in four phases: one warm-up, N with no load, N or more while an
        8 MB link download runs, N with no load. The landing time of each press comes from the test app's edges.csv (read over the
        debugger's file service, which must be on). Prints the load's added latency against the 20 ms line and writes echo.csv and
        echo-summary.json to --out (default out/echo/<UTC stamp>). Binding: it prints a 4-letter code to enter in the guard window.
        --load shots (default): 16 raw both-screen shots back to back on one control connection (8.29 MB; SHOT is control-role only).
        --load get --path P: two 4 MiB file reads of P per round (an 8 MB file; needs the file layer, so only after H2-6 and mcp-321).
  echo_test.py disarm
        Stops the input and the debugger the link started (the neutral step first), and prints STATUS bytes 110 and 111 around it.

Result kinds: OK (exit 0), FAILED (1), REFUSED (2, nothing was sent), UNKNOWN (3, the server is latched). The host and the key come from
the project's own config readers and are never printed. Run with the project's venv."""

from __future__ import annotations

import argparse
import csv
import json
import random
import secrets
import string
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

import anyio

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from threeds_mcp.files.vfile import VFileClient, VFileError  # noqa: E402
from threeds_mcp.input import echo  # noqa: E402
from threeds_mcp.link import client as link_client  # noqa: E402
from threeds_mcp.link import frames  # noqa: E402
from threeds_mcp.link.armctl import after_disarm, release_link_armed_bits  # noqa: E402
from threeds_mcp.link.client import CAP_RAW_SHOT, Link, ResultKind  # noqa: E402
from threeds_mcp.link.fsops import FsOps  # noqa: E402
from threeds_mcp.server import latchfiles  # noqa: E402

SHOTS_PER_ROUND = 16
GET_PIECE = 4 * 1024 * 1024
GET_MIN_SIZE = 8 * 1024 * 1024
BIND_WAIT_S = 60.0
PROG = "3ds-mcp echo-test"


def _monotonic_ms() -> float:
    return time.monotonic() * 1000.0


# ---------------------------------------------------------------- the real edges reader and loads
def read_edges_sync(host: str) -> bytes:
    """The whole of edges.csv through the debugger's file service. Raises ``EdgesUnavailable``."""
    client = VFileClient(host, timeout=3.0)
    try:
        fd = client.open(echo.EDGES_PATH)
        try:
            data, offset = bytearray(), 0
            while True:
                piece = client.pread(fd, 4096, offset)
                if not piece:
                    return bytes(data)
                data += piece
                offset += len(piece)
        finally:
            client.close_fd(fd)
    except VFileError as exc:
        raise echo.EdgesUnavailable("no_edges_log", "edges.csv cannot be opened: is the test app running?") from exc
    except OSError as exc:
        raise echo.EdgesUnavailable("debugger_off", "the debugger's file service does not answer: start the debugger from the menu") from exc
    except Exception as exc:  # noqa: BLE001 - any other failure of the debugger stub reads as no usable log
        raise echo.EdgesUnavailable("no_edges_log", f"edges.csv cannot be read ({type(exc).__name__})") from exc
    finally:
        client.close()


def shots_load(connect: Callable[[], Any], clock: Callable[[], float], connect_control: Callable[[], Any]) -> echo.ThreadLoad:
    """16 raw both-screen shots on one connection per round; the precheck reads HELLO and STATUS on a control connection."""

    def one_round() -> int:
        total = 0
        with connect() as lk:
            for _ in range(SHOTS_PER_ROUND):
                total += lk.shot(frames.SCREEN_TOP | frames.SCREEN_BOTTOM).total_bytes
        return total

    def precheck() -> str | None:
        try:
            with connect_control() as lk:
                if not lk.hello.caps & CAP_RAW_SHOT:
                    return "the console does not offer the raw SHOT (capability bit 1)"
                lk.status_info()
        except link_client.LinkError as exc:
            return f"the console does not answer ({type(exc).__name__})"
        return None

    return echo.ThreadLoad(one_round, clock, precheck)


def get_load(fs: FsOps, path: str, clock: Callable[[], float]) -> echo.ThreadLoad:
    """Two 4 MiB reads of ``path`` per round (the file layer; one read is at most 4 MiB)."""

    def one_round() -> int:
        total = 0
        for offset in (0, GET_PIECE):
            done = fs.read_range(path, offset, GET_PIECE)
            if done.kind is not ResultKind.OK:
                raise RuntimeError(done.code)
            total += len(done.value)  # type: ignore[arg-type]
        return total

    def precheck() -> str | None:
        found = fs.stat(path)
        if found.kind is not ResultKind.OK:
            return f"FS_STAT of the load file said {found.code}"
        if found.value.size < GET_MIN_SIZE:  # type: ignore[union-attr]
            return f"the load file is {found.value.size} bytes; it must be at least {GET_MIN_SIZE}"  # type: ignore[union-attr]
        probe = fs.read_range(path, 0, 4096)
        return None if probe.kind is ResultKind.OK else f"a test read of the load file said {probe.code}"

    return echo.ThreadLoad(one_round, clock, precheck)


# ---------------------------------------------------------------- run
def _unknown_latch(reason: str, latch_dir: Path | None, out: TextIO) -> None:
    try:
        latchfiles.write_pending(reason, latch_dir)
        print("the server is latched: clear it with c in the guard window after checking the console.", file=out)
    except OSError as exc:
        print(f"the latch record could not be written ({type(exc).__name__}); latch the server by hand.", file=out)


async def _bind(guard: Any, out: TextIO) -> echo.EchoReport | None:
    code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
    import os  # noqa: PLC0415

    if not await guard.hello(pid=os.getpid(), name=PROG, code=code):
        return echo.EchoReport(echo.REFUSED, "guard_absent", "the guard is not running: start `python -m threeds_mcp guard` first")
    print(f"bind code {code} in the guard window (press g), then grant the lease", file=out)  # shown here only, never written down
    with anyio.move_on_after(BIND_WAIT_S):
        while not (await guard.status()).bound:
            await anyio.sleep(0.2)
    if not (await guard.status()).bound:
        return echo.EchoReport(echo.REFUSED, "not_bound", "not bound in time; nothing was sent")
    return None


def write_outputs(report: echo.EchoReport, out_dir: Path, seed: int, load_name: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "echo.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("phase", "i", "sent_ms", "edge_ms", "d_ms", "resid_ms"))
        for row in [*report.rows, *report.dropped]:
            phase = row.phase if row not in report.dropped else "Lx"
            writer.writerow((phase, row.i, f"{row.sent_ms:.1f}", f"{row.edge_ms:.0f}", f"{row.d_ms:.1f}", "" if row.resid_ms != row.resid_ms else f"{row.resid_ms:.2f}"))
    summary = {"kind": report.kind, "code": report.code, "message": report.message, "added_ms": report.added_ms, "drift_ppm": report.drift_ppm, "step_ms": report.step_ms,
               "phases": report.stats, "seed": seed, "load": {"form": load_name, **report.load, "shots_per_round": SHOTS_PER_ROUND if load_name == "shots" else None,
               "bytes_per_round": (report.load["bytes"] // report.load["rounds"]) if report.load.get("rounds") else 0}, "dropped_from_L": len(report.dropped)}  # fmt: skip
    (out_dir / "echo-summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")


def _print_report(report: echo.EchoReport, out: TextIO) -> None:
    print(f"{report.kind}{' ' + report.code if report.code else ''}: {report.message}", file=out)
    for name, st in report.stats.items():
        print(f"  {name}: n={st['n']:.0f} median={st['median_ms']:.1f} ms p90={st['p90_ms']:.1f} ms (residual from the baseline)", file=out)
    if report.added_ms is not None:
        print(f"  added_ms={report.added_ms:.1f} step_ms={report.step_ms:.1f} drift_ppm={report.drift_ppm:.0f} load rounds={report.load.get('rounds')} "
              f"bytes={report.load.get('bytes')} bytes/round={report.load.get('bytes', 0) // max(report.load.get('rounds') or 1, 1)} seconds={report.load.get('seconds', 0.0):.1f}", file=out)  # fmt: skip


async def _run(args: argparse.Namespace, guard: Any | None, read_edges: Callable[[], Any] | None, clock: Callable[[], float],
               sleep: Callable[[float], Any], latch_dir: Path | None, out: TextIO) -> int:  # fmt: skip
    from threeds_mcp.server.asyncguard import AsyncGuard  # noqa: PLC0415

    target = link_client.default_link_target()
    if target is None:
        print("REFUSED not_paired: no link key is stored; pair the console first", file=out)
        return echo.EXIT_CODES[echo.REFUSED]
    if args.load == "get" and not args.path:
        print("REFUSED bad_argument: --load get needs --path", file=out)
        return echo.EXIT_CODES[echo.REFUSED]
    own_guard = guard is None
    guard = guard or AsyncGuard()
    try:
        early = await _bind(guard, out) if own_guard else None
        if early is None:
            # SHOT is a control-role command (PROTOCOL 4: a bulk connection answers UNSUPPORTED), so the shots load uses control too
            connect = lambda: link_client.LinkClient(target.host, target.port, target.key, role=frames.ROLE_CONTROL)  # noqa: E731
            load = shots_load(connect, clock, connect) if args.load == "shots" else get_load(FsOps(Link(target)), args.path, clock)

            def input_state() -> int | None:
                lk = Link(target)
                try:
                    done = lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())
                finally:
                    lk.close()
                return done.value.input_arm if done.kind is ResultKind.OK else None  # type: ignore[union-attr]

            async def reader() -> bytes:
                return await anyio.to_thread.run_sync(read_edges_sync, target.host)

            report = await echo.run_echo(
                guard, read_edges or reader, load, rng=random.Random(args.seed), input_state=input_state,
                latched=lambda: latchfiles.read_latch(latch_dir), on_unknown=lambda reason: _unknown_latch(reason, latch_dir, out),
                presses=args.presses, clock=clock, sleep=sleep,
            )  # fmt: skip
        else:
            report = early
    finally:
        if own_guard:
            with anyio.CancelScope(shield=True):
                await guard.aclose()
    _print_report(report, out)
    if report.rows:
        out_dir = Path(args.out) if args.out else Path("out/echo") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        write_outputs(report, out_dir, args.seed, args.load)
        print(f"wrote {out_dir}/echo.csv and echo-summary.json", file=out)
    print(f"seed {args.seed}", file=out)
    return report.exit_code


# ---------------------------------------------------------------- disarm
def _bytes_line(value: Any) -> str:
    return f"STATUS byte 110 (input) = {value.input_arm}, byte 111 (debugger) = {value.debugger_arm}"


def run_disarm(link_factory: Callable[[link_client.LinkTarget], Link] | None, latch_dir: Path | None, out: TextIO) -> int:
    target = link_client.default_link_target()
    if target is None:
        print("REFUSED not_paired: no link key is stored; pair the console first", file=out)
        return echo.EXIT_CODES[echo.REFUSED]
    if link_factory is None:
        from threeds_mcp.server.linkrun import default_link_factory  # noqa: PLC0415

        link_factory = default_link_factory
    lk = link_factory(target)
    try:
        before = lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())
        if before.kind is not ResultKind.OK:
            print(f"FAILED {before.code}: STATUS could not be read before the DISARM; nothing was stopped", file=out)
            return echo.EXIT_CODES[echo.FAILED]
        print("before: " + _bytes_line(before.value), file=out)
        settled, stopped = release_link_armed_bits(lk, 40.0, arm_carried=True)
        if settled is not None:
            settled = after_disarm(settled, stopped)  # a REFUSED re-read after a good DISARM is FAILED: input was stopped
        after = lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())
        if after.kind is ResultKind.OK:
            print("after:  " + _bytes_line(after.value), file=out)
        if settled is None:
            print("OK: " + ("input and the debugger the link started are off" if stopped else "nothing was the link's; nothing was stopped"), file=out)
            return 0
        text = f"{settled.code}: {settled.message}"
        if settled.kind is ResultKind.UNKNOWN:
            print(f"UNKNOWN {text}", file=out)
            _unknown_latch(f"echo-test disarm: {settled.code}", latch_dir, out)
            return echo.EXIT_CODES[echo.UNKNOWN]
        if settled.kind is ResultKind.REFUSED:
            print(f"REFUSED {text}", file=out)
            return echo.EXIT_CODES[echo.REFUSED]
        print(f"FAILED {settled.code} ({text})", file=out)
        return echo.EXIT_CODES[echo.FAILED]
    finally:
        lk.close()


# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="echo_test.py", description="the input echo test and its stand-alone DISARM")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="measure the latency the 8 MB load adds")
    run.add_argument("--load", choices=("shots", "get"), default="shots")
    run.add_argument("--path", default="")
    run.add_argument("--presses", type=int, default=echo.PRESSES)
    run.add_argument("--seed", type=int, default=None)
    run.add_argument("--out", default="")
    sub.add_parser("disarm", help="stop the input and the debugger the link started")
    return parser


def main(argv: list[str] | None = None, *, guard: Any | None = None, read_edges: Callable[[], Any] | None = None,
         clock: Callable[[], float] = _monotonic_ms, sleep: Callable[[float], Any] = anyio.sleep, link_factory: Any = None,
         latch_dir: Path | None = None, out: TextIO | None = None) -> int:  # fmt: skip
    out = out or sys.stdout
    args = build_parser().parse_args(argv)
    if args.cmd == "disarm":
        return run_disarm(link_factory, latch_dir, out)
    if args.presses < 5:
        print("REFUSED bad_argument: --presses must be at least 5", file=out)
        return echo.EXIT_CODES[echo.REFUSED]
    if args.seed is None:
        args.seed = secrets.randbelow(2**31)
    return anyio.run(_run, args, guard, read_edges, clock, sleep, latch_dir, out)


if __name__ == "__main__":
    sys.exit(main())
