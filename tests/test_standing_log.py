"""SA-1: the standing-approval log (PLAN 3.9 item 8, safety rules S8 and S11)."""

from __future__ import annotations

import json
import os
import stat

import pytest

from threeds_mcp.standing.log import ALLOWED_KEYS, StandingLog, make_line

DIGEST = "ab" * 32


def good_line() -> dict:
    return make_line(
        time="2026-12-15T09:00:00",
        grant="1a2b3c4d",
        klass="install_own",
        digest=DIGEST,
        tool="n3ds_install",
        slot="owned",
    )


def test_allowed_keys_are_exactly_the_plan_set() -> None:
    assert ALLOWED_KEYS == frozenset({"time", "grant", "class", "digest12", "tool", "slot", "verdict"})  # S11


def test_make_line_keys_equal_the_allowed_set() -> None:
    line = good_line()
    assert set(line) == ALLOWED_KEYS
    assert line["digest12"] == DIGEST[:12]
    assert line["verdict"] == "auto-yes"


def test_append_writes_one_json_line(tmp_path) -> None:
    path = tmp_path / "standing.log"
    StandingLog(path).append(good_line())
    text = path.read_text()
    assert text.endswith("\n") and text.count("\n") == 1
    assert json.loads(text) == good_line()


def test_append_adds_lines_in_order(tmp_path) -> None:
    path = tmp_path / "standing.log"
    log = StandingLog(path)
    first = good_line()
    second = dict(good_line(), tool="n3ds_files_put")
    log.append(first)
    log.append(second)
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert lines == [first, second]


def test_a_second_log_object_appends_not_truncates(tmp_path) -> None:
    path = tmp_path / "standing.log"
    StandingLog(path).append(good_line())
    StandingLog(path).append(good_line())
    assert len(path.read_text().splitlines()) == 2


def test_file_mode_is_0600(tmp_path) -> None:
    path = tmp_path / "standing.log"
    StandingLog(path).append(good_line())
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_a_loose_existing_file_is_tightened(tmp_path) -> None:
    path = tmp_path / "standing.log"
    path.write_text("")
    os.chmod(path, 0o644)
    StandingLog(path).append(good_line())
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.parametrize("extra", ["title_id", "path", "name", "paths"])
def test_an_extra_key_is_refused_and_nothing_written(tmp_path, extra) -> None:
    path = tmp_path / "standing.log"
    line = dict(good_line(), **{extra: "x"})
    with pytest.raises(ValueError):
        StandingLog(path).append(line)
    assert not path.exists() or path.read_text() == ""


def test_a_missing_key_is_refused(tmp_path) -> None:
    line = good_line()
    del line["tool"]
    with pytest.raises(ValueError):
        StandingLog(tmp_path / "standing.log").append(line)


@pytest.mark.parametrize("bad", ["000400000F3DE7E0", "/3ds/fake/save.bin", "a\nb", "x" * 200])
def test_values_that_look_private_are_refused(tmp_path, bad) -> None:
    line = dict(good_line(), slot=bad)
    with pytest.raises(ValueError):
        StandingLog(tmp_path / "standing.log").append(line)


def test_digest12_must_be_twelve_hex(tmp_path) -> None:
    line = dict(good_line(), digest12="ab" * 32)
    with pytest.raises(ValueError):
        StandingLog(tmp_path / "standing.log").append(line)


def test_verdict_must_be_auto_yes(tmp_path) -> None:
    line = dict(good_line(), verdict="yes")
    with pytest.raises(ValueError):
        StandingLog(tmp_path / "standing.log").append(line)


def test_unwritable_folder_raises_oserror(tmp_path) -> None:
    log = StandingLog(tmp_path / "missing-folder" / "standing.log")
    with pytest.raises(OSError):
        log.append(good_line())


def test_a_directory_in_the_way_raises_oserror(tmp_path) -> None:
    path = tmp_path / "standing.log"
    path.mkdir()
    with pytest.raises(OSError):
        StandingLog(path).append(good_line())


def test_append_fsyncs(tmp_path, monkeypatch) -> None:
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    StandingLog(tmp_path / "standing.log").append(good_line())
    assert calls


def test_append_uses_o_append(tmp_path, monkeypatch) -> None:
    flags_seen = []
    real = os.open

    def spy(path, flags, mode=0o777, **kw):
        flags_seen.append(flags)
        return real(path, flags, mode, **kw)

    monkeypatch.setattr(os, "open", spy)
    StandingLog(tmp_path / "standing.log").append(good_line())
    assert flags_seen and all(f & os.O_APPEND for f in flags_seen)


def test_a_symlink_in_the_way_is_refused_and_its_target_untouched(tmp_path) -> None:  # as-built MIN-6
    target = tmp_path / "elsewhere.txt"
    target.write_text("keep\n")
    path = tmp_path / "standing.log"
    path.symlink_to(target)
    with pytest.raises(OSError):
        StandingLog(path).append(good_line())
    assert target.read_text() == "keep\n"


def test_a_non_regular_file_in_the_way_is_refused(tmp_path) -> None:
    path = tmp_path / "standing.fifo"
    os.mkfifo(path)
    with pytest.raises(OSError):
        StandingLog(path).append(good_line())
