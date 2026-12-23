"""AU4b P4: each guard rail of a hands-free update refuses alone, with that code and a text that says what to do."""

import copy
from dataclasses import replace

import pytest

from threeds_mcp.link import frames
from threeds_mcp.rosalina import guards
from threeds_mcp.rosalina import ledger as L

NOW = 1_700_000_000.0
KEY = "ab" * 32
RUNNING_SHA = "11223344" + "00" * 28
NEW_SHA = "55667788" + "00" * 28
FAKE_TITLE = 0x0004000000F00000  # listed in tools/r14_fake_ids.txt


def good_manifest() -> dict:
    return {"debug_switches": ["MCP_AUTO_UPDATE"], "pack": {"saved": 1}, "host_tests": "ran", "link_tests": "ran",
            "source_commit": "0123abc", "tree_clean": "yes", "frozen_missing": [], "frozen_key": KEY, "build_number": 267}


def good_status(**kw) -> frames.Status:
    base = dict(build=266, luma_major=13, luma_minor=1, uptime_s=500, clock_s=0, ticks=0, state_flags=0, boot_count=5, journal_line=0,
                free_system=0, free_base=0, free_application=0, floor=0, job=0, job_done=0, job_total=0, call_seconds=0, random_source=0,
                last_error=0, running_title=None, permissions=3, trial_state=int(frames.TrialState.NONE),
                running_sha4=bytes.fromhex("11223344"), trial_flags=1)
    return frames.Status(**{**base, **kw})


def good_ledger() -> L.Ledger:
    running = L.BuildRow(266, RUNNING_SHA, KEY, "auto-pack", NOW - 99999)
    return L.Ledger(builds=(running,), running=running)


def world(**changes) -> dict:
    base = dict(manifest=good_manifest(), number=267, ledger=good_ledger(), status=good_status(), cap=True, now=NOW, sitting=False, sha=NEW_SHA)
    return {**base, **changes}


def verdict(w: dict) -> guards.Refusal | None:
    """The three checks in the order a caller runs them."""
    return (guards.check_build(w["manifest"], w["number"]) or guards.check_ledger(w["ledger"], w["manifest"], w["now"], w["sitting"])
            or guards.check_status(w["status"], w["cap"], w["ledger"], w["number"], w["sha"]))


def manifest_without(*names, **set_to):
    m = good_manifest()
    for n in names:
        del m[n]
    m.update(set_to)
    return world(manifest=m)


def with_ledger(**kw):
    return world(ledger=replace(good_ledger(), **kw))


def rows(kind, hours):
    if kind is L.Apply:
        return tuple(L.Apply(267, NOW - h * 3600, False) for h in hours)
    return tuple(L.Rollback(267, NOW - h * 3600, "timer", False) for h in hours)


CASES = [
    ("not_auto_build", "switch missing", manifest_without(debug_switches=["MCP_OTHER"])),
    ("not_auto_build", "no pack field", manifest_without("pack")),
    ("host_tests", "skipped", manifest_without(host_tests="skipped")),
    ("host_tests", "missing", manifest_without("host_tests")),
    ("link_tests", "skipped", manifest_without(link_tests="skipped")),
    ("link_tests", "missing", manifest_without("link_tests")),
    ("not_committed_source", "no commit", manifest_without("source_commit")),
    ("not_committed_source", "dirty tree", manifest_without(tree_clean="no")),
    ("frozen_missing", "a file missing", manifest_without(frozen_missing=["core/x.c"])),
    ("frozen_missing", "field missing", manifest_without("frozen_missing")),
    ("frozen_missing", "key too short", manifest_without(frozen_key="ab" * 31)),
    ("frozen_missing", "key not hex", manifest_without(frozen_key="zz" * 32)),
    ("frozen_missing", "first 16 digits zero", manifest_without(frozen_key="00" * 8 + "ab" * 24)),
    ("no_number", "zero", world(number=0)),
    ("ledger_open", "open update", with_ledger(open=L.OpenRow("11223344", good_ledger().running, good_ledger().running, NOW, "applied", False, 5, 2))),
    ("stopped", "stop flag", with_ledger(stop=L.Stop("two rollbacks within 24 hours", NOW))),
    ("unknown_key", "no rows", with_ledger(builds=())),
    ("unknown_key", "another key", with_ledger(builds=(L.BuildRow(1, RUNNING_SHA, "cd" * 32, "auto-pack", NOW),))),
    ("two_rollbacks", "two in 24 h", with_ledger(rollbacks=rows(L.Rollback, [23, 1]))),
    ("daily_cap", "six in 24 h", with_ledger(applies=rows(L.Apply, [1, 2, 3, 4, 5, 6]))),
    ("no_trial_support", "bit 16 clear", world(cap=False)),
    ("no_trial_support", "trial_state not read", world(status=good_status(trial_state=None))),
    ("no_trial_support", "running_sha4 not read", world(status=good_status(running_sha4=None))),
    ("no_trial_support", "trial_flags not read", world(status=good_status(trial_flags=None))),
    ("auto_off", "bit 0 clear", world(status=good_status(trial_flags=0))),
    ("writes_off", "permission bit 0 clear", world(status=good_status(permissions=2))),
    ("writes_off", "permissions not read", world(status=good_status(permissions=None))),
    ("trial_open", "pending", world(status=good_status(trial_state=int(frames.TrialState.PENDING)))),
    ("other_module", "no running row", with_ledger(running=None)),
    ("other_module", "another sha", world(status=good_status(running_sha4=bytes.fromhex("deadbeef")))),
    ("not_newer", "same number", world(number=266)),
    ("not_newer", "lower number", world(number=200)),
    ("same_digits", "the running module's first 8 digits", world(sha="11223344" + "ff" * 28)),
    ("app_running", "title read", world(status=good_status(running_title=FAKE_TITLE))),
    ("job_running", "a job", world(status=good_status(job=2))),
    ("too_early", "uptime 100 s", world(status=good_status(uptime_s=100))),
    ("too_early", "boot marker", world(status=good_status(trial_flags=1 | 4))),
]


def test_the_good_set_passes_with_the_title_unread_and_with_zero():
    assert verdict(world()) is None
    assert verdict(world(status=good_status(running_title=None))) is None
    assert verdict(world(status=good_status(running_title=0))) is None  # b1: an auto build never carries the title


@pytest.mark.parametrize(("code", "why", "w"), CASES, ids=[f"{c}-{y}" for c, y, _ in CASES])
def test_each_guard_refuses_alone_and_says_what_to_do(code, why, w):
    result = verdict(w)
    assert result is not None and result.code == code, result
    assert result.text.endswith("Nothing was sent.") and len(result.text) > 40  # b2
    for banned in ("/Users", "/home", "~/", "192.168.", "10.", "0x"):
        assert banned not in result.text


def test_every_code_of_the_table_has_a_case():
    table = {"not_auto_build", "host_tests", "link_tests", "not_committed_source", "frozen_missing", "no_number", "ledger_open", "stopped",
             "unknown_key", "two_rollbacks", "daily_cap", "no_trial_support", "auto_off", "writes_off", "trial_open", "other_module",
             "not_newer", "same_digits", "app_running", "job_running", "too_early"}
    assert {c for c, _, _ in CASES} == table


def test_the_order_is_the_tables_when_two_things_are_wrong():
    w = world(manifest=good_manifest() | {"host_tests": "skipped"}, status=good_status(job=1))
    assert verdict(w).code == "host_tests"
    w = with_ledger(stop=L.Stop("x", NOW))
    assert verdict(world(ledger=w["ledger"], status=good_status(job=1))).code == "stopped"


def test_a_sitting_skips_the_two_counts_and_nothing_else():
    assert verdict(with_ledger(rollbacks=rows(L.Rollback, [23, 1]), applies=rows(L.Apply, [1, 2, 3, 4, 5, 6]), ) | {"sitting": True}) is None
    stopped = with_ledger(stop=L.Stop("x", NOW)) | {"sitting": True}
    assert verdict(stopped).code == "stopped"
    opened = replace(good_ledger(), open=L.OpenRow("11223344", good_ledger().running, good_ledger().running, NOW, "applied", True, 5, None))
    assert verdict(world(ledger=opened, sitting=True)).code == "ledger_open"


def test_rows_older_than_a_day_do_not_count():
    assert verdict(with_ledger(rollbacks=rows(L.Rollback, [25, 1]), applies=rows(L.Apply, [25] * 8 + [1] * 5))) is None
    assert verdict(with_ledger(applies=rows(L.Apply, [1, 2, 3, 4, 5]))) is None  # five is under the cap


def test_the_key_sent_is_the_first_eight_bytes_in_order():
    manifest = good_manifest() | {"frozen_key": bytes(range(32)).hex()}
    assert guards.key_bytes(manifest) == bytes(range(8))


def test_the_checks_do_not_change_what_they_are_given():
    w = world()
    before = copy.deepcopy(w["manifest"])
    verdict(w)
    assert w["manifest"] == before
