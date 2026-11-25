"""KIT-PLAN R15: the effect ledger (clash list, save copy, audit line, tag, ordered end, live record) and the IP rules IP2 and IP8."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys

import pytest

from tests.effects_support import assert_reply_minimal
from threeds_mcp.run import effects
from threeds_mcp.run.effects import ALLOWED, EffectLedger, local_file_arg, sha256_of
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.results import Reason, Refused

EFFECT_NAMES = (effects.BREAK_ANY, effects.MEM_WRITE, effects.MEM_FREEZE, effects.MEM_SEARCH, effects.CODE_IPS, effects.ROMFS_MOD, effects.PLUGIN)
T = "0MCPTEST"


def refuse_reason(call) -> Reason:
    with pytest.raises(Refused) as caught:
        call()
    return caught.value.reason


# ---- IP2, IP8 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["https://example.invalid/a.ips", "http://x/y", "ftp://x", "file:///etc/x", "//host/share/x", "\\\\host\\share\\x", "a://b"])
def test_a_url_shaped_path_is_refused(path) -> None:
    error = pytest.raises(Refused, local_file_arg, path).value
    assert error.reason is Reason.BAD_ARGUMENT and "fetches nothing" in error.text


def test_a_local_path_passes() -> None:
    assert local_file_arg("/data/patch.ips") == "/data/patch.ips" and local_file_arg("rel/a.ips") == "rel/a.ips"


def test_the_reply_helper_fails_on_a_dump_and_passes_a_labelled_hash() -> None:
    assert_reply_minimal("sha256:" + "ab" * 32 + " 12 bytes saved, 0x00100004")
    assert_reply_minimal("pc=0x00100004 r0=0x00000001 old 4 bytes")
    with pytest.raises(AssertionError):
        assert_reply_minimal("bytes " + "ab" * 17)
    with pytest.raises(AssertionError):
        assert_reply_minimal("bytes " + " ".join(["ab"] * 20))


# ---- the clash list (S8, N3, N6) --------------------------------------------------------------------
@pytest.mark.parametrize("pair", sorted((tuple(sorted(p)) for p in ALLOWED)))
def test_each_listed_pair_is_allowed_in_both_orders(pair) -> None:
    for first, second in (pair, pair[::-1]):
        ledger = EffectLedger()
        ledger.begin("n1", T, first)
        ledger.begin("n1", T, second)
        assert set(ledger.live_effects("n1", T)) == {first, second}


def test_every_unlisted_pair_clashes_in_both_orders() -> None:
    names = (*EFFECT_NAMES, "cheat_put")
    clashing = [p for p in itertools.combinations(names, 2) if frozenset(p) not in ALLOWED]
    assert {frozenset(p) for p in clashing} >= {frozenset((effects.MEM_FREEZE, effects.MEM_SEARCH)), frozenset(("cheat_put", effects.CODE_IPS))}
    for first, second in clashing:
        for a, b in ((first, second), (second, first)):
            ledger = EffectLedger()
            ledger.begin("n1", T, a)
            assert refuse_reason(lambda: ledger.begin("n1", T, b)) is Reason.EFFECTS_CLASH, (a, b)


def test_an_effect_never_clashes_with_itself_and_another_title_is_free() -> None:
    ledger = EffectLedger()
    ledger.begin("n1", T, effects.MEM_FREEZE)
    ledger.begin("n1", T, effects.MEM_FREEZE)
    ledger.begin("n1", "0OTHER", effects.MEM_SEARCH)


def test_an_ended_effect_stops_counting() -> None:
    ledger = EffectLedger()
    ended = [False]
    ledger.begin("n1", T, effects.MEM_FREEZE, alive=lambda: not ended[0])
    assert refuse_reason(lambda: ledger.begin("n1", T, effects.MEM_SEARCH)) is Reason.EFFECTS_CLASH
    ended[0] = True
    ledger.begin("n1", T, effects.MEM_SEARCH)


# ---- the save copy (B3, S4) -------------------------------------------------------------------------
def test_a_write_needs_both_copies_whatever_the_manifest_says() -> None:
    ledger = EffectLedger()
    assert refuse_reason(lambda: ledger.require_save_copy("n1", T)) is Reason.MEM_NO_SAVE_COPY
    assert ledger.record_save_copy("n1", T, "save", "copy")
    assert refuse_reason(lambda: ledger.require_save_copy("n1", T)) is Reason.MEM_NO_SAVE_COPY  # out only: still refused
    assert ledger.record_save_copy("n1", T, "ext", "none")  # an extdata the title has not got
    ledger.require_save_copy("n1", T)
    assert refuse_reason(lambda: ledger.require_save_copy("n1", "0OTHER")) is Reason.MEM_NO_SAVE_COPY


def test_a_failed_copy_is_not_recorded() -> None:
    ledger = EffectLedger()
    assert not ledger.record_save_copy("n1", T, "save", "failed") and not ledger.record_save_copy("n1", T, "ext", "")
    assert refuse_reason(lambda: ledger.require_save_copy("n1", T)) is Reason.MEM_NO_SAVE_COPY
    with pytest.raises(ValueError):
        ledger.record_save_copy("n1", T, "other", "copy")


# ---- audit line, tag --------------------------------------------------------------------------------
def test_one_audit_line_per_write_with_both_hashes_and_no_bytes(tmp_path) -> None:
    ledger = EffectLedger()
    ledger.audit(tmp_path / "run", "n1", 42, T, "break", "0x300000", 4, b"\x01\x00\xa0\xe3", b"\xff\x00\x00\xef", "ok")
    ledger.audit(tmp_path / "run", "n1", 42, T, "break", "0x300004", 4, b"\x01", b"\x02", "ok")
    lines = (tmp_path / "run" / "effects.jsonl").read_text().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["old_sha256"] == sha256_of(b"\x01\x00\xa0\xe3") and first["new_sha256"] == sha256_of(b"\xff\x00\x00\xef")
    assert {"time", "console", "pid", "name", "effect", "target", "length", "result"} <= set(first)
    assert ledger.audit(None, "n1", 1, T, "break", "0x1", 4, b"", b"", "ok")["length"] == 4  # no run folder: the line is built, not written


def test_a_tag_is_set_once() -> None:
    ledger = EffectLedger()
    ledger.tag("n1", Tag.NOT_OUR_BUILD)
    ledger.tag("n1", Tag.NOT_OUR_BUILD)
    assert ledger.tags("n1") == ["debugged a title we did not build"] and ledger.tags("n2") == []


# ---- what is still on (K9b B-R1) ---------------------------------------------------------------------
def test_left_on_names_each_live_effect_with_its_title_and_sends_nothing() -> None:
    ledger = EffectLedger()
    assert ledger.left_on("n1") == []
    ledger.begin("n1", T, effects.BREAK_ANY)
    ledger.begin("n1", "OTHER", effects.MEM_FREEZE)
    ledger.begin("n2", T, effects.BREAK_ANY)
    assert ledger.left_on("n1") == [f"break_any in {T}", "mem_freeze in OTHER"] and ledger.left_on("n3") == []
    assert not hasattr(ledger, "end_all") and not hasattr(ledger, "on_end") and not hasattr(effects, "END_PHASES")  # no async console hook to copy


def test_left_on_drops_an_effect_that_ended_by_itself() -> None:
    ledger, up = EffectLedger(), [True]
    ledger.begin("n1", T, effects.BREAK_ANY, alive=lambda: up[0])
    assert ledger.left_on("n1") == [f"break_any in {T}"]
    up[0] = False  # the catch ended
    assert ledger.left_on("n1") == []


# ---- the live record (S3) ---------------------------------------------------------------------------
def dead_pid() -> int:
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait()
    return done.pid


def test_the_entry_is_on_disk_before_the_effect_and_gone_after(tmp_path) -> None:
    ledger = EffectLedger(tmp_path)
    ledger.open_entry("n1", "mem_write", T)
    file = tmp_path / "effects-live-n1.json"
    assert json.loads(file.read_text())["entries"] == [{"kind": "mem_write", "title": T}] and json.loads(file.read_text())["server_pid"] == os.getpid()
    ledger.close_entry("n1", "mem_write", T)
    assert not file.exists()


def test_a_dead_servers_memory_write_shows_a_note_at_start(tmp_path) -> None:
    (tmp_path / "effects-live-n1.json").write_text(json.dumps({"server_pid": dead_pid(), "run": "r", "entries": [{"kind": "mem_write", "title": T}]}))
    fresh = EffectLedger(tmp_path)
    found = fresh.recover_at_start()
    assert [(s.console_id, s.kind) for s in found] == [("n1", "mem_write")]
    notes = fresh.status_section()["effects"]["notes"]
    assert notes == ["memory was written in the last run of n1; restart the title"]
    assert not (tmp_path / "effects-live-n1.json").exists()  # read once


def test_a_live_servers_record_is_left_alone(tmp_path) -> None:
    (tmp_path / "effects-live-n1.json").write_text(json.dumps({"server_pid": os.getppid(), "run": "r", "entries": [{"kind": "mem_write", "title": T}]}))
    fresh = EffectLedger(tmp_path)
    assert fresh.recover_at_start() == [] and fresh.status_section() == {} and (tmp_path / "effects-live-n1.json").exists()
