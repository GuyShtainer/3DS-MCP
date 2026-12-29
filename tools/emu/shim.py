"""Start a part of the product so that it can reach emulated consoles on this Mac and nothing else (EMU-PLAN 4, built 4).

The fence here covers the desk, the server and the screens feed. The emulated program's own sockets are the bridge's
process: the desk closes them with a sandbox profile (``desk.BRIDGE_PROFILE``).

    python tools/emu/shim.py server --run <run file>     # the MCP server on stdio
    python tools/emu/shim.py feed --run <run file> [--console e1]
    python tools/emu/shim.py tether <fd> -- <command>    # run a child that ends when the pipe <fd> closes

The run file names the run's own folders and each console's loopback ports. Every role sets the folders itself (nothing
is taken from the caller's environment), installs the fence and only then imports the product. The product is unchanged.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import pwd
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONSOLE_IDS = ("e1", "e2", "e3")
CLOSED_PORT = 9  # loopback discard: nothing of ours listens there
EXIT_FENCE = 97  # the process tried to reach a place outside this Mac or Guy's own folders
EXIT_RUN_FILE = 96  # the run file is not one this shim accepts
PORT_VARIABLES = ("THREEDS_MCP_IR_PORT", "THREEDS_MCP_GDB_PORT", "THREEDS_MCP_VFILE_PORT", "THREEDS_MCP_FTP_PORT",
                  "THREEDS_MCP_LINK_PORT")
_NETWORK_PROGRAMS = frozenset({"ping", "ping6", "ssh", "scp", "sftp", "curl", "wget", "nc", "3dslink", "launchctl", "ftp", "telnet"})


class RunFileError(ValueError):
    """The run file (or a folder it names) is not safe to run on."""


@dataclass(frozen=True)
class Run:
    """One run, as its run file states it, after every check."""

    run_dir: Path
    socket_dir: Path
    ports: dict[str, dict[str, int]]  # console id -> port variable -> loopback port

    @property
    def config_dir(self) -> Path:
        return self.run_dir / "config"

    @property
    def state_dir(self) -> Path:
        return self.run_dir / "state"

    @property
    def home(self) -> Path:
        return self.run_dir / "home"

    @property
    def guard_socket(self) -> Path:
        return self.socket_dir / "guard.sock"

    def environment(self) -> dict[str, str]:
        """The variables that put the product on this run's own folders."""
        return {"HOME": str(self.home), "THREEDS_MCP_CONFIG_DIR": str(self.config_dir),
                "THREEDS_MCP_STATE_DIR": str(self.state_dir), "THREEDS_MCP_GUARD_SOCK": str(self.guard_socket),
                "THREEDS_MCP_ALLOW_LOOPBACK": "1"}


def real_private_folders() -> tuple[Path, ...]:
    """Guy's real settings and state folders, found without ``HOME`` (which a run replaces)."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return (home / ".config" / "3ds-mcp", home / ".local" / "state" / "3ds-mcp")


def is_loopback(host: object) -> bool:
    """True only for an IP address of this Mac's loopback, or the name ``localhost``."""
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return False


def _inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


def load_run(path: Path) -> Run:
    """Read and check a run file.

    Raises:
        RunFileError: unreadable, not marked EMULATED, a console id outside e1-e3, a host that is not loopback, or a
            folder that is (or is inside) one of Guy's real ones.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        run_dir, socket_dir = Path(data["run_dir"]), Path(data["socket_dir"])
        consoles = data["consoles"]
        if data["emulated"] != "EMULATED" or not consoles:
            raise RunFileError("the run file is not marked EMULATED or has no console")
        ports = {}
        for console_id, console in consoles.items():
            if console_id not in CONSOLE_IDS:
                raise RunFileError(f"console id {console_id!r} is not one of {CONSOLE_IDS}")
            if not is_loopback(console["host"]):
                raise RunFileError(f"console {console_id}: its host is not on this Mac")
            ports[console_id] = {str(k): int(v) for k, v in console["ports"].items() if k in PORT_VARIABLES}
    except (OSError, KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise RunFileError(f"unreadable run file: {type(exc).__name__}: {exc}") from exc
    run = Run(run_dir, socket_dir, ports)
    for folder in (run_dir, socket_dir, run.config_dir, run.state_dir, run.home):
        if not folder.is_absolute() or any(_inside(folder, real) for real in real_private_folders()):
            raise RunFileError(f"folder not allowed for a run: {folder}")
    for folder in (run.config_dir, run.state_dir, run.home):
        if not _inside(folder, run_dir):
            raise RunFileError(f"folder leaves the run folder: {folder}")
    return run


def _end_now(why: str) -> None:
    """End this process at once, with no cleanup that could still send something. The address is never printed."""
    os.write(2, f"EMULATED fence: {why}; ending this process\n".encode())
    os._exit(EXIT_FENCE)


def install_fence(socket_dir: Path) -> None:
    """Add the audit hook: it ends the process that reaches for anything outside this Mac's loopback and this run.

    Call it before the product is imported. It cannot be removed.
    """
    allowed_sockets = os.path.realpath(socket_dir) + os.sep
    private = tuple(os.path.realpath(folder).lower() for folder in real_private_folders())

    def check_address(address: object) -> None:
        if address is None:
            return
        if isinstance(address, (str, bytes)):  # a unix socket path
            if not os.path.realpath(os.fsdecode(address)).startswith(allowed_sockets):
                _end_now("a socket file outside this run")
            return
        if not is_loopback(address[0]):  # type: ignore[index]
            _end_now("an address outside loopback")

    def check_path(value: object) -> None:
        if not isinstance(value, (str, bytes, os.PathLike)):
            return
        text = os.path.abspath(os.fsdecode(value)).lower()
        if "3ds-mcp" in text and any((os.path.realpath(text) + os.sep).lower().startswith(folder + os.sep)
                                     for folder in private):
            _end_now("Guy's real settings or state folder")

    def hook(event: str, args: tuple[object, ...]) -> None:
        try:
            if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
                check_address(args[1])
            elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
                if args[0] is not None and not is_loopback(args[0]):
                    _end_now("a name or address lookup outside loopback")
            elif event in ("open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename"):
                check_path(args[0])
                if event == "os.rename":
                    check_path(args[1])
            elif event in ("subprocess.Popen", "os.posix_spawn", "os.exec", "os.system"):
                words = str(args[0]).split()[:1] if event == "os.system" else [args[0]]
                if event == "subprocess.Popen" and args[1] and not isinstance(args[1], (str, bytes)):
                    words.append(args[1][0])  # type: ignore[index]
                if any(os.path.basename(os.fsdecode(word)) in _NETWORK_PROGRAMS for word in words):  # type: ignore[arg-type]
                    _end_now("a program that talks to the network")
        except BaseException as exc:  # fail closed: a check that cannot decide must not let the call through
            _end_now(f"the check itself failed ({type(exc).__name__})")

    sys.addaudithook(hook)


def enter(run: Run, only: str | None = None) -> None:
    """Put this process on the run: its own folders, the fence, then the per-console ports in the product.

    ``only`` is for a process that serves one console and does not say which it runs for (the feed).
    """
    for name in [n for n in os.environ if n.startswith("THREEDS_MCP_")]:
        del os.environ[name]
    os.environ.update(run.environment())
    install_fence(run.socket_dir)
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from threeds_mcp import config, consoles
    from threeds_mcp.server import wiring

    def port_of_the_current_console(variable: str, host: str | None, default: int) -> int:
        if host is None or not is_loopback(host):
            return default  # no guard here: the fence is what stops a send, and it must be seen to do so
        return run.ports.get(only or config.current_console_id(), {}).get(variable, CLOSED_PORT)

    ids = tuple(sorted(run.ports))
    config.loopback_port = wiring.loopback_port = port_of_the_current_console
    consoles.audit = lambda *_args, **_kwargs: consoles.Audit(ids, ())  # the consoles share one loopback address


def _end_with_parent() -> None:
    """Exit when the process that started this one is gone (a killed desk runs no cleanup)."""
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(0.2)
        os._exit(0)

    threading.Thread(target=watch, name="parent-watch", daemon=True).start()


def serve(run: Run) -> int:
    """The MCP server, on this run's consoles."""
    _end_with_parent()
    enter(run)
    from threeds_mcp.cli import main as cli_main

    sys.argv = ["threeds_mcp", "serve"]
    return int(cli_main() or 0)


def feed(run: Run, console_id: str) -> int:
    """The screens feed of one console: the live pictures the screens window shows."""
    if console_id not in run.ports:
        raise RunFileError(f"console {console_id!r} is not in this run")
    _end_with_parent()
    enter(run, only=console_id)
    from threeds_mcp.screenswindow import feed as product_feed

    return int(product_feed.run(console_id, lambda: True) or 0)


def tether(alive_fd: int, command: Sequence[str]) -> int:
    """Run ``command``; kill it when the pipe ``alive_fd`` closes (its holder ended) or on SIGTERM.

    Prints ``child <pid>`` first, so that the holder can record the child too; the child's output then follows.
    """
    child = subprocess.Popen(list(command), stdin=subprocess.DEVNULL)

    def end(*_args: object) -> None:
        child.kill()

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    print(f"child {child.pid}", flush=True)
    while child.poll() is None:
        ready, _, _ = select.select([alive_fd], [], [], 0.2)
        if ready and not os.read(alive_fd, 64):
            child.kill()
            break
    return child.wait()


def main(argv: Sequence[str] | None = None) -> int:
    """Command line of the three roles."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["tether"]:
        return tether(int(argv[1]), argv[argv.index("--") + 1:])
    parser = argparse.ArgumentParser(prog="shim", description=__doc__)
    parser.add_argument("role", choices=("server", "feed"))
    parser.add_argument("--run", type=Path, required=True, dest="run_file")
    parser.add_argument("--console", default="e1")
    args = parser.parse_args(argv)
    try:
        run = load_run(args.run_file)
        return serve(run) if args.role == "server" else feed(run, args.console)
    except RunFileError as exc:
        print(f"EMULATED shim: {exc}", file=sys.stderr)
        return EXIT_RUN_FILE


if __name__ == "__main__":
    sys.exit(main())
