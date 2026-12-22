"""AU4b: the update ledger (AUTO-UPDATE-PLAN 6.3 "Ledger and state"). Every test uses its own temporary state folder and a fixed ``NOW``."""

import json
import os
import stat

import pytest

from threeds_mcp.rosalina import ledger as L
from threeds_mcp.rosalina.ledger import BuildRow, LedgerError, LedgerStore

NOW = 1_700_000_000.0
HOUR = 3600.0
KEY_A = "ab" * 32
KEY_B = "cd" * 32


def row(build=266, sha="11" * 32, key=KEY_A, name="auto-pack", at=NOW - 10) -> BuildRow:
    return BuildRow(build, sha, key, name, at)


@pytest.fixture
def store(tmp_path) -> LedgerStore:
    return LedgerStore(tmp_path / "state")


def open_one(store, *, sitting=False, result_file=2):
    return store.open_update(new=row(267, "22" * 32), old=row(), old_sha4="11111111", now=NOW, step="applied", sitting=sitting,
                             boot_count=7, result_file=result_file)


def test_a_missing_file_is_an_empty_ledger(store):
    assert store.read() == L.Ledger()


def test_the_file_is_private_and_holds_only_the_named_fields(store):
    store.add_running(row())
    path = store.directory / L.LEDGER_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"v", "builds", "running", "open", "applies", "rollbacks", "stop"} and data["v"] == 1
    assert set(data["builds"][0]) == {"build", "sha256", "frozen_key", "set", "at"}
    assert store.read().running == row() and store.read().builds == (row(),)
    assert not list(store.directory.glob("*.tmp"))


def test_the_same_build_put_on_twice_is_one_row(store):
    store.add_running(row(at=NOW))
    store.add_running(row(at=NOW + 5))
    assert len(store.read().builds) == 1 and store.read().running.at == NOW + 5


# b3: a damaged ledger refuses, and is never read as empty
@pytest.mark.parametrize("how", ["cut", "version", "extra_field", "bad_type", "not_json_object", "bad_cause"])
def test_a_ledger_that_cannot_be_read_raises_and_is_never_empty(store, how):
    store.add_running(row())
    path = store.directory / L.LEDGER_FILE
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if how == "cut":
        path.write_text(text[: len(text) // 2], encoding="utf-8")
    elif how == "version":
        path.write_text(json.dumps({**data, "v": 2}), encoding="utf-8")
    elif how == "extra_field":
        path.write_text(json.dumps({**data, "address": "x"}), encoding="utf-8")
    elif how == "bad_type":
        path.write_text(json.dumps({**data, "applies": "no"}), encoding="utf-8")
    elif how == "not_json_object":
        path.write_text("[]", encoding="utf-8")
    else:
        data["rollbacks"] = [{"build": 1, "at": NOW, "cause": "other", "sitting": False}]
        path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(LedgerError) as caught:
        store.read()
    assert "no update runs until a person has looked at it" in str(caught.value) and L.LEDGER_FILE in str(caught.value)
    assert str(store.directory) not in str(caught.value)
    with pytest.raises(LedgerError):  # a write refuses too: it would read first
        store.clear_stop()


def test_a_symlink_is_a_ledger_error(store, tmp_path):
    store.directory.mkdir(parents=True)
    real = tmp_path / "elsewhere.json"
    real.write_text(json.dumps(L.Ledger().as_json()), encoding="utf-8")
    (store.directory / L.LEDGER_FILE).symlink_to(real)
    with pytest.raises(LedgerError):
        store.read()


# b4: a cut write loses nothing
def test_a_write_cut_before_the_rename_leaves_the_old_content(store, monkeypatch):
    store.add_running(row())
    before = (store.directory / L.LEDGER_FILE).read_bytes()

    def boom(*_a, **_k):
        raise OSError("cut")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store.add_running(row(267, "22" * 32, KEY_B))
    monkeypatch.undo()
    assert (store.directory / L.LEDGER_FILE).read_bytes() == before
    assert store.read().running == row() and not list(store.directory.glob("*.tmp"))


# b5: rollbacks and the stop flag
def rollback_at(store, hours_ago, *, sitting=False, cause="timer"):
    return store.record_rollback(cause, NOW - hours_ago * HOUR, sitting)


@pytest.mark.parametrize(("first_h", "sitting", "stopped"), [(23, False, True), (25, False, False), (23, True, False)],
                         ids=["23h and now: stop", "25h and now: no stop", "in a sitting: no stop"])
def test_the_second_rollback_within_24_hours_sets_the_stop_flag(store, first_h, sitting, stopped):
    rollback_at(store, first_h, sitting=sitting)
    result = store.record_rollback("boots", NOW, sitting)
    assert (result.stop is not None) is stopped and len(result.rollbacks) == 2
    if stopped:
        assert result.stop.reason == L.STOP_TWO_ROLLBACKS and result.stop.at == NOW


def test_a_stuck_console_always_sets_the_stop_flag_in_a_sitting_too(store):
    result = store.record_stuck("the console could not go back", NOW)
    assert result.stop == L.Stop("the console could not go back", NOW)
    assert store.clear_stop().stop is None


def test_a_rollback_clears_open_and_names_the_build(store):
    open_one(store)
    result = store.record_rollback("page", NOW + 100, False)
    assert result.open is None and result.rollbacks == (L.Rollback(267, NOW + 100, "page", False),) and result.stop is None


def test_a_rollback_cause_is_one_of_four(store):
    with pytest.raises(ValueError):
        store.record_rollback("other", NOW, False)


# open update, success
def test_an_open_update_is_on_disk_when_it_returns_and_counts_against_the_cap(store):
    open_one(store)
    again = LedgerStore(store.directory).read()  # a second reader: the first process may be killed now
    assert again.open is not None and again.open.step == "applied" and again.applies == (L.Apply(267, NOW, False),)


@pytest.mark.parametrize("digit", [2, None, L.UNREAD])
def test_the_result_file_digit_round_trips_as_three_different_values(store, digit):
    open_one(store, result_file=digit)
    assert store.read().open.result_file == digit


def test_the_three_result_file_values_differ(store):
    seen = []
    for digit in (2, None, L.UNREAD):
        open_one(store, result_file=digit)
        seen.append(store.read().open.result_file)
    assert len({repr(v) for v in seen}) == 3


def test_a_bad_result_file_value_is_a_ledger_error(store):
    open_one(store)
    path = store.directory / L.LEDGER_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data["open"]["result_file"] = 12
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(LedgerError):
        store.read()


def test_success_clears_open_and_sets_running_but_keeps_the_cap_count(store):
    open_one(store)
    new = row(267, "22" * 32)
    result = store.record_success(new, NOW + 300)
    assert result.open is None and result.running == BuildRow(267, "22" * 32, KEY_A, "auto-pack", NOW + 300) and len(result.applies) == 1


def test_clear_open_closes_it_with_no_row(store):
    open_one(store)
    result = store.clear_open()
    assert result.open is None and result.rollbacks == () and len(result.applies) == 1


def test_two_writers_do_not_lose_each_others_rows(store):
    a, b = LedgerStore(store.directory), LedgerStore(store.directory)
    a.add_running(row(1, "01" * 32, KEY_A))
    b.add_running(row(2, "02" * 32, KEY_B))
    assert [r.build for r in store.read().builds] == [1, 2]


# AU4FIX M2: --record-running closes an open update in the same write
def test_a_third_build_closes_open_and_adds_one_unknown_rollback(store):
    open_one(store)  # an update from the build "11"*32 to the build "22"*32
    third = row(268, "33" * 32, at=NOW + 5)
    ledger = store.add_running(third)
    assert ledger.open is None and ledger.running == third
    assert [(r.build, r.cause, r.sitting, r.at) for r in ledger.rollbacks] == [(267, "unknown", False, NOW + 5)]
    assert store.read() == ledger


def test_the_open_updates_own_new_build_closes_it_with_no_row(store):
    open_one(store)
    ledger = store.add_running(row(267, "22" * 32, at=NOW + 5))
    assert ledger.open is None and ledger.rollbacks == () and ledger.running.build == 267


def test_a_second_unknown_rollback_in_a_day_sets_the_stop_flag_and_a_sitting_does_not(store):
    store.record_rollback("timer", NOW - HOUR, False)
    open_one(store)
    assert store.add_running(row(268, "33" * 32, at=NOW)).stop is not None
    sitting_store = LedgerStore(store.directory.parent / "other")
    sitting_store.record_rollback("timer", NOW - HOUR, False)
    open_one(sitting_store, sitting=True)
    assert sitting_store.add_running(row(268, "33" * 32, at=NOW)).stop is None


def test_adding_a_running_build_with_nothing_open_changes_nothing_else(store):
    assert store.add_running(row()).rollbacks == ()


# m3: the result byte before the apply
def test_before_trial_result_round_trips_and_an_old_ledger_without_it_still_reads(store):
    store.open_update(new=row(267, "22" * 32), old=row(), old_sha4="11111111", now=NOW, step="applied", sitting=False, boot_count=7,
                      result_file=2, before_trial_result=4)
    assert store.read().open.before_trial_result == 4
    path = store.directory / L.LEDGER_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["open"]["before_trial_result"]
    path.write_text(json.dumps(data), encoding="utf-8")
    assert store.read().open.before_trial_result is None
    data["open"]["before_trial_result"] = 300
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(LedgerError):
        store.read()


# m4: what is written must read back
def test_a_value_the_reader_would_refuse_is_not_written(store):
    store.add_running(row())
    before = (store.directory / L.LEDGER_FILE).read_bytes()
    with pytest.raises(LedgerError):
        store.open_update(new=row(267, "22" * 32), old=row(), old_sha4="11111111", now=NOW, step="", sitting=False, boot_count=7, result_file=2)
    assert (store.directory / L.LEDGER_FILE).read_bytes() == before and store.read().open is None


# m10: a time that is not finite
@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_a_time_that_is_not_finite_is_refused_when_read_and_when_written(store, bad):
    with pytest.raises(LedgerError):
        store.add_running(row(at=bad))
    store.add_running(row())
    path = store.directory / L.LEDGER_FILE
    path.write_text(path.read_text(encoding="utf-8").replace(str(NOW - 10), "Infinity" if bad > 0 else "NaN"), encoding="utf-8")
    with pytest.raises(LedgerError):
        store.read()
