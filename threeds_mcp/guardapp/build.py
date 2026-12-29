"""``3ds-mcp guardapp build | open``: builds the guard app from the packaged Swift files into the user's Applications
folder, and opens it in the background (GUARD-APP-PLAN 5). The building is the menu bar icon's
(``threeds_mcp.menubar.build``) with this app's names.

``build`` rebuilds only when a Swift file changed, because each build is a new identity to macOS, and then ends a running
copy first. ``open`` ends nothing: a running guard may hold time on the console.

The Python path and the program's folder are compiled into the app (a Swift file written for this one build), so that
nothing that can write the state folder chooses the program the app runs beside the password window.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path

from threeds_mcp.config import state_dir
from threeds_mcp.menubar import build as apps

APP_ID = "org.threeds-mcp.guard"
NETWORK_REASON = "The 3ds-mcp guard sends to your console on your home network."
STILL_RUNNING = "the running guard app did not end: right-click its Dock icon, Quit, then run this again"
NOT_BUILT = "the guard app is not built: run `3ds-mcp guardapp build` from the main checkout"
BUILT = "the guard app is built; `3ds-mcp guardapp open` opens it"
UP_TO_DATE = "the guard app is up to date"
OPENED = "the guard app is open (it gives nobody time by itself)"
NOT_MACOS = "the guard app is for macOS only; `3ds-mcp guard` is the terminal window"
SOURCES = ("Guard.swift", "ClickView.swift", "Page.swift")


def app_dir() -> Path:
    """The installed app, in the user's Applications folder."""
    return Path.home() / "Applications" / "3ds-mcp guard.app"


def app_exe() -> Path:
    """The program inside the installed app: the only direct parent an engine host may have."""
    return app_dir() / "Contents" / "MacOS" / "3ds-mcp-guard"


def is_app(program: str) -> bool:
    """True when the program path ``program``, as ``ps`` shows it, is the installed app's, links followed on both
    sides."""
    return os.path.isabs(program) and os.path.realpath(program) == os.path.realpath(app_exe())


def config_file() -> Path:
    """What the app reads: the Python path, the program's folder and the sources' digest."""
    return state_dir() / "guardapp.json"


def source_files() -> tuple[Path, ...]:
    """The packaged Swift sources of the app."""
    return tuple(Path(__file__).with_name(name) for name in SOURCES)


BAKED_NAME = "Baked.swift"


def baked_source(python: str, root: str) -> str:
    """The Swift lines that hold the two paths. Raises ``BuildError`` for a path with a control character."""
    if not (python + root).isprintable():
        raise apps.BuildError("the Python path or the program's folder holds a character that cannot be built in")
    quoted = [json.dumps(value, ensure_ascii=False) for value in (python, root)]  # \" and \\ read alike in Swift
    return f"let bakedPython = {quoted[0]}\nlet bakedRoot = {quoted[1]}\n"


def baked_spec(baked: Path) -> apps.AppSpec:
    """``SPEC`` with the built-in paths' file first; a change of either path is a change of the sources."""

    def sha() -> str | None:
        swift = source_sha()
        return None if swift is None else hashlib.sha256(swift.encode() + baked.read_bytes()).hexdigest()

    return replace(SPEC, sources=lambda: (baked, *source_files()), source_sha=sha)


def source_sha() -> str | None:
    """The sha256 over the Swift sources, in hex; None when one is missing."""
    digest = hashlib.sha256()
    try:
        for path in source_files():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except FileNotFoundError:
        return None
    return digest.hexdigest()


SPEC = apps.AppSpec(
    name="3ds-mcp guard",
    app_id=APP_ID,
    app_dir=app_dir,
    app_exe=app_exe,
    is_app=is_app,
    config_file=config_file,
    sources=source_files,
    source_sha=source_sha,
    network_reason=NETWORK_REASON,
    in_dock=True,
    temp_prefix=".3ds-mcp-guard.",
    still_running=STILL_RUNNING,
)


def main(command: str, parts: apps.Parts | None = None) -> int:
    """Run ``build`` or ``open``. 0: done; 1: not, and the printed line says why."""
    parts = apps.Parts() if parts is None else parts
    why = apps._refusal(parts)
    if command == "open" and why == apps.IN_WORKTREE:
        why = ""  # opening the installed app builds nothing that points here
    if why:
        parts.say(NOT_MACOS if why == apps.NOT_MACOS else why)
        return 1
    try:
        if command == "build":
            with tempfile.TemporaryDirectory(prefix="3ds-mcp-baked.") as folder:
                baked = Path(folder) / BAKED_NAME
                baked.write_text(baked_source(parts.python, str(parts.root)), encoding="utf-8")
                built = apps.install(parts, baked_spec(baked), "building the guard app")
            parts.say(BUILT if built else UP_TO_DATE)
        elif not app_exe().is_file():
            parts.say(NOT_BUILT)
            return 1
        else:
            apps.open_app(parts, SPEC, "-g")  # -g: the program in use keeps the keyboard
            parts.say(OPENED)
    except apps.BuildError as exc:
        parts.say(str(exc))
        return 1
    except OSError as exc:
        parts.say(f"the guard app could not be written (error {exc.errno})")
        return 1
    return 0
