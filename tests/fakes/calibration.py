"""Calibration for tests: write a ``calibration.toml`` and load the real loader (it has no fake:
the loader is pure and file-based)."""

from __future__ import annotations

import os
import pwd
from pathlib import Path

from threeds_mcp.calibration import Calibration, load_calibration


def write_calibration(directory: Path, body: str = "") -> Path:
    """Write ``body`` (TOML text) as ``<directory>/calibration.toml`` and return the path."""
    real = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "3ds-mcp"  # not $HOME: the isolation may be undone
    if directory.resolve() == real.resolve():  # 2026-12-23: a ``monkeypatch.undo()`` in a test overwrote the user's own file
        raise AssertionError("a test would overwrite the real calibration.toml: the isolated_env fixture is not in force")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "calibration.toml"
    path.write_text(body, encoding="utf-8")
    return path


def loaded(directory: Path, body: str | None) -> Calibration:
    """Load from ``directory``; ``body=None`` leaves the file absent (inert)."""
    if body is not None:
        write_calibration(directory, body)
    return load_calibration(directory / "calibration.toml")
