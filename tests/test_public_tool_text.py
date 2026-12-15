"""The public tool text (kit-ipb, KIT-PLAN section 2.IPB commit 1; IP revision 2, S2).

The text a client sees in ``tools/list`` is public text. Every ``ToolSpec`` is built with every switch on (the registry's
``active`` filter, which hides a tool until its flag is cleared, is lifted here), served the way the server serves it
(``description or fn.__doc__``, plus each argument's description from the tool's schema), and checked:

* the word half: no word from ``tools/public_check.sh`` section 4 (parsed out of the script, so one list rules both),
  case-blind and whole-word as the script matches; a backquoted ``/luma/`` path is stripped first (Luma's folder name is
  not ours to change); ``ALLOWED`` is the reviewed per-tool, per-word allow list and it starts empty;
* the names half: no publisher or platform-holder name (``HOLDER_NAMES``: never a game), and no tool name, argument
  name or recipe step kind that matches R15 IP4's ``online|multiplayer|...`` words;
* the effect-tool list: each tool's text ends with R15 IP4's offline sentence (a later effect lane adds its tools);
* no tool text names a code-list or patch site (R14b (k)'s words).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from threeds_mcp.config import ConsoleConfig, write_console_config
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.groups import TOOL_GROUP
from threeds_mcp.server.groups import TOOL_GROUP
from threeds_mcp.server.wiring import build_wiring

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
IDENT = ServerIdentity(4711, "test", "KQZT")

OFFLINE_SENTENCE = "For offline use on your own console, with software you own."
# R15 IP4's effect tools: each served text ends with the offline sentence. A later effect lane (K19, K11, K20) adds its own
# tools here in its first commit.
EFFECT_TOOLS = ("n3ds_break", "n3ds_watchpoint", "n3ds_plugin_run", "n3ds_mod_run")

# Publisher and platform-holder names only, never a game (a game's name would itself be the thing this list keeps out).
HOLDER_NAMES = ("nintendo", "game freak", "creatures inc", "the pokemon company", "sega", "capcom", "konami",
                "bandai namco", "square enix", "sony", "playstation", "microsoft", "xbox")  # fmt: skip

# The reviewed allow list: tool name -> the banned words its text may still hold. It starts empty; an entry is a review item.
# TOOL_GROUP's entries for tools Phase 2 will add: listed, not built (the same set tests/test_tool_groups.py pins).
PHASE_2_NOT_BUILT = frozenset({"n3ds_install_cia", "n3ds_close", "n3ds_return_to", "n3ds_nsa_cleanup"})

ALLOWED: dict[str, frozenset[str]] = {}

ONLINE_WORDS = re.compile(r"online|multiplayer|matchmak|trade|leaderboard|netplay|friend", re.IGNORECASE)
# R14b (k)'s words: a code-list or patch URL, and the bare names of such sites
SITE_URL = re.compile(r"(https?|ftp)://\S*(cheat|codes?list|gateshark|actionreplay|patch(es)?db|romhack)", re.IGNORECASE)
SITE_WORDS = re.compile(r"(^|[^A-Za-z0-9_])(gateshark|actionreplay|patchesdb|romhack|codes?list)([^A-Za-z0-9_]|$)", re.IGNORECASE)
LUMA_PATH = re.compile(r"`/luma/[^`\s]*`")  # a path has no spaces: a spaced span is prose and stays checked


def banned_pattern() -> re.Pattern[str]:
    """Section 4's word list, parsed out of ``tools/public_check.sh`` (its ``words=`` lines), as the script matches it."""
    parts: list[str] = []
    lines = (ROOT / "tools" / "public_check.sh").read_text(encoding="utf-8").splitlines()
    for line in lines:
        first = re.fullmatch(r"words='([^']+)'", line)
        more = re.fullmatch(r'words="\$words\|([^"]+)"', line)
        if first:
            parts.append(first.group(1))
        elif more:
            parts.append(more.group(1))
    assert len(parts) >= 2, "the words= lines of tools/public_check.sh were not found"
    seen = sum(1 for ln in lines if ln.strip().startswith("words="))
    assert seen == len(parts), f"{seen} words= lines in tools/public_check.sh, but only {len(parts)} parsed (a changed form?)"
    return re.compile(r"(^|[^A-Za-z0-9_])(" + "|".join(parts) + r")([^A-Za-z0-9_]|$)", re.IGNORECASE)


def squash(text: str) -> str:
    """One line, single spaces: a phrase broken across a docstring's lines still matches."""
    return " ".join(text.split())


def banned_words_in(text: str) -> list[str]:
    """Every banned word in ``text`` once the backquoted ``/luma/`` paths are stripped (lower-cased, in order of appearance)."""
    stripped = " " + squash(LUMA_PATH.sub(" ", text)) + " "
    pattern = banned_pattern()
    found: list[str] = []
    position = 0
    while (match := pattern.search(stripped, position)) is not None:
        found.append(match.group(2).lower())
        position = match.end(2)
    return found


@dataclass(frozen=True)
class Served:
    name: str
    description: str
    arguments: dict[str, str]  # argument name -> its description ("" when it has none)


def _walk(schema: object, found: dict[str, str]) -> None:
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            for key, sub in props.items():
                found.setdefault(key, sub.get("description", "") if isinstance(sub, dict) else "")
        for value in schema.values():
            _walk(value, found)
    elif isinstance(schema, list):
        for item in schema:
            _walk(item, found)


_CACHE: list[Served] = []


async def served_tools() -> list[Served]:
    """Every tool of the real wiring, every switch on, as the SDK server lists it (``tools/list``)."""
    if _CACHE:
        return _CACHE

    async def no_neutral() -> int:
        raise AssertionError("no test here sends neutral")

    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    registry, _ = app.assemble_wiring(build_wiring(neutral=no_neutral), identity=IDENT)
    registry.active = lambda: list(registry._specs.values())  # type: ignore[method-assign]  # noqa: SLF001 - every flag on, every group
    out: list[Served] = []
    for tool in await registry.build_mcp().list_tools():
        arguments: dict[str, str] = {}
        _walk(tool.input_schema, arguments)
        out.append(Served(tool.name, tool.description or "", arguments))
    served = {t.name for t in out}
    assert served == set(TOOL_GROUP) - PHASE_2_NOT_BUILT, f"served tools differ from TOOL_GROUP: {sorted(served ^ set(TOOL_GROUP))}"
    _CACHE.extend(out)
    return out


def kinds_from_file() -> list[str]:
    lines = (ROOT / "tools" / "r14_kinds.txt").read_text(encoding="utf-8").splitlines()
    return [ln.strip().rstrip("*") for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


# ------------------------------------------------------------------------------------------------ the word half
async def test_no_tool_text_holds_a_banned_word():
    bad: list[str] = []
    for tool in await served_tools():
        texts = {"description": tool.description, **{f"argument {k}": v for k, v in tool.arguments.items()}}
        allowed = ALLOWED.get(tool.name, frozenset())
        for where, text in texts.items():
            for word in banned_words_in(text):
                if word not in allowed:
                    bad.append(f"{tool.name} ({where}): {word!r}")
    assert not bad, "banned words in served tool text:\n" + "\n".join(bad)


async def test_no_tool_or_argument_name_is_a_banned_word():
    bad = [f"{t.name}: {w!r}" for t in await served_tools() for name in (t.name, *t.arguments) for w in banned_words_in(name)
           if w not in ALLOWED.get(t.name, frozenset())]
    assert not bad, "banned words in served names:\n" + "\n".join(bad)


def test_the_allow_list_starts_empty():
    assert ALLOWED == {}, "an allow-list entry is a reviewed exception: it needs its own review line"


def test_the_word_list_is_the_scripts():
    pattern = banned_pattern()
    for word in ("backup", "ROMs", "dump", "dumped", "cheats", "unlock", "hacking", "save editor", "god mode"):
        assert pattern.search(f" {word} "), word
    assert not pattern.search(" the dumpster ")  # whole word, as the script matches it
    assert not pattern.search(" romance ")


def test_a_fixture_with_the_word_outside_backquotes_fails():
    assert banned_words_in("Read one crash dump from the card.") == ["dump"]
    assert banned_words_in("Luma's dumps are under /luma/dumps/arm11.") == ["dumps", "dumps"]
    assert banned_words_in("a `/luma/dumps/arm11` path and a dump") == ["dump"]
    assert banned_words_in("Read from\nBack\nups") == []  # a break inside one word is two words
    assert banned_words_in("play your\ngames") == ["play your games"]  # a broken phrase still matches


def test_a_fixture_with_only_the_backquoted_path_passes():
    assert banned_words_in("List the crash files in `/luma/dumps/arm11` and `/luma/dumps/arm9`, newest first.") == []
    assert banned_words_in("`/luma/dumps/arm11`") == []
    assert banned_words_in("`/other/dumps/arm11`") == ["dumps"]  # only a /luma/ path is stripped
    assert banned_words_in("`/luma/ keeps the dumps and backups`") == ["dumps", "backups"]  # a span with spaces is prose


# ------------------------------------------------------------------------------------------------ the names half
def test_the_holder_names_list_holds_no_game():
    assert HOLDER_NAMES == ("nintendo", "game freak", "creatures inc", "the pokemon company", "sega", "capcom", "konami",
                            "bandai namco", "square enix", "sony", "playstation", "microsoft", "xbox")  # a change is a review item
    assert "pokemon" not in HOLDER_NAMES  # a franchise and its games are not on this list


async def test_no_tool_text_names_a_publisher_or_platform_holder():
    bad: list[str] = []
    for tool in await served_tools():
        text = squash(" ".join([tool.name, tool.description, *tool.arguments, *tool.arguments.values()])).lower()
        bad += [f"{tool.name}: {n!r}" for n in HOLDER_NAMES if re.search(r"(^|[^a-z0-9])" + re.escape(n) + r"([^a-z0-9]|$)", text)]
    assert not bad, "publisher or platform-holder names in served text:\n" + "\n".join(bad)


async def test_no_tool_argument_or_step_kind_goes_online():
    """R15 IP4: no registered tool name, argument name or ``tools/r14_kinds.txt`` kind matches the online words."""
    bad = [f"{t.name}: {n!r}" for t in await served_tools() for n in (t.name, *t.arguments) if ONLINE_WORDS.search(n)]
    bad += [f"kind {k!r}" for k in kinds_from_file() if ONLINE_WORDS.search(k)]
    assert not bad, "online words in names:\n" + "\n".join(bad)


def test_the_online_words_catch_a_planted_name():
    assert ONLINE_WORDS.search("n3ds_Online_trade")
    assert ONLINE_WORDS.search("friend_list")
    assert not ONLINE_WORDS.search("n3ds_break")


# ------------------------------------------------------------------------------------------------ the effect tools
async def test_every_effect_tool_ends_with_the_offline_sentence():
    by_name = {t.name: t for t in await served_tools()}
    missing = [n for n in EFFECT_TOOLS if n not in by_name]
    assert not missing, f"effect tools not built: {missing}"
    bad = [n for n in EFFECT_TOOLS if not squash(by_name[n].description).endswith(OFFLINE_SENTENCE)]
    assert not bad, f"no offline sentence at the end of: {bad}"


def test_the_offline_sentence_check_sees_a_missing_or_misplaced_sentence():
    assert squash(f"Set a thing.\n    {OFFLINE_SENTENCE}\n    ").endswith(OFFLINE_SENTENCE)
    assert not squash(f"{OFFLINE_SENTENCE} Set a thing.").endswith(OFFLINE_SENTENCE)
    assert not squash("Set a thing.").endswith(OFFLINE_SENTENCE)


# ------------------------------------------------------------------------------------------------ code-list and patch sites
async def test_no_tool_text_names_a_code_list_or_patch_site():
    bad: list[str] = []
    for tool in await served_tools():
        for text in (tool.description, *tool.arguments.values()):
            if SITE_URL.search(text) or SITE_WORDS.search(squash(text)):
                bad.append(tool.name)
    assert not bad, f"a code-list or patch site is named in: {sorted(set(bad))}"


def test_the_site_check_catches_a_planted_site():
    assert SITE_URL.search("see https://example.org/" + "cheat" + "db/list")  # built here: the gate refuses the whole URL
    assert SITE_WORDS.search("fetch from gateshark now")
    assert not SITE_URL.search("see https://example.org/docs")
