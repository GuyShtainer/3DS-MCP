"""The kit ledger (K4-L): grouped by name, name pattern on write and read, atomic rewrite, cap, only OK sends counted."""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from threeds_mcp.install.kitledger import MAX_NAMES, KitLedger


@pytest.fixture
def ledger(tmp_path):
    return KitLedger(tmp_path / "st" / "kits.jsonl")


def test_a_sent_line_carries_the_hash_and_size_of_the_given_bytes(ledger):
    entry = ledger.record_sent("mcp-aaaa.3dsx", b"abc", "aaaa", "t1")
    assert entry.sha256 == hashlib.sha256(b"abc").hexdigest() and entry.size == 3 and entry.state == "sent"
    assert ledger.entries() == [entry]


def test_only_ok_names_are_counted_newest_first(ledger):
    for name in ("a", "b", "c"):
        ledger.record_sent(f"mcp-{name}.3dsx", name.encode(), name, "t")
    ledger.mark_ok("mcp-a.3dsx")
    ledger.mark_ok("mcp-c.3dsx")
    assert ledger.ok_names() == ["mcp-c.3dsx", "mcp-a.3dsx"]  # b was never confirmed


def test_a_resend_of_a_name_keeps_one_line_and_the_newest_wins(ledger):
    ledger.record_sent("mcp-a.3dsx", b"1", "a", "t1")
    ledger.mark_ok("mcp-a.3dsx")
    ledger.record_sent("mcp-b.3dsx", b"2", "b", "t2")
    ledger.record_sent("mcp-a.3dsx", b"3", "a", "t3")
    assert [(e.name, e.state) for e in ledger.entries()] == [("mcp-b.3dsx", "sent"), ("mcp-a.3dsx", "sent")]
    assert len(ledger.path.read_text().splitlines()) == 2


def test_a_resent_name_that_failed_is_not_counted_as_ok_from_its_older_line(ledger):
    ledger.record_sent("mcp-a.3dsx", b"1", "a", "t1")
    ledger.mark_ok("mcp-a.3dsx")
    ledger.record_sent("mcp-a.3dsx", b"2", "a", "t2")  # the second send never settled
    assert ledger.ok_names() == []


@pytest.mark.parametrize("name", ["../x.3dsx", "mcp-.3dsx", "mcp-ABC.3dsx", "mcp-123456789.3dsx", "mcp-a.cia", "x/mcp-a.3dsx", ""])
def test_a_bad_name_is_refused_on_write(ledger, name):
    with pytest.raises(ValueError):
        ledger.record_sent(name, b"x", "b", "t")
    assert not ledger.path.exists()


def test_bad_and_torn_lines_are_skipped_on_read(ledger):
    good = {"name": "mcp-a.3dsx", "sha256": "0" * 64, "size": 1, "build_id": "a", "at": "t", "state": "ok"}
    bad_name = dict(good, name="../../etc/passwd")
    bad_sha = dict(good, name="mcp-b.3dsx", sha256="zz")
    bad_state = dict(good, name="mcp-c.3dsx", state="deleted")
    lines = [json.dumps(good), json.dumps(bad_name), json.dumps(bad_sha), json.dumps(bad_state), '{"name": "mcp-d.3dsx", "sha', "[1]", ""]
    ledger.path.parent.mkdir(parents=True)
    ledger.path.write_text("\n".join(lines))
    assert [e.name for e in ledger.entries()] == ["mcp-a.3dsx"]


def test_a_crash_between_write_and_replace_leaves_the_old_file_whole(ledger, monkeypatch):
    ledger.record_sent("mcp-a.3dsx", b"1", "a", "t1")
    before = ledger.path.read_bytes()

    def crash(src, dst):
        raise OSError("crash")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        ledger.record_sent("mcp-b.3dsx", b"2", "b", "t2")
    assert ledger.path.read_bytes() == before
    assert [p.name for p in ledger.path.parent.iterdir()] == ["kits.jsonl"]  # no temp file left behind


def test_the_ledger_never_holds_more_than_the_cap(ledger):
    for i in range(MAX_NAMES + 5):
        ledger.record_sent(f"mcp-k{i}.3dsx", b"x", "k", "t")
    names = [e.name for e in ledger.entries()]
    assert len(names) == MAX_NAMES and names[-1] == f"mcp-k{MAX_NAMES + 4}.3dsx" and "mcp-k0.3dsx" not in names


def test_marking_an_unknown_name_writes_nothing(ledger):
    assert ledger.mark_ok("mcp-a.3dsx") is False and not ledger.path.exists()


def _filled(tmp_path, states):
    ledger = KitLedger(tmp_path / "kits.jsonl")
    for letter, state in states:
        ledger.record_sent(f"mcp-{letter}.3dsx", letter.encode(), "b", "t")
        if state != "sent":
            ledger.set_state(f"mcp-{letter}.3dsx", state)
    return ledger


def test_k4t_candidates_are_the_ok_names_beyond_the_newest_three_then_the_unconfirmed_ones(tmp_path):
    ledger = _filled(tmp_path, [("a", "ok"), ("b", "sent"), ("c", "ok"), ("d", "ok"), ("e", "ok"), ("f", "deleting")])
    assert [e.name for e in ledger.tidy_candidates("mcp-e.3dsx")] == ["mcp-a.3dsx", "mcp-b.3dsx", "mcp-f.3dsx"]
    assert [e.name for e in _filled(tmp_path / "x", [("a", "ok"), ("b", "ok"), ("c", "ok")]).tidy_candidates("mcp-c.3dsx")] == []


def test_k4t_set_state_and_drop_keep_the_order_and_say_when_there_is_no_line(tmp_path):
    ledger = _filled(tmp_path, [("a", "ok"), ("b", "ok")])
    before = ledger.set_state("mcp-a.3dsx", "deleting")
    assert before is not None and before.state == "ok" and [e.state for e in ledger.entries()] == ["deleting", "ok"]
    assert ledger.set_state("mcp-z.3dsx", "ok") is None and ledger.drop("mcp-z.3dsx") is False
    assert ledger.drop("mcp-a.3dsx") is True and [e.name for e in ledger.entries()] == ["mcp-b.3dsx"]
    with pytest.raises(ValueError):
        ledger.set_state("mcp-b.3dsx", "gone")
