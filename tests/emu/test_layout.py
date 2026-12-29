"""The bridge's layout module equals the C header of fakeconsole --screen-file (EMU-PLAN 10, item 362)."""

import re
from pathlib import Path

from tools.emu import layout

HEADER = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "host" / "screenfile.h"


def header_values(path: Path) -> dict[str, object]:
    """Every ``#define SF_<NAME> <literal>`` of the header as ``{NAME: value}``."""
    found = re.findall(r'^#define SF_(\w+) +("[^"]*"|\d+)', path.read_text(encoding="utf-8"), re.MULTILINE)
    return {name: text[1:-1].encode() if text.startswith('"') else int(text) for name, text in found}


def test_layout_equals_the_header():
    ours = {name: value for name, value in vars(layout).items() if name.isupper()}
    assert ours == header_values(HEADER)
