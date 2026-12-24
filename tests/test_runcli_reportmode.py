"""T22 and T11c (B4 RP): report mode reads finished run folders only; no guard, no socket, no lock, no TTY.

Fakes only: a loader with a listing, and run folders written by hand in the shape ``results.json`` and
``recipe/recipe.sha256`` have."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from threeds_mcp.recipes.loader import LoadedRecipe, LoadEntry
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.runcli.codes import Verdict
from threeds_mcp.runcli.exitcode import exit_code
from threeds_mcp.runcli.report import write_junit, write_markdown
from threeds_mcp.runcli.reportmode import ReportRefused, report_runs, report_runs_with_sha
from threeds_mcp.runcli.scrub import Scrub

SECRET_DIR = "/zz-private-folder/recipes"
LOCAL_APP = "zzlocalapp"  # a stand-in for a local-only app slug
ADDR = "10.9.8.7"  # planted fake value the scrubber must remove; public-check: allow


def _data(app: str, name: str) -> bytes:
    return f"{app}/{name}".encode()


def _sha(app: str, name: str) -> str:
    return hashlib.sha256(_data(app, name)).hexdigest()


class FakeLoader:
    def __init__(self, rows: list[tuple[str, str, str, str]]) -> None:
        self.rows = rows  # (app, name, source, status)

    def listing(self) -> list[LoadEntry]:
        return [LoadEntry(a, n, s, f"{SECRET_DIR}/{a}/{n}.toml", st) for a, n, s, st in self.rows]

    def find(self, app: str, name: str) -> LoadedRecipe:
        src = next(s for a, n, s, _ in self.rows if (a, n) == (app, name))
        return LoadedRecipe(app, name, src, f"{SECRET_DIR}/{app}/{name}.toml", None, _data(app, name), _sha(app, name))  # type: ignore[arg-type]


ROWS = [
    ("testapp", "look", "repo", "ok"),
    ("testapp", "fail", "repo", "ok"),
    (LOCAL_APP, "secretname", "state", "ok"),
]


def _run(root: Path, name: str, *, verdict: str | None = "PASS", sha: str | None = None, why: str = "",
         steps: tuple[tuple[str, str], ...] = (), results: bool = True, end: dict | bool | None = None) -> Path:
    folder = root / name
    (folder / "recipe").mkdir(parents=True)
    if sha is not None:
        (folder / "recipe" / "recipe.sha256").write_text(f"{sha}  x.toml\n")
    (folder / "recipe" / "summary.json").write_text(json.dumps({"why": why, "verdict": verdict}))
    if results:
        doc = {"schema": 1, "build_id": "0123456789abcdef0123", "route": "recipe", "tags": [], "counters": {}, "shots": [],
               "steps": [{"name": n, "verdict": v, "tags": []} for n, v in steps]}
        if verdict is not None:
            doc["verdict"] = verdict
        (folder / "results.json").write_text(json.dumps(doc))
        if end is not False:  # every real run closes through RunStore.end: the transcript's last line is the end line
            _end_line(folder, end)
    return folder


def _end_line(folder: Path, summary: dict | None = None) -> None:
    clean = {"calls": 2, "unknown": 0, "latch_history": [], "first_latch": None, **(summary or {})}
    (folder / "transcript.jsonl").write_text(json.dumps({"event": "start"}) + "\n" + json.dumps({"event": "end", "verdict": "PASS", "summary": clean}) + "\n")


def _snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    out = tmp_path / "runs"
    out.mkdir()
    return out


def test_two_finished_runs_make_reports_with_no_socket_and_claudecode_set(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T22: socket.socket raises, CLAUDECODE=1, no TTY: both runs read, valid reports written, run folders untouched."""
    _run(root, "20261215-look", sha=_sha("testapp", "look"), steps=(("s1", "OK"),))
    _run(root, "20261215-fail", verdict="FAIL", sha=_sha("testapp", "fail"), why="expect_screen did not match",
         steps=(("s1", "OK"), ("s2", "FAILED")))
    monkeypatch.setenv("CLAUDECODE", "1")

    def no_socket(*_a: object, **_k: object) -> None:
        raise AssertionError("report mode opened a socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    before = _snapshot(root)
    got = report_runs(["20261215-look", "20261215-fail"], root, FakeLoader(ROWS))
    assert [(o.label, o.verdict) for o in got] == [("testapp/look", Verdict.PASS), ("testapp/fail", Verdict.FAIL)]
    assert got[1].step == 1 and got[0].step == -1
    assert got[0].build == "0123456789abcdef0123" and got[0].diff in (None, {}, ())
    code = exit_code(got, allow_unproven=False, fail_on_diff=False, refused_before_run=False, runner_error=False, interrupted=False)
    assert code == 1
    scrub = Scrub("", "", [LOCAL_APP, "secretname"])
    junit, md = tmp_path / "r.xml", tmp_path / "r.md"
    write_junit(junit, got, scrub, mode="report")
    write_markdown(md, got, scrub, mode="report", batch_id="20261215T100000Z-report", exit_code=code)
    suite = ET.parse(junit).getroot()
    assert suite.get("name") == "3ds-mcp run (report)" and suite.get("tests") == "2" and suite.get("failures") == "1"
    assert "testapp/look" in md.read_text()
    assert _snapshot(root) == before  # nothing written into any run folder, nothing new under the runs root


@pytest.mark.parametrize("bad", ["_batches", ".hidden", "../runs", "a/b", "", "nope-not-here"])
def test_an_unknown_or_unsafe_name_is_refused_before_anything_is_read(root: Path, bad: str) -> None:
    _run(root, "20261215-look", sha=_sha("testapp", "look"))
    (root / "_batches").mkdir()
    with pytest.raises(ReportRefused) as err:
        report_runs(["20261215-look", bad], root, FakeLoader(ROWS))
    assert err.value.exit_code == 2
    assert SECRET_DIR not in str(err.value)


def test_no_name_is_refused(root: Path) -> None:
    with pytest.raises(ReportRefused):
        report_runs([], root, FakeLoader(ROWS))


def test_a_folder_with_no_results_is_not_run_and_exit_4(root: Path) -> None:
    _run(root, "20261215-open", sha=_sha("testapp", "look"), results=False)
    got = report_runs(["20261215-open"], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.NOT_RUN and got[0].cause == "no results"
    assert exit_code(got, allow_unproven=False, fail_on_diff=False, refused_before_run=False, runner_error=False, interrupted=False) == 4


def test_a_broken_results_file_is_not_run(root: Path) -> None:
    folder = _run(root, "20261215-broken", sha=_sha("testapp", "look"))
    (folder / "results.json").write_text("{not json")
    assert report_runs(["20261215-broken"], root, FakeLoader(ROWS))[0].verdict is Verdict.NOT_RUN


def test_a_results_file_with_no_known_verdict_is_not_run(root: Path) -> None:
    _run(root, "20261215-nov", verdict=None, sha=_sha("testapp", "look"))
    _run(root, "20261215-odd", verdict="MAYBE", sha=_sha("testapp", "look"))
    got = report_runs(["20261215-nov", "20261215-odd"], root, FakeLoader(ROWS))
    assert [o.verdict for o in got] == [Verdict.NOT_RUN, Verdict.NOT_RUN]


@pytest.mark.parametrize("word", ["PASS", "FAIL", "UNPROVEN", "UNKNOWN"])
def test_each_verdict_word_maps_to_its_verdict(root: Path, word: str) -> None:
    _run(root, "20261215-v", verdict=word, sha=_sha("testapp", "look"))
    assert report_runs(["20261215-v"], root, FakeLoader(ROWS))[0].verdict is Verdict[word]


def test_unknown_is_never_weakened_by_a_matching_pass(root: Path) -> None:
    _run(root, "20261215-a", verdict="PASS", sha=_sha("testapp", "look"))
    _run(root, "20261215-b", verdict="UNKNOWN", sha=_sha("testapp", "look"))
    got = report_runs(["20261215-a", "20261215-b"], root, FakeLoader(ROWS))
    assert exit_code(got, allow_unproven=True, fail_on_diff=False, refused_before_run=False, runner_error=False, interrupted=False) == 3


def test_a_local_run_is_labelled_by_hash_and_its_folder_and_app_never_appear(root: Path, tmp_path: Path) -> None:
    """T11c: a local recipe's folder name (app slug inside) never appears; the label is local/<sha8>."""
    folder_name = f"20261215-{LOCAL_APP}-secretname"
    sha = _sha(LOCAL_APP, "secretname")
    _run(root, folder_name, verdict="FAIL", sha=sha, why=f"{LOCAL_APP} broke at {ADDR}")
    got = report_runs([folder_name], root, FakeLoader(ROWS))
    assert got[0].label == f"local/{sha[:8]}" and got[0].source != "repo"
    assert got[0].run_public == "local-run-1"
    scrub = Scrub("", "", [LOCAL_APP, "secretname"])
    junit, md = tmp_path / "r.xml", tmp_path / "r.md"
    write_junit(junit, got, scrub, mode="report")
    write_markdown(md, got, scrub, mode="report", batch_id="20261215T100000Z-report", exit_code=1)
    for text in (junit.read_text(), md.read_text()):
        assert LOCAL_APP not in text and "secretname" not in text and ADDR not in text and folder_name not in text
        assert f"local/{sha[:8]}" in text


def test_a_run_with_no_recipe_record_or_no_match_is_local_by_hash_never_by_folder(root: Path) -> None:
    _run(root, "20261215-aaa", sha=None)
    _run(root, "20261215-bbb", sha="ab" * 32)
    got = report_runs(["20261215-aaa", "20261215-bbb"], root, FakeLoader(ROWS))
    assert got[1].label == "local/" + "ab" * 4
    assert got[0].label.startswith("local/") and "20261215" not in got[0].label
    assert [o.run_public for o in got] == ["local-run-1", "local-run-2"]


def test_a_repo_run_keeps_its_label_key_and_text_but_a_local_run_has_none(root: Path) -> None:
    _run(root, "20261215-look", verdict="UNPROVEN", sha=_sha("testapp", "look"), why="build not identified")
    _run(root, "20261215-loc", verdict="UNPROVEN", sha=_sha(LOCAL_APP, "secretname"), why="private words")
    repo, local = report_runs(["20261215-look", "20261215-loc"], root, FakeLoader(ROWS))
    assert repo.key == "testapp/look" and repo.source == "repo" and repo.detail == "build not identified"
    assert local.reason == "" and local.cause == "" and local.detail == ""


def test_the_sha_map_names_every_key_for_the_batch_index(root: Path) -> None:
    _run(root, "20261215-look", sha=_sha("testapp", "look"))
    _run(root, "20261215-x", sha="cd" * 32)
    outcomes, shas = report_runs_with_sha(["20261215-look", "20261215-x"], root, FakeLoader(ROWS))
    assert shas == {"testapp/look": _sha("testapp", "look"), outcomes[1].key: "cd" * 32}
    assert outcomes[0].run_private == "20261215-look"


def test_a_loader_that_cannot_read_a_recipe_does_not_stop_the_report(root: Path) -> None:
    class Failing(FakeLoader):
        def find(self, app: str, name: str) -> LoadedRecipe:
            raise RecipeError("recipe_unreadable", "x")  # type: ignore[call-arg]

    _run(root, "20261215-look", sha=_sha("testapp", "look"))
    assert report_runs(["20261215-look"], root, Failing(ROWS))[0].label.startswith("local/")


def test_a_symlinked_results_file_is_not_followed(root: Path, tmp_path: Path) -> None:
    folder = _run(root, "20261215-link", sha=_sha("testapp", "look"))
    target = tmp_path / "elsewhere.json"
    target.write_bytes((folder / "results.json").read_bytes())
    (folder / "results.json").unlink()
    os.symlink(target, folder / "results.json")
    assert report_runs(["20261215-link"], root, FakeLoader(ROWS))[0].verdict is Verdict.NOT_RUN


@pytest.mark.parametrize(
    ("events", "latched"),
    [(0, False), (1, True), (-1, True), (True, True), (None, False)],
    ids=["0", "1", "not known", "a bool", "an older line"],
)
def test_p5_only_a_latch_history_that_did_not_grow_is_not_latched(root: Path, events: object, latched: bool) -> None:
    """Red when the key is not read (1, -1), a bool passes for a number (True), or an older line is judged."""
    end = {"in_flight_at_end": 0, "latch_at_end": "", **({} if events is None else {"latch_events": events})}
    _run(root, "20261215-look", sha=_sha("testapp", "look"), steps=(("s1", "OK"),), end=end)
    got = report_runs(["20261215-look"], root, FakeLoader(ROWS))
    assert (got[0].verdict != Verdict.PASS) is latched, got
