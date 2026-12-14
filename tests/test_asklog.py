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


def test_a_damaged_log_is_never_rewritten_by_the_cap_only_moved_aside(tmp_path, monkeypatch) -> None:  # [F]
    log = make(tmp_path)
    monkeypatch.setattr(asklog, "MAX_BYTES", 10)
    (tmp_path / ASK_LOG).write_bytes(b"garbage line\n" * 5)
    log.asked(REC, "r")  # the damaged log goes aside untouched, a fresh one takes the line
    (aside,) = tmp_path.glob(ASK_LOG + ".bad-*")
    assert aside.read_bytes() == b"garbage line\n" * 5
    assert log.find_open(rec_fields(REC))[0] is not None


def test_a_damaged_log_is_set_aside_and_the_next_ask_is_open_again(tmp_path) -> None:  # [F]
    log, entry = make(tmp_path), rec_fields(REC)
    log.asked(REC, "r")
    with open(tmp_path / ASK_LOG, "ab") as handle:
        handle.write(b'{"event": "asked", "proc8": "0MC')  # torn
    found, why = log.find_open(entry)  # fail closed for this read, and say the log was reset
    assert found is None and "set aside as probe-asks.jsonl.bad-20270115T080000Z" in why and "fresh one" in why
    (aside,) = tmp_path.glob(ASK_LOG + ".bad-*")
    assert aside.stat().st_mode & 0o777 == 0o600 and not (tmp_path / ASK_LOG).exists()
    log.asked(REC, "r2")  # a new ask lives in a fresh log
    assert log.find_open(entry) == (entry, "")


def test_a_torn_tail_is_not_glued_to_by_the_next_append(tmp_path) -> None:  # [F]
    log, entry = make(tmp_path), rec_fields(REC)
    (tmp_path / ASK_LOG).write_bytes(b'{"event": "asked", "proc8"')
    log.asked(REC, "r")
    assert log.find_open(entry) == (entry, "") and len(list(tmp_path.glob(ASK_LOG + ".bad-*"))) == 1


def test_open_entries_beyond_the_newest_n_or_too_old_are_dropped_by_the_rewrite(tmp_path, monkeypatch) -> None:  # [F]
    log = make(tmp_path)
    cans = [REC.replace("00000007", f"{n:08x}") for n in range(10, 16)]
    for canon in cans:
        log.asked(canon, "r")
    monkeypatch.setattr(asklog, "MAX_BYTES", 10)
    monkeypatch.setattr(asklog, "MAX_OPEN", 2)
    log.asked(REC, "r")  # rewrite keeps the newest 2 of the 6, then this line is appended
    kept = [rec_fields(c) for c in cans]
    assert [log.find_open(e)[0] is not None for e in kept] == [False] * 4 + [True] * 2
    assert log.find_open(rec_fields(REC))[0] is not None
    later = AskLog(lambda: tmp_path, now=lambda: datetime(2027, 3, 15, tzinfo=timezone.utc))  # 59 days on
    monkeypatch.setattr(asklog, "MAX_OPEN", 2000)
    later.asked(cans[0], "r")  # rewrite: every old open entry is past MAX_OPEN_DAYS
    assert [later.find_open(e)[0] is not None for e in kept] == [True] + [False] * 5
    assert later.find_open(rec_fields(REC))[0] is None


@pytest.mark.parametrize(
    "line",
    ['{"event": "asked", "proc8": "A", "session": Infinity, "seq": 1, "canon": "c"}',
     '{"event": "asked", "proc8": "A", "session": 1e999, "seq": 1, "canon": "c"}',
     '{"event": "asked", "proc8": "A", "session": 1.9, "seq": 1, "canon": "c"}',
     '{"event": "asked", "proc8": "A", "session": true, "seq": 1, "canon": "c"}',
     '{"event": "asked", "proc8": 5, "session": 1, "seq": 1, "canon": "c"}',
     "[" * 100000, "[1]"],
)  # fmt: skip
def test_overflow_recursion_and_wrong_types_are_refused_like_any_garbled_line(tmp_path, line) -> None:  # [F]
    log, entry = make(tmp_path), rec_fields(REC)
    (tmp_path / ASK_LOG).write_text(line + "\n")
    found, why = log.find_open(entry)
    assert found is None and "cannot be trusted" in why


def test_a_short_write_is_finished(monkeypatch) -> None:  # [F]
    real, got = os.write, []

    def short(fd, data):
        got.append(len(data))
        return real(fd, bytes(data)[:3])

    monkeypatch.setattr(os, "write", short)
    r, w = os.pipe()
    asklog._write_all(w, b"0123456789")
    os.close(w)
    assert os.read(r, 100) == b"0123456789" and len(got) == 4
    os.close(r)


def _hammer(root: str, worker: int, rounds: int) -> None:
    import threeds_mcp.files.asklog as mod

    mod.MAX_BYTES = 400  # every few appends rewrite the log
    log = AskLog(lambda: __import__("pathlib").Path(root))
    for n in range(rounds):
        canon = REC.replace("a1b2c3d4", f"{worker:08x}").replace("00000007", f"{n:08x}")
        log.asked(canon, "r")


def test_two_processes_appending_during_rewrites_lose_no_line(tmp_path) -> None:  # [F]
    import multiprocessing

    ctx, rounds = multiprocessing.get_context("fork"), 60
    jobs = [ctx.Process(target=_hammer, args=(str(tmp_path), worker, rounds)) for worker in (1, 2, 3)]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(120)
        assert job.exitcode == 0
    log = make(tmp_path)
    for worker in (1, 2, 3):
        for n in range(rounds):
            canon = REC.replace("a1b2c3d4", f"{worker:08x}").replace("00000007", f"{n:08x}")
            assert log.find_open(rec_fields(canon))[0] is not None, (worker, n)
    assert not list(tmp_path.glob(ASK_LOG + ".bad-*")) and not list(tmp_path.glob("*.tmp"))
