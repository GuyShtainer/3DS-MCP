"""The Mac menu bar icon of the unattended switch: where its files are (UNATTENDED-SWITCH-PLAN 1.1).

Functions, not constants: tests move the home folder and the state folder.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from threeds_mcp.config import state_dir

APP_ID = "org.threeds-mcp.menu"


def app_dir() -> Path:
    """The installed app, in the user's Applications folder."""
    return Path.home() / "Applications" / "3ds-mcp menu.app"


def app_exe() -> Path:
    """The program inside the installed app."""
    return app_dir() / "Contents" / "MacOS" / "3ds-mcp-menu"


def config_file() -> Path:
    """What the app reads: the Python path, the program's folder and the source's digest."""
    return state_dir() / "menubar.json"


def source_file() -> Path:
    """The packaged Swift source of the app."""
    return Path(__file__).with_name("Menu.swift")


def source_sha() -> str | None:
    """The sha256 of the Swift source, in hex; None when the file is missing."""
    try:
        return hashlib.sha256(source_file().read_bytes()).hexdigest()
    except FileNotFoundError:
        return None
