"""Calibration for tests: write a ``calibration.toml`` and load the real loader (it has no fake:
the loader is pure and file-based)."""

from __future__ import annotations

from pathlib import Path

from threeds_mcp.calibration import Calibration, load_calibration


def write_calibration(directory: Path, body: str = "") -> Path:
    """Write ``body`` (TOML text) as ``<directory>/calibration.toml`` and return the path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "calibration.toml"
    path.write_text(body, encoding="utf-8")
    return path


def loaded(directory: Path, body: str | None) -> Calibration:
    """Load from ``directory``; ``body=None`` leaves the file absent (inert)."""
    if body is not None:
        write_calibration(directory, body)
    return load_calibration(directory / "calibration.toml")
