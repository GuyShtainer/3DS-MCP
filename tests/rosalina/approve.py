"""An approved list of a test's own builds (``rosalina/approved.py``): the tracked list is empty and no test writes it."""

import json

from threeds_mcp.rosalina import approved


def list_builds(monkeypatch, path, *builds, second_console=False):
    """Point the reader at a file in ``path`` that lists exactly these ``install.Build`` objects."""
    rows = [{"build": b.build_number, "sha256": b.sha256, "set": b.manifest["debug_set"] + ("-pack" if "pack" in b.manifest else ""),
             "frozen_key": b.manifest["frozen_key"], "second_console": second_console} for b in builds]
    path.mkdir(parents=True, exist_ok=True)
    listed = path / "approved_builds.json"
    listed.write_text(json.dumps({"builds": rows}), encoding="utf-8")
    monkeypatch.setattr(approved, "APPROVED_FILE", listed)
    return listed
