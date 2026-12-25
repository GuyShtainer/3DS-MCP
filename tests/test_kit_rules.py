"""KIT-PLAN R4 (S5): the helper's sources are frozen, and the Makefile is the guard that keeps them out of a release build.

``test_helper_sources_frozen`` holds the two frozen lists of R4. A lane that adds a helper ``.c`` adds it to ``KIT`` here, so the review
sees it. The checkers also run on failing fixtures in a temp tree (R13): they must fail them, so a checker that passes everything cannot
stay green. K9a's v2 files are listed already; its merge takes this file as it is."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRE_KIT = frozenset({
    "core/mcpprobe_core.c", "core/mcpprobe_crc.c", "core/mcpprobe_req.c", "core/mcpprobe_ring.c", "core/mcpprobe_wire.c",
    "ctr/mcpprobe_ctr.c", "ctr/mcpprobe_ctr_fs.c",
})  # fmt: skip
KIT = frozenset({"core/mcpprobe_v2.c", "ctr/mcpprobe_v2_ctr.c", "ctr/mcpprobe_stdout.c", "core/mcpprobe_override.c", "ctr/mcpprobe_override_ctr.c", "core/mcpprobe_fring.c", "core/mcpprobe_snd.c", "ctr/mcpprobe_snd_ctr.c", "core/mcpprobe_sense.c", "ctr/mcpprobe_sense_ctr.c", "core/mcpprobe_feed.c", "ctr/mcpprobe_feed_ctr.c"})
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


# ---- K10-1e: the source greps (R6, IP-e 2 and 3, K10-0 review S4 and N3, N7) -------------------------------------------------------
# Each checker takes ``{tracked path: text}`` so a planted fixture can run it; the real tests feed it ``git ls-files`` of the trees.
CLOCK_TREES = ("kitapp", "debugprobe", "testapp")
SECURE_TREES = ("kitapp", "testapp", "debugprobe", "threeds_mcp")
SCAN_PY = "threeds_mcp/install/scan.py"  # names the secure-value and crypto calls to refuse them: the one skipped file
CLOCK_NAMES = ("PTMSYSM_SetUserTime", "PTMSETS_SetSystemTime", "CFG_SetConfigInfoBlk8", "CFG_UpdateConfigSavegame")
SECURE_HEADER_WORDS = ("08650140", "086600C0", "086700C4", "086E00C0", "086F0040", "08750180", "087600C0")  # R10.2a, scan.py's seven
SECURE_PATTERNS = (
    re.compile(r"SecureValue|SecureSave|SECURESAVE_"),  # case-sensitive, so prose does not count
    re.compile(r"\b0x0*(?:" + "|".join(w[1:] for w in SECURE_HEADER_WORDS) + r")\b", re.IGNORECASE),
    re.compile(r"IPC_MakeHeader\(0x0?8(?:6[5-7EeFf]|7[56])"),  # a hand-built call, whatever its counts
)
CRYPTO_PATTERNS = (
    re.compile(r"\"(?:DISA|DIFF)\""),  # the container magics as string literals; DISARM and DIFFERENT do not match
    re.compile(r"\b(?:psInit|psInitHandle|PS_EncryptDecryptAes|PS_EncryptSignDecryptVerifyAesCcm|PS_SignRsaSha256|PS_VerifyRsaSha256|aes_cmac)\b"),
    re.compile(r"(?<![\w:])ps:ps(?![\w:])"),
)  # every PS_ name above is declared in libctru's services/ps.h
AM_ALLOWED_WORDS = frozenset({0x000600C0, 0x00030084})  # GetTitleExtDataId (am.c:144) and GetTitleInfo (am.c:93); K10-2b confirms the second
AM_PLAIN = (re.compile(r"\bamInit\b"), re.compile(r'"am:net"'), re.compile(r'"am:sys"'))
AM_FILE = re.compile(r'"am:u"|\bamHandle\b|\bAM_[A-Z]\w*\(')  # a file that talks to AM: every IPC header in it must be an allowed one
IPC_CALL = re.compile(r"IPC_MakeHeader\(")
IPC_ARGS = re.compile(r"IPC_MakeHeader\(\s*(0x[0-9a-fA-F]+|\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)")


def tracked_texts(root: Path, trees: tuple[str, ...], skip: tuple[str, ...] = ()) -> dict[str, str]:
    """The text of each tracked non-binary file under ``trees`` (``git ls-files``: build trees and vendored copies give no hit)."""
    out = subprocess.run(["git", "ls-files", "-z", "--", *trees], cwd=root, capture_output=True, check=True, timeout=60).stdout
    texts: dict[str, str] = {}
    for name in out.decode("utf-8", "replace").split("\0"):
        path = root / name
        if not name or name in skip or not path.is_file():
            continue
        raw = path.read_bytes()
        if b"\0" not in raw[:8192]:
            texts[name] = raw.decode("utf-8", "replace")
    return texts


def pattern_hits(texts: dict[str, str], patterns: tuple[re.Pattern[str], ...], skip: tuple[str, ...] = ()) -> list[str]:
    """``file:line: text`` for each line a pattern matches in any file not skipped (a test tree is never read)."""
    hits = []
    for name, text in sorted(texts.items()):
        if name in skip or name.startswith("tests/"):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if any(p.search(line) for p in patterns):
                hits.append(f"{name}:{number}: {line.strip()}")
    return hits


def am_hits(texts: dict[str, str]) -> list[str]:
    """S4: ``amInit``, ``"am:net"``, ``"am:sys"`` anywhere; in a file that talks to AM, any ``IPC_MakeHeader`` that is not one of the two allowed."""
    hits = pattern_hits(texts, AM_PLAIN)
    for name, text in sorted(texts.items()):
        if name.startswith("tests/") or not AM_FILE.search(text):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for _ in IPC_CALL.finditer(line):
                found = IPC_ARGS.search(line)
                word = (int(found[1], 0) << 16 | int(found[2]) << 6 | int(found[3])) if found else None
                if word not in AM_ALLOWED_WORDS:  # a header with non-literal arguments cannot be proved allowed
                    hits.append(f"{name}:{number}: {line.strip()}")
    return sorted(set(hits))


def test_no_clock_calls() -> None:
    """R6: no kit, probe or test-app source calls a clock or console-settings writer."""
    texts = tracked_texts(ROOT, CLOCK_TREES)
    assert texts  # the trees exist and are tracked
    assert pattern_hits(texts, (re.compile("|".join(CLOCK_NAMES)),)) == []


def test_no_secure_value_calls() -> None:
    """IP-e 3, B2, N7: no secure-value or secure-save call, by name or by IPC header word, in tracked source."""
    texts = tracked_texts(ROOT, SECURE_TREES, skip=(SCAN_PY,))
    assert texts
    assert pattern_hits(texts, SECURE_PATTERNS, skip=(SCAN_PY,)) == []


def test_no_save_crypto() -> None:
    """IP-e 2: no save cryptography and no raw save container (DISA/DIFF literals, PS calls, ``ps:ps``, ``aes_cmac``)."""
    texts = tracked_texts(ROOT, SECURE_TREES, skip=(SCAN_PY,))
    assert texts
    assert pattern_hits(texts, CRYPTO_PATTERNS, skip=(SCAN_PY,)) == []


def test_no_am_init_and_only_two_am_commands() -> None:
    """S4: the kit opens AM by ``srvGetServiceHandle(&h, "am:u")`` and sends only its two commands."""
    assert am_hits(tracked_texts(ROOT, ("kitapp", "testapp", "debugprobe"))) == []


def test_the_source_greps_fail_their_fixtures() -> None:
    """R13: each grep fails a planted file, and passes the near misses and the one skipped file."""
    clock = (re.compile("|".join(CLOCK_NAMES)),)
    for name in CLOCK_NAMES:
        assert pattern_hits({"kitapp/a.c": f"x = {name}(1);\n"}, clock) == [f"kitapp/a.c:1: x = {name}(1);"]
    assert pattern_hits({"kitapp/a.c": "PTMSYSM_GetUserTime(); // fine\n"}, clock) == []
    secure = {
        "name": "FSUSER_SetSaveDataSecureValue(0);", "save": "int SecureSave;", "const": "SECURESAVE_ACTION_DELETE",
        "word": "u32 h = 0x08650140;", "short": "u32 h = 0x8650140;", "lower": "u32 h = 0x086e00c0;",
        "made": "c[0] = IPC_MakeHeader(0x875,1,2);", "made2": "IPC_MakeHeader(0x086F,9,9)",
    }  # fmt: skip
    for label, text in secure.items():
        assert pattern_hits({f"threeds_mcp/{label}.c": text + "\n"}, SECURE_PATTERNS) != [], label
    assert pattern_hits({"kitapp/ok.c": "// secure value talk\nIPC_MakeHeader(0x6,3,0); u32 w = 0x08650141;\n"}, SECURE_PATTERNS) == []
    assert pattern_hits({SCAN_PY: "0x08650140 SecureValue"}, SECURE_PATTERNS, skip=(SCAN_PY,)) == []
    assert pattern_hits({"tests/t.py": "SecureValue"}, SECURE_PATTERNS) == []  # no tests/ tree is read
    crypto = {
        "disa": 'memcmp(b, "DISA", 4);', "diff": 'm = "DIFF";', "ps": "psInit();", "psh": "psInitHandle(h);", "aes": "PS_EncryptDecryptAes(0);",
        "ccm": "PS_EncryptSignDecryptVerifyAesCcm(0);", "rsa": "PS_SignRsaSha256(0);", "svc": 'srvGetServiceHandle(&h, "ps:ps");', "cmac": "aes_cmac(k);",
    }  # fmt: skip
    for label, text in crypto.items():
        assert pattern_hits({f"kitapp/{label}.c": text + "\n"}, CRYPTO_PATTERNS) != [], label
    assert pattern_hits({"kitapp/ok.c": "DISARM(); DIFFERENT(); psExit(); // DISA DIFF\n"}, CRYPTO_PATTERNS) == []
    assert pattern_hits({SCAN_PY: '"ps:ps" aes_cmac'}, CRYPTO_PATTERNS, skip=(SCAN_PY,)) == []
    am_file = 'srvGetServiceHandle(&h, "am:u");\n'
    for label, text in {"init": "amInit();", "net": 'x = "am:net";', "sys": 'x = "am:sys";'}.items():
        assert am_hits({f"kitapp/{label}.c": text + "\n"}) != [], label
    assert am_hits({"kitapp/am.c": am_file + "c[0] = IPC_MakeHeader(0x6,3,0);\nc[0] = IPC_MakeHeader(0x3,2,4);\n"}) == []
    assert am_hits({"kitapp/am.c": am_file + "c[0] = IPC_MakeHeader(0x7,2,0);\n"}) != []  # AM_GetTitleCount-like: not allowed
    assert am_hits({"kitapp/am.c": am_file + "c[0] = IPC_MakeHeader(cmd,3,0);\n"}) != []  # not literal: cannot be proved allowed
    assert am_hits({"kitapp/plg.c": "c[0] = IPC_MakeHeader(0x7,2,0);\n"}) == []  # a file with no AM in it may build other headers
