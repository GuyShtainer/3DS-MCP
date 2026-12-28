# SPDX-License-Identifier: GPL-3.0-or-later
"""HOME-INPUT-REVIEW L2: the module never calls a menu closed while it is shown. Upstream's ``menuEnter`` sets its count back to 0 when
it gets no framebuffer cache and ``menuShow`` runs anyway, so patch P11 counts the menus shown too. The menu file is upstream's and no
host test compiles it, so this reads what the patch adds."""

from pathlib import Path

PATCH = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "patches" / "P11-menu-is-open.patch"


def test_a_shown_menu_counts_as_open_from_before_its_first_key_to_after_its_last() -> None:
    lines = PATCH.read_text(encoding="utf-8").split("\n")
    added = [line[1:].strip() for line in lines if line.startswith("+") and not line.startswith("+++")]
    # after a failed cache menuLeave takes the count to -1 for good: "!= 0" would call the menu open until the next restart
    assert "return menuRefCount > 0 || menuShownCount != 0;" in added
    up = next(i for i, line in enumerate(lines) if line.startswith("+") and "menuShownCount++;" in line)
    down = next(i for i, line in enumerate(lines) if line.startswith("+") and "menuShownCount--;" in line)
    # up: inside menuShow before the first lock and draw; down: right after the key loop, at the function's end
    assert lines[up - 1].strip() == "menuCloseRequested = false;" and "Draw_Lock();" in "".join(lines[up : up + 4])
    assert lines[down - 1].strip() == "while(!menuShouldExit && !menuCloseRequested);" and lines[down + 1].strip() == "}"
