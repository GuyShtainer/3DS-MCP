"""T14 (B4 R1): the exit code of a batch follows the order 3, 6, 1, 4, 5, 0 (code 2 only when nothing ran)."""

from __future__ import annotations

import itertools

import pytest

from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.exitcode import exit_code, stop_after

V = Verdict
ALL = tuple(Verdict)
FLAGS = ("allow_unproven", "fail_on_diff", "refused_before_run", "runner_error", "interrupted")
DIFF = {"changed": 1}


def _o(verdict: Verdict, diff: dict[str, int] | None = None) -> Outcome:
    return Outcome(key="a/b", label="a/b", source="repo", verdict=verdict, diff=diff)


def _flags(**on: bool) -> dict[str, bool]:
    return {f: on.get(f, False) for f in FLAGS}


def _oracle(verdicts: set[Verdict], diff: bool, **f: bool) -> int:
    """The plan's table, written out again by hand (not the module's code)."""
    ran = verdicts - {V.NOT_RUN}
    if V.UNKNOWN in verdicts:
        return 3
    if f["runner_error"]:
        return 6
    if f["refused_before_run"] and not ran:
        return 2
    if V.FAIL in verdicts or (f["fail_on_diff"] and diff):
        return 1
    if V.NOT_RUN in verdicts or f["interrupted"]:
        return 4
    if V.UNPROVEN in verdicts and not f["allow_unproven"]:
        return 5
    return 0


def _subsets() -> list[tuple[Verdict, ...]]:
    return [c for r in range(len(ALL) + 1) for c in itertools.combinations(ALL, r)]


def test_every_verdict_mix_times_every_flag_follows_the_order() -> None:
    n = 0
    for subset in _subsets():  # 2**5 = 32 mixes
        for bits in itertools.product((False, True), repeat=len(FLAGS)):
            for with_diff in (False, True):
                flags = dict(zip(FLAGS, bits, strict=True))
                outs = [_o(v, DIFF if with_diff else None) for v in subset]
                want = _oracle(set(subset), with_diff and bool(subset), **flags)
                assert exit_code(outs, **flags) == want, (subset, flags, with_diff)
                n += 1
    assert n == 32 * 32 * 2


@pytest.mark.parametrize(
    ("verdicts", "flags", "want"),
    [
        ((V.PASS, V.PASS), {}, 0),
        ((V.PASS, V.UNPROVEN), {}, 5),
        ((V.PASS, V.UNPROVEN), {"allow_unproven": True}, 0),
        ((V.FAIL, V.UNKNOWN), {}, 3),  # 3 over 1
        ((V.FAIL,), {"runner_error": True}, 6),  # 6 over 1
        ((V.UNKNOWN,), {"runner_error": True}, 3),  # 3 over 6
        ((V.FAIL, V.NOT_RUN), {}, 1),  # 1 over 4
        ((V.UNPROVEN, V.NOT_RUN), {}, 4),  # 4 over 5
        ((V.PASS,), {"interrupted": True}, 4),
        ((V.NOT_RUN,), {"refused_before_run": True}, 2),
        ((), {"refused_before_run": True}, 2),
        ((V.PASS,), {"refused_before_run": True}, 0),  # something ran: 2 never applies
        ((V.PASS,), {"fail_on_diff": True}, 0),  # no difference to fail on
    ],
)
def test_the_named_cases(verdicts: tuple[Verdict, ...], flags: dict[str, bool], want: int) -> None:
    assert exit_code([_o(v) for v in verdicts], **_flags(**flags)) == want


def test_a_difference_fails_only_with_the_flag() -> None:
    outs = [_o(V.PASS, DIFF)]
    assert exit_code(outs, **_flags()) == 0
    assert exit_code(outs, **_flags(fail_on_diff=True)) == 1
    assert exit_code([_o(V.PASS, {})], **_flags(fail_on_diff=True)) == 0


def test_an_empty_batch_is_zero() -> None:
    assert exit_code([], **_flags()) == 0


def test_a_stop_follows_stop_on_fail_and_always_follows_unknown_or_not_run() -> None:
    assert stop_after(V.FAIL, stop_on_fail=True) is True
    assert stop_after(V.FAIL, stop_on_fail=False) is False
    for v in (V.UNKNOWN, V.NOT_RUN):
        assert stop_after(v, stop_on_fail=False) is True
    for v in (V.PASS, V.UNPROVEN):
        assert stop_after(v, stop_on_fail=True) is False
