"""T11a (B4 plan section 6): planted secrets never reach the JUnit or Markdown output of ``3ds-mcp run``."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.report import write_junit, write_markdown
from threeds_mcp.runcli.scrub import Scrub

HOST = "host-secret.example"
CONSOLE = "console-secret-1"
SLUG = "secretslug"
TITLE = "000400000F3DE7E0"  # a made-up id listed in tools/r14_fake_ids.txt
ADDR = "10.9.8.7"  # planted fake value the scrubber must remove; public-check: allow
MAC = "aa:bb:cc:dd:ee:ff"  # planted fake value the scrubber must remove; public-check: allow
PATH = "/Volumes/vault/private/stuff.bin"
PLANTED = (HOST, CONSOLE, SLUG, TITLE, ADDR, MAC, PATH, "vault")


def _scrub() -> Scrub:
    return Scrub(host=HOST, console_id=CONSOLE, known=[SLUG])


def _local(**over: object) -> Outcome:
    base: dict[str, object] = {
        "key": f"{SLUG}/run", "label": "local/ab12cd34", "source": "state", "verdict": Verdict.FAIL,
        "reason": f"{SLUG} crashed at {ADDR} {TITLE}", "step": 3, "cause": SLUG, "run_public": "local-run-1",
        "run_private": f"{SLUG}-2026-run", "build": TITLE + "abcd", "skipped": (f"{SLUG}-step",),
        "diff": {"timing": 2, "note": SLUG},
    }
    base.update(over)
    return Outcome(**base)  # type: ignore[arg-type]


def _repo(**over: object) -> Outcome:
    base: dict[str, object] = {
        "key": "app/name", "label": "app/name", "source": "repo", "verdict": Verdict.FAIL,
        "reason": "internal", "detail": f"wrote {PATH} to {HOST} ({CONSOLE}) {ADDR} {MAC} id {TITLE} for {SLUG}", "step": 1,
        "build": "0123456789abcdef", "run_public": "run-1",
    }
    base.update(over)
    return Outcome(**base)  # type: ignore[arg-type]


def _outputs(tmp_path: Path, outcomes: list[Outcome]) -> str:
    junit, md = tmp_path / "r.xml", tmp_path / "r.md"
    scrub = _scrub()
    write_junit(junit, outcomes, scrub, mode="hardware")
    write_markdown(md, outcomes, scrub, mode="hardware", batch_id="20261215T000000Z-hardware", exit_code=1)
    return junit.read_text(encoding="utf-8") + md.read_text(encoding="utf-8")


def test_a_non_repo_outcome_carries_only_verdict_reason_code_and_step() -> None:
    clean = _scrub().outcome(_local(reason="deadline"))
    assert (clean.verdict, clean.reason, clean.step) == (Verdict.FAIL, "deadline", 3)
    assert (clean.key, clean.run_private, clean.skipped) == ("", "", ())
    free = _scrub().outcome(_local())
    assert free.reason == "" and free.cause == "" and free.step == 3
    assert free.diff == {"timing": 2}


def test_planted_secrets_never_reach_junit_or_markdown(tmp_path: Path) -> None:
    text = _outputs(tmp_path, [_local(), _repo(), _local(label=f"{SLUG}/x", run_public=f"{SLUG}-run")])
    for secret in PLANTED:
        assert secret not in text, secret
    assert "[local]" in text and "[a path]" in text and "[a title id]" in text and "[a MAC]" in text


def test_free_text_tokens_are_replaced_by_kind() -> None:
    out = _scrub().text(f"{HOST} {CONSOLE} {SLUG} {ADDR} fe80::1:2 {MAC} {TITLE} {PATH}")
    assert out == "[an address] [the console] [local] [an address] [an address] [a MAC] [a title id] [a path]"


def test_a_build_of_16_hex_digits_is_cut_to_12() -> None:
    assert _scrub().outcome(_repo()).build == "0123456789ab"
    assert _scrub().outcome(_local(build="0123456789abcdef")).build == "0123456789ab"


def test_a_known_string_from_the_list_becomes_local() -> None:
    assert _scrub().text(f"x {SLUG} y") == "x [local] y"
    assert Scrub(host="", console_id="", known=[]).text(f"x {SLUG} y") == f"x {SLUG} y"


def test_the_folder_name_never_stands_in_for_the_public_name(tmp_path: Path) -> None:
    text = _outputs(tmp_path, [_local()])
    assert f"{SLUG}-2026-run" not in text and "local-run-1" in text


def test_every_hardware_not_run_cause_survives_the_scrub() -> None:
    """CL2 finding 1: the causes the hardware path emits (hardware.py literals and every hwstart refusal cause) are not blanked."""
    from threeds_mcp.runcli.hwstart import CAUSES as START_CAUSES

    emitted = set(START_CAUSES) | {"guard", "latch", "lease", "unknown", "start", "end", "stopped", "interrupted"}
    scrub = _scrub()
    for cause in sorted(emitted):
        out = scrub.outcome(Outcome("app/x", "x", "repo", Verdict.NOT_RUN, cause=cause))
        assert out.cause == cause, cause
