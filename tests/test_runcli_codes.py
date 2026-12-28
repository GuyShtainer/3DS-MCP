"""Data test for ``threeds_mcp.runcli.codes`` (B4 P0): the five verdicts and the frozen Outcome record."""

from __future__ import annotations

import dataclasses

import pytest

from threeds_mcp.runcli import codes

FIELDS = (
    "key", "label", "source", "verdict", "reason", "step", "cause", "seconds",
    "run_public", "run_private", "build", "skipped", "diff", "detail", "unaccepted",
)


def _outcome(**over: object) -> codes.Outcome:
    base: dict[str, object] = {"key": "app/name", "label": "app/name", "source": "repo", "verdict": codes.Verdict.PASS}
    base.update(over)
    return codes.Outcome(**base)  # type: ignore[arg-type]


def test_the_five_verdicts_are_exactly_these() -> None:
    assert [v.name for v in codes.Verdict] == ["PASS", "FAIL", "UNPROVEN", "UNKNOWN", "NOT_RUN"]


def test_outcome_fields_are_the_plans_in_order() -> None:
    assert tuple(f.name for f in dataclasses.fields(codes.Outcome)) == FIELDS


def test_outcome_is_frozen() -> None:
    out = _outcome()
    with pytest.raises(dataclasses.FrozenInstanceError):
        out.verdict = codes.Verdict.FAIL  # type: ignore[misc]


def test_outcome_defaults_carry_no_text_and_no_diff() -> None:
    out = _outcome()
    assert (out.reason, out.step, out.cause, out.seconds) == ("", -1, "", 0.0)
    assert (out.run_public, out.run_private, out.build) == ("", "", "")
    assert out.skipped == () and out.diff is None


def test_outcome_is_hashable_and_compares_by_value() -> None:
    assert _outcome(skipped=("a",)) == _outcome(skipped=("a",))
    assert len({_outcome(), _outcome()}) == 1


def test_a_verdict_is_one_of_the_enum_members() -> None:
    assert all(isinstance(v, codes.Verdict) for v in codes.Verdict)
    assert codes.Verdict("NOT_RUN") is codes.Verdict.NOT_RUN
