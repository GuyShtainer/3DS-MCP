"""T18 (B4 plan section 6): the JUnit file parses, its counts match, and a write error leaves no partial file."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest

from threeds_mcp.runcli import report
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.report import ReportWriteError, write_junit, write_markdown
from threeds_mcp.runcli.scrub import Scrub


def _outcomes() -> list[Outcome]:
    def make(name: str, verdict: Verdict, **over: object) -> Outcome:
        return Outcome(key=f"app/{name}", label=f"app/{name}", source="repo", verdict=verdict,
                       run_public=f"run-{name}", seconds=1.5, **over)  # type: ignore[arg-type]

    return [
        make("a", Verdict.PASS), make("b", Verdict.FAIL, reason="internal", step=2),
        make("c", Verdict.UNPROVEN), make("d", Verdict.UNKNOWN, reason="latch_set"),
        make("e", Verdict.NOT_RUN, cause="lease"),
    ]


def _scrub() -> Scrub:
    return Scrub(host="", console_id="", known=[])


def test_the_junit_parses_and_its_counts_match(tmp_path: Path) -> None:
    path = tmp_path / "out.xml"
    write_junit(path, _outcomes(), _scrub(), mode="emulator")
    suite = ET.parse(path).getroot()
    assert suite.tag == "testsuite" and suite.get("name") == "3ds-mcp run (emulator)"
    cases = suite.findall("testcase")
    assert [c.get("name") for c in cases] == [f"app/{n}" for n in "abcde"]
    assert {c.get("classname") for c in cases} == {"3ds-mcp.emulator"}
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors"), suite.get("skipped")) == ("5", "1", "2", "1")
    assert len(suite.findall(".//failure")) == 1 and len(suite.findall(".//skipped")) == 1
    kinds = sorted(e.get("type") for e in suite.findall(".//error"))
    assert kinds == ["NOT_RUN", "UNKNOWN"]
    assert cases[1].find("failure").get("message") == "FAIL: internal"  # type: ignore[union-attr]
    props = {p.get("name"): p.get("value") for p in cases[1].findall("properties/property")}
    assert props["verdict"] == "FAIL" and props["step"] == "2" and props["run"] == "run-b" and props["mode"] == "emulator"


def test_a_write_error_gives_exit_4_and_leaves_no_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "out.xml"
    path.write_text("old", encoding="utf-8")

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(ReportWriteError) as err:
        write_junit(path, _outcomes(), _scrub(), mode="hardware")
    assert err.value.exit_code == 4
    assert path.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["out.xml"]


def test_a_missing_folder_gives_exit_4(tmp_path: Path) -> None:
    with pytest.raises(ReportWriteError) as err:
        write_markdown(tmp_path / "nope" / "r.md", _outcomes(), _scrub(), mode="report", batch_id="b", exit_code=0)
    assert err.value.exit_code == 4
    assert report.ReportWriteError.exit_code == 4


def test_the_markdown_has_header_rows_and_the_fixed_lines(tmp_path: Path) -> None:
    path = tmp_path / "r.md"
    write_markdown(path, _outcomes(), _scrub(), mode="emulator", batch_id="B1", exit_code=1, catalog="the bundled list")
    text = path.read_text(encoding="utf-8")
    assert "B1" in text and "emulator" in text and "exit code: 1" in text
    assert text.count("| app/") == 5
    assert "Not judged" in text and "the bundled list" in text
    assert "Run folders are private; open them with n3ds_run_diff." in text
    write_markdown(path, _outcomes(), _scrub(), mode="hardware", batch_id="B2", exit_code=0)
    assert "Not judged" not in path.read_text(encoding="utf-8")


def test_a_manifest_nobody_accepted_is_named_in_both_reports_and_only_for_its_own_recipe(tmp_path: Path) -> None:
    first, *rest = _outcomes()
    outcomes = [replace(first, unaccepted=True), *rest]
    write_junit(tmp_path / "o.xml", outcomes, _scrub(), mode="emulator")
    write_markdown(tmp_path / "o.md", outcomes, _scrub(), mode="emulator", batch_id="b1", exit_code=0)
    cases = ET.parse(tmp_path / "o.xml").getroot().findall("testcase")
    named = [[p.get("value") for p in c.findall("properties/property") if p.get("name") == "manifest"] for c in cases]
    assert named == [["manifest not accepted"], [], [], [], []]
    assert "Manifest not accepted: app/a\n" in (tmp_path / "o.md").read_text()
    write_markdown(tmp_path / "plain.md", _outcomes(), _scrub(), mode="emulator", batch_id="b1", exit_code=0)
    assert "not accepted" not in (tmp_path / "plain.md").read_text()
