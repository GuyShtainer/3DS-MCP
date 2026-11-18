"""NOTE on large structs: Journal (~9 KB), OwnedList (~6 KB), GrantList (~4 KB), PolicyGrants and JournalReader must
never sit on a Rosalina thread stack (0x3000 to 0x4000 bytes). The core takes caller-owned (static) storage. This
scans rosalina-mcp/src/core/*.c for a by-value local, parameter or return of those types."""

from __future__ import annotations

import re
from pathlib import Path

CORE = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "src" / "core"
BIG = ("Journal", "OwnedList", "GrantList", "PolicyGrants", "JournalReader")
# a by-value use: the type name, then a name (no '*' between), not 'static', not in a typedef/struct definition
_USE = re.compile(r"\b(?:const\s+)?(" + "|".join(BIG) + r")\s+(?!\*)([A-Za-z_]\w*)\s*(?:[;,)=\[])")


def _strip(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", text)


def violations(source: str) -> list[str]:
    out = []
    for number, line in enumerate(_strip(source).splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(("typedef", "}", "#")):
            continue
        for match in _USE.finditer(line):
            before = line[: match.start()]
            if re.search(r"\bstatic\b", before):
                continue
            out.append(f"{number}: {stripped}")
    return out


def test_the_scanner_catches_by_value_uses() -> None:
    assert violations("void f(void)\n{\n    Journal j;\n}\n")
    assert violations("int f(OwnedList l);\n")
    assert violations("void f(void)\n{\n    JournalReader r;\n}\n")
    assert not violations("void f(void)\n{\n    static Journal j;\n}\n")
    assert not violations("int f(Journal *j, const GrantList *g);\n")
    assert not violations("typedef struct {\n    int a;\n} Journal;\n")
    assert not violations("/* Journal j; */\n")


def test_no_core_function_holds_a_big_struct_by_value() -> None:
    files = sorted(CORE.glob("*.c"))
    assert files
    found = {f.name: violations(f.read_text()) for f in files}
    bad = {k: v for k, v in found.items() if v}
    assert not bad, f"a Journal/OwnedList/GrantList/PolicyGrants/JournalReader is held by value: {bad}"
