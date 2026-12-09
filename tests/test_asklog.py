"""SDL-N9: the ask log (``probe-asks.jsonl``): write, read, open and closed entries, a torn or unreadable log fails closed, the cap."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest

from threeds_mcp.files import asklog
from threeds_mcp.files.asklog import ASK_LOG, AskLog, rec_fields

REC = "sdmc:/3ds-mcp/probe/0MCPTEST/rec-a1b2c3d4-00000007.bin"
NOW = datetime(2027, 1, 15, 8, 0, tzinfo=timezone.utc)


def make(tmp_path) -> AskLog:
    return AskLog(lambda: tmp_path, now=lambda: NOW)


def test_an_asked_line_is_open_and_a_removed_line_closes_it(tmp_path) -> None:  # [F]
    log, entry = make(tmp_path), rec_fields(REC)
    assert entry is not None and (entry.proc8, entry.session, entry.seq) == ("0MCPTEST", 0xA1B2C3D4, 7)
    assert log.find_open(entry)[0] is None  # no file: nothing is open
    log.asked(REC, "run-1")
    assert log.find_open(entry) == (entry, "")
    line = (tmp_path / ASK_LOG).read_text()
    assert '"event": "asked"' in line and '"run": "run-1"' in line and '"time": "2027-01-15T08:00:00Z"' in line
    log.removed(REC, "run-2")
    found, why = log.find_open(entry)
    assert found is None and "not an open entry" in why
    log.asked(REC, "run-3")  # asked again: open again (last line wins)
    assert log.find_open(entry)[0] == entry


def test_only_the_exact_proc8_session_seq_and_canon_is_open(tmp_path) -> None:  # [F]
    log = make(tmp_path)
    log.asked(REC, "r")
    for other in (REC.replace("00000007", "00000008"), REC.replace("a1b2", "a1b3"), REC.replace("0MCPTEST", "OTHER")):
        entry = rec_fields(other)
        assert entry is not None and log.find_open(entry)[0] is None


@pytest.mark.parametrize("damage", [b'{"event": "asked", "proc8": "0MCPTEST", "ses', b"not json\n", b'{"event": "weird"}\n', b"\xff\xfe\n"])
def test_a_torn_or_unparsable_log_fails_closed_with_a_reason(tmp_path, damage) -> None:  # [F]
    log, entry = make(tmp_path), rec_fields(REC)
    log.asked(REC, "r")
    with open(tmp_path / ASK_LOG, "ab") as handle:
        handle.write(damage)
    found, why = log.find_open(entry)  # the good open line is before the damage: still never open
    assert found is None and "cannot be trusted" in why


def test_an_unreadable_log_fails_closed(tmp_path) -> None:  # [F]
    log, entry = make(tmp_path), rec_fields(REC)
    (tmp_path / ASK_LOG).mkdir()  # a folder where the file should be: read_bytes raises OSError
    found, why = log.find_open(entry)
    assert found is None and "cannot be trusted" in why


def test_no_runs_folder_fails_closed(tmp_path) -> None:  # [F]
    log = AskLog(lambda: None)
    assert log.find_open(rec_fields(REC))[0] is None
    with pytest.raises(asklog.AskLogProblem):
        log.asked(REC, "r")


def test_past_the_cap_a_write_drops_the_closed_entries_atomically(tmp_path, monkeypatch) -> None:  # [F]
    log = make(tmp_path)
    closed = [REC.replace("00000007", f"{n:08x}") for n in range(10, 16)]
    for canon in closed:
        log.asked(canon, "r")
        log.removed(canon, "r")
    log.asked(REC, "r")
    assert (tmp_path / ASK_LOG).stat().st_size > 600
    monkeypatch.setattr(asklog, "MAX_BYTES", 600)
    log.asked(REC.replace("00000007", "00000009"), "r")  # compacts first
    lines = (tmp_path / ASK_LOG).read_text().splitlines()
    assert len(lines) == 2 and all('"event": "asked"' in text for text in lines)
    assert log.find_open(rec_fields(REC))[0] is not None and not os.path.exists(tmp_path / (ASK_LOG + ".tmp"))


def test_a_damaged_log_is_never_rewritten_by_the_cap(tmp_path, monkeypatch) -> None:  # [F]
    log = make(tmp_path)
    monkeypatch.setattr(asklog, "MAX_BYTES", 10)
    (tmp_path / ASK_LOG).write_bytes(b"garbage line\n" * 5)
    with pytest.raises(asklog.AskLogProblem):
        log.asked(REC, "r")
    assert (tmp_path / ASK_LOG).read_bytes() == b"garbage line\n" * 5
