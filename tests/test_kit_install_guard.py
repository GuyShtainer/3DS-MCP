"""K10-3b step 4: the install guard (KIT-PLAN R5.1) and the line check of ``kitapp/REVIEWED-HASHES.txt`` (S7).

The tool test runs the real ``n3ds_title_install`` over a runner that fails the test if it is touched: the guard answers before
the link, so no byte can have been sent.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.cia import make_cia, sd_title
from tests.fakes.screens import make_screen_rig
from threeds_mcp.install import kit_guard
from threeds_mcp.install.cia import install_facts
from threeds_mcp.install.kit_guard import HASHES_FILE, REVIEWS_DIR, check_install, check_review_files, load_reviewed, parse_lines
from threeds_mcp.install.link_tools import TitleManifest, build_link_title_tools
from threeds_mcp.server.fixlines import FIX_LINES
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

KIT_ID = sd_title(7)  # a made-up id
SHA = "a" * 64
COMMIT = "0123abc"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class UntouchedRunner:
    """Any use of the link is a failure of the guard's promise: nothing is sent before the guard answers."""

    def __init__(self) -> None:
        self.touched = 0

    async def decide(self, *args, **kwargs):
        self.touched += 1
        raise RuntimeError("the guard let an install through to the link")


def rig(tmp_path: Path, *, reviewed: frozenset[str], kit_id: int | None = KIT_ID):
    runner = UntouchedRunner()
    manifest = TitleManifest("kitapp", KIT_ID, "title_list", "digest-kit", 0)
    specs = build_link_title_tools(runner, SimpleNamespace(), manifest_of=lambda app: manifest if app == "kitapp" else None,
                                   kit_title_id=kit_id, reviewed_hashes=lambda: reviewed)
    return make_screen_rig(tmp_path, extra_specs=specs), runner


def cia(tmp_path: Path, tid: int = KIT_ID) -> tuple[str, str]:
    path = tmp_path / "k.cia"
    data = make_cia(tid, pad=100)
    path.write_bytes(data)
    return str(path), hashlib.sha256(data).hexdigest()


# ---- the guard on the install path ---------------------------------------------------------------------------------------------------
async def test_an_unreviewed_hash_over_the_kit_title_is_refused_before_any_byte_is_sent(isolated_env, tmp_path):
    path, sha = cia(tmp_path)
    r, runner = rig(tmp_path, reviewed=frozenset({SHA}))
    text = await r.text("n3ds_title_install", path=path, app="kitapp")
    assert text.startswith("REFUSED kit_hash_unreviewed"), text
    assert sha[:12] in text and "REVIEWED-HASHES" in text and "nothing was sent" in text
    assert runner.touched == 0 and r.guard.confirms == []


async def test_an_empty_reviewed_list_refuses_every_kit_install(isolated_env, tmp_path):
    path, _ = cia(tmp_path)
    r, runner = rig(tmp_path, reviewed=frozenset())
    assert (await r.text("n3ds_title_install", path=path, app="kitapp")).startswith("REFUSED kit_hash_unreviewed")
    assert runner.touched == 0


async def test_a_reviewed_hash_passes_to_the_next_check(isolated_env, tmp_path):
    path, sha = cia(tmp_path)
    r, runner = rig(tmp_path, reviewed=frozenset({sha}))
    try:
        text = await r.text("n3ds_title_install", path=path, app="kitapp")
    except RuntimeError as exc:
        text = str(exc)
    assert "kit_hash_unreviewed" not in text
    assert runner.touched == 1, "the install went on to the link check"


async def test_another_title_is_not_the_guards_business(isolated_env, tmp_path):
    other = sd_title(8)
    path, _ = cia(tmp_path, other)
    runner = UntouchedRunner()
    specs = build_link_title_tools(runner, SimpleNamespace(), manifest_of=lambda app: TitleManifest(app, other, "title_list", "d", 0),
                                   kit_title_id=KIT_ID, reviewed_hashes=lambda: frozenset())
    r = make_screen_rig(tmp_path, extra_specs=specs)
    try:
        text = await r.text("n3ds_title_install", path=path, app="other")
    except RuntimeError as exc:
        text = str(exc)
    assert "kit_hash_unreviewed" not in text and runner.touched == 1


def test_the_guard_checks_the_hash_of_the_bytes_it_reads():
    data = make_cia(KIT_ID, pad=10)
    facts = install_facts(data)
    assert facts.sha256 == hashlib.sha256(data).hexdigest()
    assert check_install(KIT_ID, facts.sha256, kit_title_id=KIT_ID, reviewed=[facts.sha256]) is None
    assert check_install(KIT_ID, facts.sha256.upper(), kit_title_id=KIT_ID, reviewed=[facts.sha256]) is None
    assert check_install(KIT_ID, facts.sha256, kit_title_id=KIT_ID, reviewed=[SHA]) is not None


def test_the_module_default_reads_the_tracked_file_and_an_unset_kit_id_guards_nothing(monkeypatch):
    monkeypatch.setattr(kit_guard, "KIT_TITLE_ID", KIT_ID)
    assert check_install(KIT_ID, SHA) is not None  # the tracked file holds no hash yet
    monkeypatch.setattr(kit_guard, "KIT_TITLE_ID", None)
    assert check_install(KIT_ID, SHA) is None


def test_the_default_kit_title_id_is_the_makefiles_unique_id():
    """K10-FIX ruling 1: the guard is armed in production, and its id cannot drift from kitapp/Makefile's unique id."""
    makefile = (kit_guard.REPO / "kitapp" / "Makefile").read_text(encoding="ascii")
    unique = int(re.search(r"^APP_UNIQUE_ID\s*:?=\s*(0x[0-9A-Fa-f]+)", makefile, re.M).group(1), 16)
    assert kit_guard.KIT_TITLE_ID == 0x0004000000000000 | (unique << 8)
    assert check_install(kit_guard.KIT_TITLE_ID, SHA) is not None, "an unreviewed build of the kit's id is refused by default"


def test_the_reason_has_one_refused_fix_line_and_the_tool_declares_it():
    assert FIX_LINES[Reason.KIT_HASH_UNREVIEWED][0].endswith(".")
    specs = build_link_title_tools(UntouchedRunner(), SimpleNamespace())
    assert Reason.KIT_HASH_UNREVIEWED in next(s for s in specs if s.name == "n3ds_title_install").reasons


# ---- the file and its line format ------------------------------------------------------------------------------------------------------
def test_the_tracked_file_is_in_the_format_and_holds_only_the_reviewed_builds():
    """K10-HASH7: the FIX7 build (d59f7527) is the one reviewed line; a new line comes only with its own review's commit."""
    rows = parse_lines(HASHES_FILE.read_text(encoding="ascii"))
    assert [r.review_file for r in rows] == ["KIT-K10-HASH7.md"], "a new line comes only with its own review's commit"
    assert load_reviewed() == frozenset({"2bc410779fe53d1234dccec2714b6dead56cd132517b9c1449d3fc17dceae9d0"})


@pytest.mark.parametrize(
    "line",
    [
        f"{SHA} {COMMIT} build1",  # three fields
        f"{SHA} {COMMIT} build1 R.md extra",
        f"{'A' * 64} {COMMIT} build1 R.md",  # upper case
        f"{'a' * 63} {COMMIT} build1 R.md",
        f"{SHA} nothex build1 R.md",
        f"{SHA}  {COMMIT} build1 R.md",  # two spaces
        f"{SHA} {COMMIT} build1 ../R.md",
        f"{SHA} {COMMIT} build1 R.txt",
    ],
)
def test_a_line_not_in_the_four_field_format_is_refused(line):
    with pytest.raises(ValueError, match="line 1"):
        parse_lines(line + "\n")


def test_comments_and_blank_lines_are_skipped_and_a_good_line_parses():
    rows = parse_lines(f"# note\n\n{SHA} {COMMIT} build-1 K10-REVIEW.md\n")
    assert [tuple(r) for r in rows] == [(SHA, COMMIT, "build-1", "K10-REVIEW.md")]


def test_a_bad_file_reviews_nothing(tmp_path):
    good = f"{SHA} {COMMIT} b R.md\n"
    path = tmp_path / "h.txt"
    path.write_text(good, encoding="ascii")
    assert load_reviewed(path) == frozenset({SHA})
    path.write_text(good + "garbage\n", encoding="ascii")
    assert load_reviewed(path) == frozenset(), "one bad line fails the whole file closed"
    assert load_reviewed(tmp_path / "missing.txt") == frozenset()


# ---- S7: every line's review file names it ---------------------------------------------------------------------------------------------
def review(reviews: Path, name: str = "R.md", *, sha: str = SHA, scan: bool = True, rsf: bool = True) -> None:
    lines = ["# review", f"build sha256 {sha}"]
    lines += ["C10 scan: no secure-value hit"] * scan + ["test_kitapp_rsf: passed"] * rsf
    reviews.mkdir(exist_ok=True)
    (reviews / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def row(name: str = "R.md", sha: str = SHA):
    return parse_lines(f"{sha} {COMMIT} b {name}\n")


def test_a_line_whose_review_file_names_it_has_no_fault(tmp_path):
    review(tmp_path)
    assert check_review_files(row(), tmp_path) == []


def test_a_line_without_a_review_file_is_a_fault(tmp_path):
    assert any("is not under" in f for f in check_review_files(row("Nope.md"), tmp_path))


@pytest.mark.parametrize(("kw", "needle"), [({"sha": "b" * 64}, "does not hold the SHA-256"), ({"scan": False}, "C10 scan"), ({"rsf": False}, "test_kitapp_rsf")])
def test_a_review_file_missing_a_required_fact_is_a_fault(tmp_path, kw, needle):
    review(tmp_path, **kw)
    faults = check_review_files(row(), tmp_path)
    assert faults and needle in " ".join(faults)


def test_a_required_line_inside_another_line_does_not_count(tmp_path):
    (tmp_path).mkdir(exist_ok=True)
    (tmp_path / "R.md").write_text(f"{SHA}\nthe line C10 scan: no secure-value hit was not printed\ntest_kitapp_rsf: passed\n", encoding="utf-8")
    assert any("C10 scan" in f for f in check_review_files(row(), tmp_path))


@pytest.mark.notes
def test_every_line_of_the_tracked_file_has_its_review_file():
    faults = check_review_files(parse_lines(HASHES_FILE.read_text(encoding="ascii")), REVIEWS_DIR)
    assert faults == [], faults
