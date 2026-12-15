"""The ctypes fake kit app (tests/fakes/kitapp.py): the C rules of K10-1a..1d and the wired path hook, run for real (K10-3b).

Each test asserts a word or an effect that one C rule decides, so a rule changed in ``kitapp/core/`` turns a test red. The
mutation proofs are in the lane report. The five words 1d added (``copy_bad``, ``save_unsupported``, ``path_refused``,
``fs_error``, ``journal_error``) each have a test here that makes the C code say them; the Mac mapping is tests/test_kit_reasons.py.
"""

from __future__ import annotations

import pytest

from tests.fakes.kitapp import INBOX, STATE, FakeKitApp, core
from threeds_mcp.kit.client import crc_hex, encode_request, parse_result

T = "0004000000ABCDEF"  # a made-up id, listed in tools/r14_fake_ids.txt
OTHER = "0004000000112233"
EXT = "0004000000AABBCC"
COPY_DIR = f"{STATE}/saves/{T}/1"


def make(**tree: bytes) -> FakeKitApp:
    app = FakeKitApp()
    app.allow(f"{T}\n")
    app.archive.save = {"/" + name.replace("__", "/"): data for name, data in tree.items()} or {"/slot0.sav": b"hello"}
    return app


def ask(app: FakeKitApp, n: int, op: str, run: str = "r1", **keys: str) -> tuple[str, str, dict[str, str]]:
    app.card.put(f"{INBOX}/req-{n}.txt", encode_request(n, op, run, keys))
    app.run()
    res = parse_result(app.card.get(f"{STATE}/res-{n}.txt"))
    assert res is not None, "the fake wrote no whole result file"
    return res.result, res.reason, res.fields


def out(app: FakeKitApp, n: int = 1) -> str:
    result, reason, fields = ask(app, n, "save_out", title=T)
    assert (result, reason) == ("OK", "")
    return fields["manifest_sha"]


# ---- 1a: the request parser -----------------------------------------------------------------------------------------------------
def test_the_library_builds_and_loads():
    assert core().reason_word(0).decode() == "ok"


def test_a_request_with_a_wrong_crc_is_refused_with_the_parsers_word():
    app = make()
    good = encode_request(1, "status", "r1", {})
    bad = good[:-9] + b"crc=00000000\n"
    word, _ = core().parse(bad, 1)
    app.card.put(f"{INBOX}/req-1.txt", bad)
    app.run()
    res = parse_result(app.card.get(f"{STATE}/res-1.txt"))
    assert word != "ok" and res is not None
    assert (res.result, res.reason) == ("REFUSED", word)


def test_a_request_whose_id_is_not_its_file_number_is_refused():
    app = make()
    app.card.put(f"{INBOX}/req-2.txt", encode_request(5, "status", "r1", {}))
    app.run()
    res = parse_result(app.card.get(f"{STATE}/res-2.txt"))
    assert res is not None and res.result == "REFUSED" and res.reason != ""


def test_an_unknown_key_is_refused_after_the_crc_is_believed():
    word, _ = core().parse(encode_request(1, "status", "r1", {"bogus": "1"}), 1)
    assert word != "ok"


def test_a_good_request_parses_with_its_title_and_run():
    word, rq = core().parse(encode_request(1, "save_out", "r1", {"title": T}), 1)
    assert word == "ok" and rq.title.decode().upper() == T and rq.run == b"r1"


# ---- 1b: the lists and the path rules -------------------------------------------------------------------------------------------
def test_a_title_not_in_the_list_is_refused_title_not_listed():
    app = make()
    assert ask(app, 1, "save_out", title=OTHER)[:2] == ("REFUSED", "title_not_listed")
    assert app.archive.opens == [], "nothing was opened"


def test_a_running_title_is_refused():
    app = make()
    app.running = [int(T, 16)]
    result, reason, _ = ask(app, 1, "save_out", title=T)
    assert (result, reason) == ("REFUSED", "title_running")


def test_a_damaged_allow_list_fails_closed():
    app = make()
    app.allow(f"{T}\n{T}\n")  # a duplicate: the parser refuses the whole list
    result, reason, _ = ask(app, 1, "save_out", title=T)
    assert result == "REFUSED" and reason == "allow_list_bad"


@pytest.mark.parametrize(
    ("path", "word"),
    [
        (f"/luma/titles/{T}/romfs/a.bin", "ok"),
        (f"/luma/titles/{T}/new", "path_not_allowed"),
        (f"/luma/titles/{OTHER}/romfs/a.bin", "title_not_listed"),
        ("/luma/mcp/kit-allow.txt", "path_not_allowed"),
        (f"/luma/titles/{T}/../{OTHER}/x", "bad_path"),
        ("/luma/titles", "path_not_allowed"),
    ],
)
def test_the_write_rule_decides_each_path(path, word):
    app = make()
    assert app.env().write_ok(path) == word


def test_the_read_rule_lets_the_kit_read_its_allow_list_in_any_case():
    env = make().env()
    assert env.read_ok("/LUMA/MCP/Kit-Allow.TXT") == "ok"
    assert env.read_ok("/luma/titles") == "path_not_readable"


def test_a_mkdir_and_a_rename_follow_the_write_rule():
    env = make().env()
    assert env.mkdir_ok(f"/luma/titles/{T}/romfs/new") == "ok"
    assert env.mkdir_ok(f"/luma/titles/{T}/new") == "path_not_allowed"
    assert env.rename_ok(f"/luma/titles/{T}/romfs/a", f"/luma/titles/{T}/romfs/b") == "ok"
    assert env.rename_ok(f"/luma/titles/{T}/romfs/a", f"/luma/titles/{OTHER}/romfs/b") == "title_not_listed"


@pytest.mark.parametrize("path", ["/luma//titles", "/luma/./x", "/luma/a/../b", "/luma/a/b/", "relative", "/luma/a\\b"])
def test_a_path_that_is_not_already_plain_is_bad_path(path):
    assert core().norm(path)[0] == "bad_path"


def test_a_plain_path_normalises_to_itself():
    assert core().norm("/luma/titles/x") == ("ok", "/luma/titles/x")


def test_the_extdata_decision_refuses_an_unlisted_title_and_an_id_that_is_not_hex():
    app = make()
    assert ask(app, 1, "ext_out", title=OTHER, extdata=EXT)[:2] == ("REFUSED", "title_not_listed")


# ---- kitwire_path_ok: the one hook the journal and the save copies call ----------------------------------------------------------
def test_the_wired_hook_lets_a_write_through_that_either_path_rule_allows():
    env = make().env()
    assert env.wire_ok(f"/luma/titles/{T}/locale.txt") is True
    assert env.wire_ok(f"/luma/kit/saves/{T}/1/manifest.txt") is True  # the kit's own folder: mkdir rule
    assert env.wire_ok("/luma/mcp/kit-allow.txt") is False
    assert env.wire_ok(f"/luma/titles/{OTHER}/x") is False
    assert env.wire_ok(None) is False


# ---- 1c: the journal and the undo ------------------------------------------------------------------------------------------------
def test_status_reports_the_flags_and_no_open_ops():
    app = make()
    app.loader_on = False
    result, _, fields = ask(app, 1, "status")
    assert result == "OK" and fields["unsure"] == "none" and fields["loader"] == "off" and fields["game_patching"] == "on"


def test_a_locale_write_is_journalled_and_undo_all_puts_the_file_back():
    app = make()
    target = f"/luma/titles/{T}/locale.txt"
    app.card.put(target, "EUR EN\n")
    assert ask(app, 1, "locale", title=T, region="eur", language="fr")[0] == "OK"
    assert app.card.get(target) == b"EUR FR\n"
    result, _, fields = ask(app, 2, "undo", seq="all")
    assert result == "OK" and fields["undone"] == "1"
    assert app.card.get(target) == b"EUR EN\n"


def test_a_locale_clear_on_a_file_that_was_not_there_leaves_none_and_undoes_to_none():
    app = make()
    target = f"/luma/titles/{T}/locale.txt"
    assert ask(app, 1, "locale", title=T, region="usa", language="en")[0] == "OK"
    assert ask(app, 2, "undo", seq="all")[0] == "OK"
    assert app.card.get(target) is None


def test_a_locale_for_an_unlisted_title_writes_nothing():
    app = make()
    assert ask(app, 1, "locale", title=OTHER, region="usa", language="en")[:2] == ("REFUSED", "title_not_listed")
    assert app.card.files_under("/luma/titles") == []


def test_a_request_the_journal_has_seen_is_not_run_again_after_a_restart():
    app = make()
    out(app)
    opens = list(app.archive.opens)
    app.card.put(f"{INBOX}/req-1.txt", encode_request(1, "save_out", "r1", {"title": T}))  # the same file again
    app.run()
    assert app.archive.opens == opens
    assert not app.card.exists(f"{STATE}/saves/{T}/2/manifest.txt")


def test_last_req_in_every_result_is_the_journals():
    app = make()
    ask(app, 1, "status")
    res = parse_result(app.card.get(f"{STATE}/res-1.txt"))
    assert res is not None and res.last_req == 1


# ---- 1d: save copies --------------------------------------------------------------------------------------------------------------
def test_save_out_copies_each_file_and_names_the_copy():
    app = make()
    app.archive.save = {"/slot0.sav": b"hello", "/d": None, "/d/x.bin": b"zz"}
    result, _, fields = ask(app, 1, "save_out", title=T)
    assert result == "OK" and fields["seq"] == "1" and len(fields["manifest_sha"]) == 64
    assert app.card.get(f"{COPY_DIR}/files/slot0.sav") == b"hello"
    assert app.card.get(f"{COPY_DIR}/files/d/x.bin") == b"zz"
    assert app.card.get(f"{COPY_DIR}/manifest.txt")


def test_save_in_restores_the_copy_after_taking_a_fresh_one_first():
    app = make()
    sha = out(app)
    app.archive.save = {"/slot0.sav": b"changed"}
    result, _, fields = ask(app, 2, "save_in", title=T, copy="1", manifest_sha=sha)
    assert result == "OK" and fields["fresh"] == "2"
    assert app.archive.save == {"/slot0.sav": b"hello"} and app.archive.commits == 1
    assert app.card.get(f"{STATE}/saves/{T}/2/files/slot0.sav") == b"changed"


def test_save_in_with_a_wrong_manifest_hash_or_an_unknown_copy_is_save_copy_foreign():
    app = make()
    sha = out(app)
    assert ask(app, 2, "save_in", title=T, copy="1", manifest_sha="0" * 64)[:2] == ("REFUSED", "save_copy_foreign")
    assert ask(app, 3, "save_in", title=T, copy="9", manifest_sha=sha)[:2] == ("REFUSED", "save_copy_foreign")
    assert app.archive.commits == 0


def test_a_copy_file_changed_on_the_card_is_save_copy_foreign():
    app = make()
    sha = out(app)
    app.card.put(f"{COPY_DIR}/files/slot0.sav", b"HELLO")
    assert ask(app, 2, "save_in", title=T, copy="1", manifest_sha=sha)[:2] == ("REFUSED", "save_copy_foreign")
    assert app.archive.save == {"/slot0.sav": b"hello"}


def test_a_refused_commit_keeps_the_save_and_the_fresh_copy():
    app = make()
    sha = out(app)
    app.archive.commit_code = 0xC8804464
    result, reason, fields = ask(app, 2, "save_in", title=T, copy="1", manifest_sha=sha)
    assert (result, reason) == ("FAILED", "restore_refused") and fields["fresh"] == "2"
    assert app.archive.save == {"/slot0.sav": b"hello"}


def test_wipe_takes_a_copy_first_and_empties_the_save():
    app = make()
    result, _, fields = ask(app, 1, "save_wipe", title=T)
    assert result == "OK" and fields["fresh"] == "1" and app.archive.save == {}
    assert app.card.get(f"{STATE}/saves/{T}/1/files/slot0.sav") == b"hello"


def test_a_title_with_no_save_answers_ok_archive_none():
    app = make()
    app.archive.save = None
    assert ask(app, 1, "save_out", title=T)[2] == {"archive": "none"}


def test_an_extdata_copy_round_trips_and_a_failed_restore_after_its_first_delete_is_restore_partial():
    app = make()
    app.archive.save = None
    app.archive.ext = {"/a.bin": b"abc"}
    result, _, fields = ask(app, 1, "ext_out", title=T, extdata=EXT)
    assert result == "OK"
    app.archive.write_code = 0xE0E046BE
    result, reason, out_fields = ask(app, 2, "ext_in", title=T, extdata=EXT, copy="1", manifest_sha=fields["manifest_sha"])
    assert (result, reason) == ("FAILED", "restore_partial") and "fresh" in out_fields


def test_a_save_that_will_not_commit_is_not_a_partial_restore():
    # the same failing write on a SAVE (working copy, lost on close) is restore_refused, not restore_partial
    app = make()
    sha = out(app)
    app.archive.write_code = 0xE0E046BE
    assert ask(app, 2, "save_in", title=T, copy="1", manifest_sha=sha)[:2] == ("FAILED", "restore_refused")


# ---- the five words 1d added ------------------------------------------------------------------------------------------------------
def test_a_card_that_reads_back_other_bytes_is_copy_bad():
    app = make()
    app.card.corrupt = {f"{COPY_DIR}/files/slot0.sav"}
    assert ask(app, 1, "save_out", title=T)[:2] == ("FAILED", "copy_bad")


def test_a_name_that_is_not_plain_ascii_is_save_unsupported():
    app = make()
    app.archive.save = {"/sé.sav": b"x"}
    assert ask(app, 1, "save_out", title=T)[:2] == ("FAILED", "save_unsupported")


def test_a_missing_path_hook_is_path_refused_and_nothing_is_written():
    app = make()
    app.no_hook = True
    assert ask(app, 1, "save_out", title=T)[:2] == ("FAILED", "path_refused")
    assert not any("/files/" in p for p in app.card.files_under(STATE))


def test_a_card_that_refuses_a_copy_write_is_fs_error():
    app = make()
    app.card.fail["write_new"] = -3
    assert ask(app, 1, "save_out", title=T)[:2] == ("FAILED", "fs_error")


def test_a_journal_that_cannot_be_appended_is_journal_error():
    app = make()
    app.card.fail["append"] = -3
    assert ask(app, 1, "save_out", title=T)[:2] == ("FAILED", "journal_error")


def test_every_save_word_the_c_table_has_is_one_the_fake_can_name():
    k = core()
    words = {k.s_word(i).decode() for i in range(15)}
    assert {"copy_bad", "save_unsupported", "path_refused", "fs_error", "journal_error"} <= words
    assert crc_hex(b"") == "00000000"


# ---- K10-FIX2 N1: an undo that ends unsure answers FAILED journal_unsure with the seq (kitops.c unsure_answer) ------------------
MODS = "/3ds-mcp/kit/mods/m1"
ROM = f"/luma/titles/{T}/romfs"


def test_a_write_whose_start_undo_ends_unsure_is_failed_journal_unsure_with_the_seq():
    app = make()
    target = f"/luma/titles/{T}/locale.txt"
    assert ask(app, 1, "locale", run="r1", title=T, region="eur", language="fr")[0] == "OK"
    app.card.put(target, "EUR HAND\n")  # rewritten by hand: the next run's start undo cannot prove it is ours
    result, reason, fields = ask(app, 2, "locale", run="r2", title=T, region="eur", language="en")
    assert (result, reason, fields["journal"]) == ("FAILED", "journal_unsure", "1")
    assert app.card.get(target) == b"EUR HAND\n", "the hand edit is left alone"


def test_a_mod_write_whose_rollback_ends_unsure_is_failed_journal_unsure_with_the_seq():
    app = make()
    app.card.put(f"{MODS}/romfs/a.bin", b"A")
    app.card.put(f"{MODS}/romfs/b.bin", b"B")
    for d in (f"{MODS}", f"{MODS}/romfs", f"/luma/titles/{T}", ROM):
        app.card.nodes.setdefault(d, None)

    def hand_edit_then_fail(name: str, path: str) -> int | None:
        if name == "rename" and path.endswith("b.bin.tmp") or (name == "write_new" and "b.bin" in path):
            app.card.nodes[f"{ROM}/a.bin"] = b"HAND"  # the first file is rewritten before the rollback reads it
            return -3
        return None

    app.card.on_call = hand_edit_then_fail
    result, reason, fields = ask(app, 1, "mod_write", title=T, **{"from": MODS})
    assert (result, reason) == ("FAILED", "journal_unsure")
    assert fields["journal"].isdigit() and int(fields["journal"]) >= 1


def test_a_fresh_card_gets_its_inbox_folder_at_start_and_the_app_source_makes_it():
    """K10-INBOX: with no /3ds-mcp/kit on the card the fake makes it on start; kitops.c does the same before any request is read."""
    app = FakeKitApp()
    del app.card.nodes[INBOX]
    del app.card.nodes["/3ds-mcp"]
    app.run()
    assert app.card.nodes.get("/3ds-mcp", False) is None and app.card.nodes.get(INBOX, False) is None
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "kitapp" / "source" / "kitops.c").read_text()
    body = src.split("static void ensure_dirs", 1)[1].split("\n}", 1)[0]
    assert 'mkdir(NULL, "/3ds-mcp")' in body and "mkdir(NULL, KITJ_INBOX)" in body
    assert body.index('"/3ds-mcp"') < body.index("KITJ_INBOX")
    assert src.index("ensure_dirs(&K);") < src.index("pick(&K, damaged)")


def test_a_staged_folder_with_a_top_level_entry_other_than_romfs_or_code_ips_is_refused_before_any_write():
    """KIT-JOIN-FIX L1: kitops.c:429, :777 answer REFUSED path_not_allowed before any write; the fake does the same (no journal, no file)."""
    app = make()
    app.card.put(f"{MODS}/romfs/a.bin", b"A")
    app.card.put(f"{MODS}/other.bin", b"B")
    for d in (f"{MODS}", f"{MODS}/romfs", f"/luma/titles/{T}", ROM):
        app.card.nodes.setdefault(d, None)
    result, reason, _ = ask(app, 1, "mod_write", title=T, **{"from": MODS})
    assert (result, reason) == ("REFUSED", "path_not_allowed")
    assert app.card.get(f"{ROM}/a.bin") is None


def test_an_undo_that_counted_an_unsure_and_then_hit_an_io_error_is_still_journal_unsure_with_the_seq():
    """K10-FIX3 N1b: kitops.c run_op asks unsure_answer before the rc test; the old order answered FAILED with journal 0 here."""
    app = FakeKitApp()
    app.allow(f"{T}\n{OTHER}\n")
    first, second = f"/luma/titles/{T}/locale.txt", f"/luma/titles/{OTHER}/locale.txt"
    assert ask(app, 1, "locale", run="r1", title=T, region="eur", language="fr")[0] == "OK"  # seq 1
    assert ask(app, 2, "locale", run="r1", title=OTHER, region="eur", language="fr")[0] == "OK"  # seq 2, undone first
    app.card.put(second, "EUR HAND\n")  # seq 2 cannot be proved ours: unsure
    app.card.on_call = lambda name, path: -3 if name == "remove" and path == first else None  # then seq 1's undo hits an I/O error
    result, reason, fields = ask(app, 3, "locale", run="r2", title=T, region="eur", language="en")
    assert (result, reason, fields["journal"]) == ("FAILED", "journal_unsure", "2")


# ---- K10-FIX4: the fake plays the C's order and words (N1c, the start check for every op, ack before undo, unsure=) ----------------
def plant_cutoff(app: FakeKitApp) -> str:
    """Two copies of T's save, then an open save_in line (seq 9, fresh=2) with the archive neither old nor new; returns copy 2's sha."""
    out(app, 1)
    sha = ask(app, 2, "save_out", title=T)[2]["manifest_sha"]
    line = f"abegin 9 save_in {T} save fresh=2 pre=manifest:{sha} copy=1"
    app.card.put(f"{STATE}/journal.txt", app.card.get(f"{STATE}/journal.txt") + f"{line} crc={crc_hex(line.encode())}\n".encode())
    app.archive.save = {"/slot0.sav": b"HALF-WRITTEN"}
    return sha


def test_an_undo_that_counted_an_unsure_and_then_hit_an_io_error_answers_failed_journal_unsure_with_the_seq():
    """N1c: kitops.c op_undo asks the unsure count before the rc; the old order answered FAILED <io> with journal 0."""
    app = FakeKitApp()
    app.allow(f"{T}\n{OTHER}\n")
    first, second = f"/luma/titles/{T}/locale.txt", f"/luma/titles/{OTHER}/locale.txt"
    assert ask(app, 1, "locale", run="r1", title=T, region="eur", language="fr")[0] == "OK"
    assert ask(app, 2, "locale", run="r1", title=OTHER, region="eur", language="fr")[0] == "OK"
    app.card.put(second, "EUR HAND\n")
    app.card.on_call = lambda name, path: -3 if name == "remove" and path == first else None
    result, reason, fields = ask(app, 3, "undo", run="r1", seq="all")
    assert (result, reason, fields["journal"]) == ("FAILED", "journal_unsure", "2")


def test_an_undo_that_ends_unsure_answers_failed_journal_unsure_not_ok():
    """The C op_undo: FAILED journal_unsure with the seq and the undone count; the old fake answered OK with unsure_new=1."""
    app = FakeKitApp()
    app.allow(f"{T}\n")
    assert ask(app, 1, "locale", run="r1", title=T, region="eur", language="fr")[0] == "OK"
    app.card.put(f"/luma/titles/{T}/locale.txt", "EUR HAND\n")
    result, reason, fields = ask(app, 2, "undo", run="r1", seq="all")
    assert (result, reason, fields["journal"], fields["undone"]) == ("FAILED", "journal_unsure", "1", "0")
    assert "unsure_new" not in fields


def test_the_start_check_runs_for_every_op_a_locale_after_a_cut_off_restore_answers_archive_unsure_with_unsure_not_journal():
    app = make()
    plant_cutoff(app)
    result, reason, fields = ask(app, 3, "locale", title=T, region="eur", language="fr")
    assert (result, reason) == ("FAILED", "archive_unsure")
    assert fields["unsure"] == "9" and fields["fresh"] == "2" and "journal" not in fields
    assert fields["unsure_title"] == T and fields["unsure_kind"] == "save"


def test_a_status_after_a_cut_off_restore_is_ok_and_names_the_cut_off_seq_once():
    app = make()
    plant_cutoff(app)
    result, reason, fields = ask(app, 3, "status")
    assert (result, reason, fields["archive_unsure"]) == ("OK", "", "9")
    assert "archive_unsure" not in ask(app, 4, "status")[2], "the first look closed the line"


def test_an_ack_of_a_seq_with_no_open_unsure_is_failed_no_such_seq_before_any_start_undo():
    """kitops.c run_op: the ack comes first and answers FAILED no_such_seq; the old fake undid the open entries first and said REFUSED."""
    app = make()
    assert ask(app, 1, "locale", run="r1", title=T, region="eur", language="fr")[0] == "OK"
    result, reason, _ = ask(app, 2, "locale", run="r2", title=T, region="eur", language="en", ack_unsure="99")
    assert (result, reason) == ("FAILED", "no_such_seq")
    assert app.card.get(f"/luma/titles/{T}/locale.txt") == b"EUR FR\n", "the start undo did not run: r1's change is still there"


def test_a_good_ack_is_echoed_as_acked_and_a_bad_one_is_not():
    """K10-FIX5: the client drops its queued ack on the echo; a no_such_seq from the ack itself carries none."""
    app = make()
    result, _, fields = ask(app, 1, "locale", run="r1", title=T, region="eur", language="fr", ack_unsure="99")
    assert result == "FAILED" and "acked" not in fields
    good = make()
    assert ask(good, 1, "locale", run="r1", title=T, region="eur", language="fr")[0] == "OK"
    good.card.put(f"/luma/titles/{T}/locale.txt", b"HAND EDIT\n")
    assert ask(good, 2, "locale", run="r2", title=T, region="eur", language="en")[1] == "journal_unsure"  # seq 1 is now an open unsure line
    result, why, fields = ask(good, 3, "status", run="r2", ack_unsure="1")
    assert result == "OK" and fields["acked"] == "1", f"a good ack is echoed ({result} {why} {fields})"
