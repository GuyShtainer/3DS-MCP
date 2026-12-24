"""The job ``maint recover`` (brief UN-U3c-1; UNATTENDED-PLAN 3.7, 6.1 rows R1, R3 (its input part) and R8).

The ``Fake`` of the freeze tests stands for the console, latch files are written by ``write_pending`` in ``tmp_path`` and a
socket pair stands for the guard's parent. Each test names the change that must turn it red."""

from __future__ import annotations

import json

from threeds_mcp.cli import main


def one_line(text: str) -> dict:
    lines = text.splitlines()
    assert len(lines) == 1, lines
    return json.loads(lines[0])


# ---- the command -------------------------------------------------------------------------------------------------------
def test_the_command_is_not_listed_in_the_help(capsys):
    """Red when the subparser gets a help text."""
    try:
        main(["--help"])
    except SystemExit:
        pass
    listed = [line.split()[0] for line in capsys.readouterr().out.splitlines() if line.startswith("    ") and line.split()]
    assert "guard" in listed and "maint" not in listed
