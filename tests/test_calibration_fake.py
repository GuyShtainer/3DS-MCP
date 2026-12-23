"""The calibration fake refuses the user's own state folder (2026-12-23: a test that undid the isolation wrote over it)."""

from __future__ import annotations

import os
import pwd
from pathlib import Path

import pytest

from tests.fakes import calibration


def test_the_fake_never_writes_into_the_real_state_folder(monkeypatch):
    def no_write(*_a, **_k):
        raise RuntimeError("a write was tried")

    monkeypatch.setattr(Path, "mkdir", no_write)
    monkeypatch.setattr(Path, "write_text", no_write)
    real = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "3ds-mcp"
    with pytest.raises(AssertionError, match="isolated_env"):
        calibration.write_calibration(real, "")
