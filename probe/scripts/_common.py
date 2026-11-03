"""Shared plumbing for the probe scripts: arguments, attended steps, the stop rule, results.

Every script is ``main(argv=None, deps=None) -> int``.  ``deps`` carries everything that touches the
outside world (clock, guard, sockets, prompts) so tests inject fakes; the defaults are the real ones.
Results go to ``<run dir>/<probe>.json`` where the run dir is ``$THREEDS_MCP_STATE_DIR/runs/phase0-<stamp>``.
"""
from __future__ import annotations

import argparse
import ftplib
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from probe import _b_api, runenv, shot
from probe.clock import Clock, RealClock
from probe.rsp import RspClient

IR_PORT = 4950
VFILE_PORT = 4002
GDB_PORTS = (4000, 4001, 4002)
FTP_PORT = 5000
TEST_APP_NAME = "0MCPTEST"
TEST_APP_DIR = "sdmc:/3ds-mcp/testapp"
NEUTRAL_REPEATS = 3
CALIBRATION_FILE = "calibration.json"
P03_RESULT = "p03_gdb_clock"
RAW_HOLD_CAP_S = 10.0


class StopProbe(RuntimeError):
    """The stop rule fired: the console stopped answering, an input stuck, or the user said stop."""


def _real_connect(host: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((host, port), timeout)


def _real_udp(data: bytes, address: tuple[str, int]) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(data, address)


def _real_ftp(host: str, port: int) -> ftplib.FTP:
    ftp = ftplib.FTP()
    ftp.connect(host, port, timeout=10)
    ftp.login()
    return ftp


def _stdin_ready(timeout: float) -> bool:
    """True when a line is waiting on stdin; waits up to ``timeout`` seconds (no reader thread)."""
    try:
        return bool(select.select([sys.stdin], [], [], timeout)[0])
    except (OSError, ValueError):       # stdin is not selectable (a closed pipe, a test harness)
        time.sleep(timeout)
        return False


@dataclass
class Deps:
    """Everything a script touches outside itself; override pieces in tests."""

    clock: Clock = field(default_factory=RealClock)
    guard: object = field(default_factory=lambda: _b_api.guard)
    connect: Callable[[str, int, float], socket.socket] = _real_connect
    udp_send: Callable[[bytes, tuple[str, int]], None] = _real_udp
    ftp_factory: Callable[[str, int], ftplib.FTP] = _real_ftp
    ask: Callable[[str], str] = input
    say: Callable[[str], None] = print
    spawn: Callable | None = None
    key_ready: Callable[[float], bool] = lambda timeout: _stdin_ready(timeout)   # waits up to ``timeout`` s
    run_command: Callable[[list[str]], str] = lambda cmd: subprocess.run(
        cmd, capture_output=True, text=True, check=False, timeout=30).stdout


def base_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", help="console address (default: console.toml host)")
    parser.add_argument("--run-dir", help="run folder (default: newest recent phase0-* or a new one)")
    parser.add_argument("--elf", help="the ELF that built the installed test app (for nm symbols)")
    parser.add_argument("--nm", default="arm-none-eabi-nm", help="nm executable")
    parser.add_argument("--sym", action="append", default=[], metavar="NAME=0xADDR",
                        help="symbol address, repeatable (instead of --elf)")
    parser.add_argument("--build-id", help="build id expected in boot.txt")
    parser.add_argument("--ir-port", type=int,
                        default=int(os.environ.get("THREEDS_MCP_IR_PORT", IR_PORT)))
    parser.add_argument("--vfile-port", type=int, default=VFILE_PORT)
    parser.add_argument("--gdb-port", type=int, default=4000)
    parser.add_argument("--debug", action="store_true", help="keep the Python traceback in the result file")
    return parser


class Probe:
    """One running probe: arguments, run folder, dependencies and the results dict."""

    def __init__(self, name: str, args: argparse.Namespace, deps: Deps):
        self.name, self.args, self.deps = name, args, deps
        self.host = args.host or runenv.host_from_config()
        if not self.host:
            raise runenv.ConfigError("no console address: pass --host or set host in console.toml")
        self.run_dir = runenv.run_dir(args.run_dir)
        self.results: dict = {"probe": name, "started_utc": datetime.now(UTC).isoformat(), "steps": []}
        self.clients: list[RspClient] = []

    # ---- attended steps ------------------------------------------------------------------------
    def attended(self, text: str) -> str:
        """Print what the user must do, wait for Enter; typing ``stop`` fires the stop rule."""
        self.deps.say(f"\n>>> {text}")
        reply = self.deps.ask("    [Enter when done, 'stop' to stop] ").strip()
        self.results["steps"].append({"step": text, "reply": reply})
        if reply.lower() in {"stop", "s"}:
            raise StopProbe("the user said stop")
        return reply

    def question(self, text: str) -> str:
        """Ask for a free-text or numeric answer (recorded)."""
        reply = self.deps.ask(f"    ? {text} ").strip()
        self.results["steps"].append({"question": text, "answer": reply})
        if reply.lower() in {"stop", "s"}:
            raise StopProbe("the user said stop")
        return reply

    def yes(self, text: str) -> bool:
        return self.question(text + " [y/n]").lower().startswith("y")

    def number(self, text: str, default: float | None = None) -> float | None:
        reply = self.question(text)
        try:
            return float(reply)
        except ValueError:
            return default

    def note(self, key: str, value: object) -> None:
        self.results[key] = value

    # ---- console access -----------------------------------------------------------------------------
    def release(self, client: RspClient) -> None:
        """Close one client so its port is free for the next one."""
        client.close()
        if client in self.clients:
            self.clients.remove(client)

    def rsp(self, port: int | None = None) -> RspClient:
        """One connection per Luma port: a port already in use answers with a closed connection."""
        wanted = port or self.args.gdb_port
        if any(c.port == wanted and c.sock is not None for c in self.clients):
            raise StopProbe(f"a connection to port {wanted} is already open; release it first")
        client = RspClient(self.host, port or self.args.gdb_port, connect=self.deps.connect)
        self.clients.append(client)
        return client

    def vfile_client(self) -> RspClient:
        client = self.rsp(self.args.vfile_port)
        client.start_no_ack()  # R3-B1: no '+' may ever be sent to a Luma socket
        return client

    def send_neutral(self) -> None:
        """Direct neutral packets (the stop rule's second half; never through the guard)."""
        for _ in range(NEUTRAL_REPEATS):
            try:
                self.deps.udp_send(_b_api.ir.neutral_packet(), (self.host, self.args.ir_port))
            except OSError as error:          # every packet is tried on its own: one failure must not skip the rest
                self.results.setdefault("stop_notes", []).append(f"neutral send failed: {error!r}")

    def stop_all(self) -> None:
        """The stop rule: guard abort (if up), then direct neutral."""
        try:
            self.deps.guard.abort()
        except Exception as error:  # the guard may be dead; the direct neutral below still goes out
            self.results.setdefault("stop_notes", []).append(f"guard abort failed: {error!r}")
        self.send_neutral()

    def guard_idle(self) -> bool:
        """True only when the guard answered and is neither playing nor tailing; an unreachable guard is not idle."""
        status = self.deps.guard.status()
        if status.get("reachable") is not True or status.get("ok") is not True:
            return False
        return not status.get("playing") and not status.get("tail")

    def saved_p03(self) -> dict:
        """What row 2 (P0.3) saved in this run folder; {} when it has not run here."""
        path = self.run_dir / f"{P03_RESULT}.json"
        return json.loads(path.read_text()) if path.is_file() else {}

    def symbols(self) -> dict[str, int]:
        """Addresses from the command line; without any, the ones row 2 saved together with the build id they
        belong to.  Refuses when that id is missing or differs from an explicit --build-id (an older build)."""
        table = symbols_from_args(self.args, self.deps)
        if not table:
            saved = self.saved_p03()
            table = {k: int(v, 16) for k, v in saved.get("symbols", {}).items()}
            if table:
                if not saved.get("build_id"):
                    raise StopProbe("row 2's saved symbols carry no build id: re-run p03_gdb_clock with --elf and "
                                    "--build-id (a rebuilt or reinstalled app needs that anyway)")
                if self.args.build_id and self.args.build_id != saved["build_id"]:
                    raise StopProbe(f"--build-id differs from the build id of row 2's saved symbols: the app was "
                                    "rebuilt or reinstalled, so re-run p03_gdb_clock with the new --elf and --build-id")
                self.results["symbols_from"] = P03_RESULT
        self.results["symbols"] = {k: hex(v) for k, v in table.items()}
        return table

    def close(self) -> None:
        for client in self.clients:
            client.close()

    def save(self) -> Path:
        self.results["finished_utc"] = datetime.now(UTC).isoformat()
        path = self.run_dir / f"{self.name}.json"
        runenv.write_json(path, self.results)
        return path


def file_size(vfile, path: str) -> int:
    """Size of a file, 0 if it is absent. Luma's stat has no size, so this is a 1-byte read probe (one open)."""
    return vfile.file_size(path) if vfile.stat(path).exists else 0


def read_tail(vfile, path: str, start: int, *, header: bool = False) -> str:
    """Bytes of ``path`` from ``start`` to the end, as text; call it only after the test app has been closed.
    ``header`` puts the file's first line in front (for a CSV read from the middle)."""
    if not vfile.exists(path):
        return ""
    text = vfile.read_file(path, offset=start).decode(errors="replace")
    if header and start > 0:
        text = vfile.read_file(path, limit=256).decode(errors="replace").split("\n", 1)[0] + "\n" + text
    return text


def symbols_from_args(args: argparse.Namespace, deps: Deps) -> dict[str, int]:
    """Addresses from ``--sym`` pairs and/or ``nm`` on the exact ELF that built the installed app."""
    table: dict[str, int] = {}
    if args.elf:
        for line in deps.run_command([args.nm, args.elf]).splitlines():
            match = re.match(r"^([0-9a-fA-F]+)\s+\w\s+(\w+)$", line.strip())
            if match:
                table[match.group(2)] = int(match.group(1), 16)
    for pair in args.sym:
        name, _, value = pair.partition("=")
        table[name] = int(value, 0)
    return table


class AppMemory:
    """The test app's globals over ``m`` (g_frame/g_ms adjacent, g_last_shot, g_shot_seq)."""

    def __init__(self, client: RspClient, table: dict[str, int]):
        self.client, self.table = client, table

    def _addr(self, name: str) -> int:
        if name not in self.table:
            raise StopProbe(f"missing symbol {name}: pass --elf or --sym {name}=0x...")
        return self.table[name]

    def frame_and_ms(self) -> tuple[int, int]:
        frame, millis = struct.unpack("<II", self.client.read_memory(self._addr("g_frame"), 8))
        return frame, millis

    def g_frame(self) -> int:
        return self.frame_and_ms()[0]

    def g_ms(self) -> int:
        return self.frame_and_ms()[1]

    def shot_struct(self, retries: int = 20) -> tuple[int, str] | None:
        """Read ``g_shot`` (u32 seq, char name[40]) with the seqlock: odd seq -> retry."""
        if "g_shot" not in self.table:
            return None
        for _ in range(retries):
            first = struct.unpack("<I", self.client.read_memory(self.table["g_shot"], 4))[0]
            raw = self.client.read_memory(self.table["g_shot"], 44)
            seq = struct.unpack("<I", raw[:4])[0]
            after = struct.unpack("<I", self.client.read_memory(self.table["g_shot"], 4))[0]
            if seq % 2 == 0 and seq == first == after:
                return seq // 2, raw[4:].split(b"\0")[0].decode(errors="replace")
        raise StopProbe("g_shot seqlock never settled")

    def last_shot(self) -> tuple[int, str] | None:
        """(count, name) of the app's last shot, or None without the symbol."""
        return self.shot_struct()

    def loss(self) -> dict[str, int] | None:
        """``g_loss`` counters; the caller fails loud when ring_dropped or hist_dropped is non-zero."""
        if "g_loss" not in self.table:
            return None
        words = struct.unpack("<5I", self.client.read_memory(self.table["g_loss"], 20))
        names = ("ring_dropped", "hist_dropped", "io_errors", "scan_truncated", "resumes")
        return dict(zip(names, words))

    def require_no_loss(self) -> dict[str, int] | None:
        counters = self.loss()
        if counters and (counters["ring_dropped"] or counters["hist_dropped"]):
            raise StopProbe(f"test app lost log data: {counters}")
        return counters


def attach_test_app(probe: Probe, client: RspClient) -> int:
    """Extended mode, find the test app by its 8-character name, vAttach (it halts); returns the pid."""
    client.q_supported()
    client.start_no_ack()
    client.enable_extended()
    pid = next((p for p, name in client.processes() if name == TEST_APP_NAME), None)
    if pid is None:
        raise StopProbe(f"{TEST_APP_NAME} is not running")
    client.v_attach(pid)
    return pid


def open_app(probe: Probe) -> tuple[RspClient, RspClient, AppMemory, Callable[[], bool] | None]:
    """Attach to the running test app and let it run; returns (gdb, vfile client, memory, closed_check).

    ``closed_check`` is None when ``m`` works on the running app (the macro then uses g_frame); when it
    does not, it is a human confirmation (until the camera classifier is proven in row 10).
    """
    table = probe.symbols()
    vclient = probe.vfile_client()
    check_build_id(probe, vclient)
    gdb = probe.rsp()
    attach_test_app(probe, gdb)
    gdb.cont()
    mem = AppMemory(gdb, table)
    try:
        mem.frame_and_ms()
        return gdb, vclient, mem, None
    except Exception:
        probe.note("m_while_continued", "failed: using human closed-check")
        return gdb, vclient, mem, shot.human_closed_check(probe.question)


def last_boot_block(text: str) -> str:
    """boot.txt is appended to on every start: only the block of the latest start (from its last build id line)."""
    starts = [m.start() for m in re.finditer(r"^build[_-]id[=:]", text, re.MULTILINE)]
    return text[starts[-1]:] if starts else text


def check_build_id(probe: Probe, vfile_client: RspClient) -> bool | None:
    """Match --build-id against boot.txt (rule: addresses from nm are only valid for that build)."""
    build_id = probe.args.build_id or probe.saved_p03().get("build_id")
    if not build_id:
        return None
    text = vfile_client.vfile.read_file(f"{TEST_APP_DIR}/boot.txt").decode(errors="replace")
    ok = build_id in last_boot_block(text)
    probe.note("build_id_match", ok)
    if not ok:
        raise StopProbe("boot.txt build id does not match the ELF the addresses came from")
    return ok


def clock_age_s(probe: Probe) -> float | None:
    """Age in seconds of the run folder's clock.json (None: no file, or it carries no time of taking)."""
    path = probe.run_dir / "clock.json"
    if not path.is_file():
        return None
    taken = json.loads(path.read_text()).get("taken_utc")
    return None if taken is None else probe.deps.clock.wall() - taken


def load_clock_model(probe: Probe, app: AppMemory) -> shot.ClockModel:
    """The clock bootstrap saved by P0.3 in this run folder, else a fresh one (needs a halted-free app)."""
    path = probe.run_dir / "clock.json"
    if path.is_file():
        data = json.loads(path.read_text())
        return shot.ClockModel(data["offset_ms"], data.get("rtt_ms", 0.0), data.get("spread_ms", 0.0),
                               data.get("taken_utc"))
    if app.client is None:
        raise StopProbe("no clock.json in this run folder: run P0.3 first or pass --run-dir")
    model = shot.bootstrap_clock(app.g_ms, probe.deps.clock)
    runenv.write_json(path, vars(model))
    return model


def confirm_console_combo(probe: Probe, combo: tuple[str, ...]) -> None:
    """Attended check before any input outside the test app: the console really listens for ``combo``."""
    name = "+".join(combo)
    probe.attended(f"Rosalina's menu combo on the console must be EXACTLY {name} (Rosalina: Miscellaneous "
                   "options). If it is something else, type stop and fix console.toml first.")


def make_macro(probe: Probe, vclient: RspClient, app: AppMemory, *, combo_inert: bool,
               fixed_wait: bool = False, closed_check=None, combo: tuple[str, ...] | None = None,
               **config) -> shot.ShotMacro:
    """Build the one screenshot macro: combo (console.toml unless given), clock model, g_frame closed check.
    A human closed check means ``m`` does not work on the app: then no memory is read at all."""
    model = load_clock_model(probe, app)
    cfg = shot.ShotConfig(combo or runenv.combo_from_config(), combo_inert=combo_inert, fixed_wait=fixed_wait,
                          **config)
    human = closed_check is not None
    macro = shot.ShotMacro(guard=probe.deps.guard, vfile=vclient.vfile, clock=probe.deps.clock, config=cfg,
                           model=model, run_dir=probe.run_dir / "shots",
                           read_g_frame=None if human else app.g_frame,
                           closed_check=closed_check, read_last_shot=None if human else app.last_shot)
    macro.load_calibration(probe.run_dir / CALIBRATION_FILE)
    return macro


def foreign_package() -> str | None:
    """Return why the probes must not run, or None: ``threeds_mcp`` must come from this probe's own tree.

    The Phase 0 sittings run from their own worktree; a ``threeds_mcp`` installed from another tree (main, with
    Phase 1 changes) would put untested guard and script code under the sitting.
    """
    import threeds_mcp

    mine = Path(__file__).resolve().parents[2]
    theirs = Path(threeds_mcp.__file__).resolve().parents[1]
    if mine == theirs:
        return None
    return f"probe: threeds_mcp comes from {theirs}, not from this tree ({mine}); use this tree's venv. Nothing was sent."


def run_probe(name: str, runner: Callable[[Probe], None], argv: list[str] | None, deps: Deps | None,
              description: str, add_args: Callable[[argparse.ArgumentParser], None] | None = None) -> int:
    """Parse arguments, run ``runner(probe)``, apply the stop rule on any failure, write the JSON."""
    mismatch = foreign_package()
    if mismatch:
        print(mismatch, file=sys.stderr)
        return 3
    parser = base_parser(description)
    if add_args:
        add_args(parser)
    args = parser.parse_args(argv)
    deps = deps or Deps()
    probe = Probe(name, args, deps)
    code = 0
    try:
        runner(probe)
        probe.results["outcome"] = "completed"
    except (StopProbe, KeyboardInterrupt) as stop:
        probe.results["outcome"] = f"stopped: {stop}"
        probe.stop_all()
        code = 1
    except Exception as error:  # the stop rule covers every failure: neutral first, then report
        probe.results["outcome"] = f"error: {error!r}"
        if args.debug:
            probe.results["traceback"] = traceback.format_exc()      # local paths: only on request
        probe.stop_all()
        code = 2
    finally:
        probe.close()
        path = probe.save()
    deps.say(f"\n{name}: {probe.results['outcome']}  ->  {path}")
    return code
