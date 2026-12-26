"""``3ds-mcp menubar``: builds the menu bar app from the packaged ``Menu.swift`` into the user's Applications folder and
opens it (UNATTENDED-SWITCH-PLAN 1.1 and 4).

The building itself takes an ``AppSpec``, so the guard app (``threeds_mcp.guardapp.build``) is built the same way.

The app is built again only when the source changed, because each build is a new identity to macOS. The Python path
and the program's folder stand in ``menubar.json`` in the state folder, not in the app.
"""

from __future__ import annotations

import json
import os
import platform
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from threeds_mcp import menubar
from threeds_mcp.guard import pid_is_alive

XCRUN = "/usr/bin/xcrun"
CODESIGN = "/usr/bin/codesign"
OPEN = "/usr/bin/open"
PS = "/bin/ps"
MIN_MACOS = "13.0"
COMPILE_TIMEOUT_S = 120.0
TOOL_TIMEOUT_S = 30.0
END_WAIT_S = 5.0  # for a running copy to end
POLL_S = 0.1
OPEN_VARIABLES = ("HOME", "USER", "LOGNAME", "PATH", "LANG")  # `open` passes the caller's variables on to the app
PATH_VARIABLES = ("THREEDS_MCP_CONFIG_DIR", "THREEDS_MCP_STATE_DIR", "THREEDS_MCP_GUARD_SOCK")
NETWORK_REASON = "The 3ds-mcp keeper sends to your console on your home network."
NOT_MACOS = "the menu bar icon is for macOS only"
IN_WORKTREE = "run it from the main checkout"
NO_COMPILER = "no Swift compiler: run xcode-select --install; the terminal command works without the icon"
STILL_RUNNING = "the running icon did not end: quit it from its menu, then run this again"
LAST_LINE = "the icon is in the menu bar; macOS may hide it: System Settings, Menu Bar"


class BuildError(Exception):
    """The app could not be built or opened; the text is one line for a person."""


@dataclass(frozen=True)
class AppSpec:
    """What differs between the apps this file builds. Paths are functions: tests move the home folder."""

    name: str  # of the bundle, as macOS shows it
    app_id: str
    app_dir: Callable[[], Path]
    app_exe: Callable[[], Path]
    is_app: Callable[[str], bool]
    config_file: Callable[[], Path]
    sources: Callable[[], tuple[Path, ...]]  # the Swift files
    source_sha: Callable[[], str | None]
    network_reason: str
    in_dock: bool
    temp_prefix: str
    still_running: str


MENU = AppSpec(
    name="3ds-mcp menu",
    app_id=menubar.APP_ID,
    app_dir=lambda: menubar.app_dir(),
    app_exe=lambda: menubar.app_exe(),
    is_app=lambda program: menubar.is_app(program),
    config_file=lambda: menubar.config_file(),
    sources=lambda: (menubar.source_file(),),
    source_sha=lambda: menubar.source_sha(),
    network_reason=NETWORK_REASON,
    in_dock=False,
    temp_prefix=".3ds-mcp-menu.",
    still_running=STILL_RUNNING,
)


def _run(argv: list[str], timeout: float, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=timeout, env=env,
                          check=False)  # fmt: skip


@dataclass(frozen=True)
class Parts:
    """Every source and effect of the command; the defaults are the real ones."""

    run: Callable[..., subprocess.CompletedProcess[bytes]] = field(default_factory=lambda: _run)
    system: str = field(default_factory=lambda: sys.platform)
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    root: Path = field(default_factory=lambda: Path(__file__).parents[2])  # the checkout this code runs from
    python: str = field(default_factory=lambda: sys.executable)
    kill: Callable[[int, int], None] = field(default_factory=lambda: os.kill)
    alive: Callable[[int], bool] = field(default_factory=lambda: pid_is_alive)
    clock: Callable[[], float] = field(default_factory=lambda: time.monotonic)
    sleep: Callable[[float], None] = field(default_factory=lambda: time.sleep)
    out: TextIO = field(default_factory=lambda: sys.stdout)

    def say(self, line: str) -> None:
        """Print one line."""
        print(line, file=self.out, flush=True)


def _tool(parts: Parts, what: str, argv: list[str], timeout: float = TOOL_TIMEOUT_S, **more: object) -> bytes:
    """Run ``argv`` and return its output; raises ``BuildError`` naming ``what`` when it fails or takes too long."""
    try:
        done = parts.run(argv, timeout=timeout, **more)
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"{what} did not end in {timeout:.0f} s") from exc
    except OSError as exc:
        raise BuildError(f"{what} could not be run (error {exc.errno})") from exc
    if done.returncode != 0:
        raise BuildError(f"{what} failed (exit code {done.returncode})")
    return done.stdout or b""


def _refusal(parts: Parts) -> str:
    """Why nothing may be done here, or ""."""
    if parts.system != "darwin":
        return NOT_MACOS
    if (parts.root / ".git").is_file():  # a worktree: the app would point at a folder that may be removed
        return IN_WORKTREE
    named = [name for name in PATH_VARIABLES if name in parts.env]
    if named:
        return f"unset {', '.join(named)} first: the app looks only in the usual folders"
    return ""


def _find_compiler(parts: Parts) -> None:
    """Raises ``BuildError`` with the hint when there is no Swift compiler."""
    try:
        _tool(parts, "xcrun", [XCRUN, "--find", "swiftc"])
    except BuildError as exc:
        raise BuildError(NO_COMPILER) from exc


def _built_sha(spec: AppSpec) -> str | None:
    """The source digest of the installed app, as its settings file has it; None when there is no app or no record."""
    if not spec.app_exe().is_file():
        return None
    try:
        value = json.loads(spec.config_file().read_bytes())
    except (OSError, ValueError):
        return None
    return value.get("source_sha") if isinstance(value, dict) else None


def _write_config(parts: Parts, spec: AppSpec, sha: str) -> None:
    """Replace the app's settings file whole (0600)."""
    target = spec.config_file()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f"{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"v": 1, "python": parts.python, "root": str(parts.root), "source_sha": sha}, handle)
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)  # left only when something above failed


def _info_plist(spec: AppSpec = MENU) -> bytes:
    return plistlib.dumps({
        "CFBundleIdentifier": spec.app_id,
        "CFBundleName": spec.name,
        "CFBundleDisplayName": spec.name,
        "CFBundleExecutable": spec.app_exe().name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSMinimumSystemVersion": MIN_MACOS,
        **({} if spec.in_dock else {"LSUIElement": True}),
        "NSLocalNetworkUsageDescription": spec.network_reason,
    })  # fmt: skip


def _running(parts: Parts, spec: AppSpec) -> list[int]:
    """The process numbers of the copies whose program path is exactly the installed app's."""
    env = {**parts.env, **menubar.PS_LOCALE}
    table = _tool(parts, "ps", [PS, "-axo", "pid=,comm="], env=env).decode("utf-8", "replace")
    found = []
    for line in table.splitlines():
        fields = line.split(maxsplit=1)  # the path holds spaces
        if len(fields) == 2 and fields[0].isdigit() and spec.is_app(fields[1].rstrip()):
            found.append(int(fields[0]))
    return found


def _end_running(parts: Parts, spec: AppSpec) -> None:
    """End every running copy and wait until it is gone; raises ``BuildError`` when one stays."""
    pids = _running(parts, spec)
    for pid in pids:
        try:
            parts.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # it ended by itself
        except OSError as exc:
            raise BuildError(spec.still_running) from exc
    began = parts.clock()
    while any(parts.alive(pid) for pid in pids):
        if parts.clock() - began >= END_WAIT_S:
            raise BuildError(spec.still_running)
        parts.sleep(POLL_S)


def compile_argv(exe: Path, *flags: str, spec: AppSpec = MENU) -> list[str]:
    """The compiler call that builds the app's Swift files into ``exe``; the tests add the flag of their own build."""
    return [XCRUN, "swiftc", "-swift-version", "6", "-warnings-as-errors", "-parse-as-library", "-O",
            "-target", f"{platform.machine()}-apple-macosx{MIN_MACOS}", *flags, "-o", str(exe),
            *map(str, spec.sources())]  # fmt: skip


def _build(parts: Parts, spec: AppSpec) -> None:
    """Build and sign the app in a temporary folder beside its place, end a running copy, then put it there whole. Until
    the last step the installed app is left as it is."""
    target = spec.app_dir()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=spec.temp_prefix, dir=target.parent) as temporary:
        app = Path(temporary) / target.name
        exe = app / spec.app_exe().relative_to(target)
        exe.parent.mkdir(parents=True)
        (app / "Contents" / "Info.plist").write_bytes(_info_plist(spec))
        _tool(parts, "the Swift compiler", compile_argv(exe, spec=spec), COMPILE_TIMEOUT_S)
        _tool(parts, "codesign", [CODESIGN, "--force", "--sign", "-", str(app)])
        _end_running(parts, spec)
        old = Path(temporary) / "old"
        if target.exists():
            target.rename(old)
        try:
            app.rename(target)
        except OSError:
            if old.exists():
                old.rename(target)
            raise


def install(parts: Parts, spec: AppSpec, building: str) -> bool:
    """Build the app when its source changed (``building`` is printed then) and record where the program is. True when it
    was built. Raises ``BuildError`` or ``OSError``."""
    sha = spec.source_sha()
    if sha is None:
        raise BuildError(f"{spec.sources()[0].name} is missing from this installation")
    build = _built_sha(spec) != sha
    if build:
        _find_compiler(parts)
        parts.say(building)
        _build(parts, spec)
    _write_config(parts, spec, sha)
    return build


def open_app(parts: Parts, spec: AppSpec, *flags: str) -> None:
    """``open`` the installed app with only the few variables it may get."""
    env = {name: parts.env[name] for name in OPEN_VARIABLES if name in parts.env}
    _tool(parts, "open", [OPEN, *flags, str(spec.app_dir())], env=env)


def main(parts: Parts | None = None) -> int:
    """Build the app when its source changed, record where the program is, end a running copy and open it. 0: opened;
    1: not, and the printed line says why. A compiler is needed only when there is something to build."""
    parts = Parts() if parts is None else parts
    why = _refusal(parts)
    if why:
        parts.say(why)
        return 1
    try:
        if not install(parts, MENU, "building the menu bar icon"):
            _end_running(parts, MENU)  # a copy that hangs would only be brought up again by `open`
        open_app(parts, MENU)
    except BuildError as exc:
        parts.say(str(exc))
        return 1
    except OSError as exc:
        parts.say(f"the menu bar icon could not be written (error {exc.errno})")
        return 1
    parts.say(LAST_LINE)
    return 0
