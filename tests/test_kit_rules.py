"""KIT-PLAN R4 (S5): the helper's sources are frozen, and the Makefile is the guard that keeps them out of a release build.

``test_helper_sources_frozen`` holds the two frozen lists of R4. A lane that adds a helper ``.c`` adds it to ``KIT`` here, so the review
sees it. The checkers also run on failing fixtures in a temp tree (R13): they must fail them, so a checker that passes everything cannot
stay green. K9a's v2 files are listed already; its merge takes this file as it is."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRE_KIT = frozenset({
    "core/mcpprobe_core.c", "core/mcpprobe_crc.c", "core/mcpprobe_req.c", "core/mcpprobe_ring.c", "core/mcpprobe_wire.c",
    "ctr/mcpprobe_ctr.c", "ctr/mcpprobe_ctr_fs.c",
})  # fmt: skip
KIT = frozenset({"core/mcpprobe_v2.c", "ctr/mcpprobe_v2_ctr.c", "ctr/mcpprobe_stdout.c", "core/mcpprobe_override.c", "ctr/mcpprobe_override_ctr.c", "core/mcpprobe_fring.c", "core/mcpprobe_snd.c", "ctr/mcpprobe_snd_ctr.c"})
GUARD = "ifeq($(MCPPROBE),1)"
ASSIGN = re.compile(r"^\s*(SOURCES|INCLUDES|CFLAGS)\s*(\+|:|\?)?=")
BUILD_FILE_NAMES = ("Makefile", "GNUmakefile", "build.sh", "CMakeLists.txt")


def unlisted_sources(debugprobe: Path) -> list[str]:
    """(1) every ``.c`` under ``core/`` and ``ctr/`` that is in neither list."""
    found = {f"{d}/{p.name}" for d in ("core", "ctr") if (debugprobe / d).is_dir() for p in (debugprobe / d).glob("*.c")}
    return sorted(found - PRE_KIT - KIT)


def unguarded_lines(makefile: str) -> list[str]:
    """(2) lines that name DEBUGPROBE in a SOURCES, INCLUDES or CFLAGS assignment, or name a ``KIT`` file, outside an ``ifeq ($(MCPPROBE),1)`` block.
    A small nesting parser: an ``else`` branch of the guard is outside it."""
    stack: list[bool] = []  # per open conditional: True while its branch is the MCPPROBE=1 one
    bad: list[str] = []
    for raw in makefile.splitlines():
        line = raw.split("#", 1)[0]
        word = line.split(None, 1)[0] if line.strip() else ""
        if word in ("ifeq", "ifneq", "ifdef", "ifndef"):
            stack.append(line.replace(" ", "").strip() == GUARD)
        elif word == "else":
            if stack:
                stack[-1] = False
        elif word == "endif":
            if stack:
                stack.pop()
        elif (ASSIGN.match(line) and "DEBUGPROBE" in line) or any(Path(k).name in line for k in KIT):
            if not any(stack):
                bad.append(raw.strip())
    return bad


def kit_names_elsewhere(tree: Path, own: tuple[Path, ...]) -> list[str]:
    """(3) a build file other than the app Makefiles that names a ``KIT`` file."""
    hits: list[str] = []
    skip = {".git", ".lane-saved", ".claude", "docs", "node_modules", ".venv", "build", "states"}
    for path in tree.rglob("*"):
        if any(part in skip for part in path.relative_to(tree).parts) or not path.is_file():
            continue
        if path.name in BUILD_FILE_NAMES or path.suffix == ".mk":
            if path in own:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            hits += [f"{path.relative_to(tree)}: {Path(k).name}" for k in KIT if Path(k).name in text]
    return hits


def test_helper_sources_frozen() -> None:
    assert unlisted_sources(ROOT / "debugprobe") == []  # a new helper file goes into KIT above
    makefile = ROOT / "testapp" / "Makefile"
    assert unguarded_lines(makefile.read_text(encoding="utf-8")) == []
    assert kit_names_elsewhere(ROOT, (makefile,)) == []
    assert (ROOT / "debugprobe" / "ctr" / "mcpprobe_stdout.c").is_file()  # the one KIT file that exists today


def test_the_checkers_fail_their_fixtures(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir()
    (tmp_path / "ctr").mkdir()
    (tmp_path / "core" / "mcpprobe_core.c").write_text("")
    (tmp_path / "core" / "mcpprobe_x.c").write_text("")
    assert unlisted_sources(tmp_path) == ["core/mcpprobe_x.c"]
    outside = "SOURCES += $(DEBUGPROBE)/ctr\n"
    assert unguarded_lines(outside) == ["SOURCES += $(DEBUGPROBE)/ctr"]
    assert unguarded_lines("ifeq ($(MCPPROBE),1)\nSOURCES += $(DEBUGPROBE)/ctr\nendif\n") == []
    assert unguarded_lines("ifeq ($(MCPPROBE),1)\nelse\nCFLAGS += -I$(DEBUGPROBE)/include\nendif\n") != []  # the else branch is outside
    assert unguarded_lines("ifeq ($(MCPPROBE),1)\nifdef X\nendif\nCFLAGS += -I$(DEBUGPROBE)/include\nendif\n") == []  # nesting is counted
    assert unguarded_lines("OBJ += mcpprobe_stdout.o ctr/mcpprobe_stdout.c\n") != []  # a KIT file named outside the block
    (tmp_path / "Makefile").write_text("SRC += ctr/mcpprobe_v2_ctr.c\n")
    assert kit_names_elsewhere(tmp_path, ()) == ["Makefile: mcpprobe_v2_ctr.c"]
