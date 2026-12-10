"""K10-3b step 3: a kit ``save_out`` / ``ext_out`` reaches the server's one ``EffectLedger`` under the 16-hex title id (K19), through the C rules."""

from __future__ import annotations

import pytest

from tests.fakes.kitapp import KitAppRig
from threeds_mcp.kit.client import KitClient
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

TITLE = "0004000000ABCDEF"
NAME = "my-game"  # a manifest name: never the key (K19)
KIT = Manifest("kit", "0004000000AABBCD", "kit", save_size=0)
SESSION = object()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def setup(tmp_path):
    rig = KitAppRig()
    rig.app.allow(f"{TITLE}\n")
    rig.app.archive.save = {"/slot0.sav": b"hello"}
    rig.app.archive.ext = {"/a.bin": b"abc"}
    ledger = EffectLedger(tmp_path / "eff")
    client = KitClient("n1", tmp_path, rig, rig.processes, rig, KIT, effects=ledger, run_id="r1", poll_s=0.0, max_polls=3)
    return client, rig, ledger


async def test_out_and_ext_out_make_require_save_copy_pass_for_the_hex_id(tmp_path):
    client, _, ledger = setup(tmp_path)
    with pytest.raises(Refused) as before:
        ledger.require_save_copy("n1", TITLE)
    assert before.value.reason is Reason.MEM_NO_SAVE_COPY
    await client.save(SESSION, TITLE.lower(), "out")  # the caller may type lower case: the key is the upper-case id
    with pytest.raises(Refused):
        ledger.require_save_copy("n1", TITLE)  # one pass is not both
    await client.save(SESSION, TITLE, "ext_out")
    ledger.require_save_copy("n1", TITLE)


async def test_the_manifest_name_is_not_a_key_and_another_title_or_console_gets_nothing(tmp_path):
    client, _, ledger = setup(tmp_path)
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "ext_out")
    for console, key in (("n1", NAME), ("n1", "0004000000112233"), ("n2", TITLE)):
        with pytest.raises(Refused):
            ledger.require_save_copy(console, key)


async def test_a_title_with_no_save_and_no_extdata_counts_as_none_and_passes(tmp_path):
    client, rig, ledger = setup(tmp_path)
    rig.app.archive.save = None
    rig.app.archive.ext = None
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "ext_out")
    ledger.require_save_copy("n1", TITLE)


async def test_a_failed_copy_records_nothing(tmp_path):
    client, rig, ledger = setup(tmp_path)
    rig.app.card.fail["write_new"] = -3
    with pytest.raises(Exception):  # noqa: B017, PT011  the Failed of fs_error
        await client.save(SESSION, TITLE, "out")
    rig.app.card.fail.clear()
    with pytest.raises(Refused):
        ledger.require_save_copy("n1", TITLE)


async def test_the_fresh_copy_of_a_cut_off_restore_is_recorded_through_the_kit_app(tmp_path):
    """K10-FIX2 m-a: archive_unsure carries fresh_manifest_sha, so the put-back of the fresh copy is not REFUSED bad_argument."""
    import zlib  # noqa: PLC0415

    from tests.fakes.kitapp import STATE  # noqa: PLC0415
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    client, rig, _ = setup(tmp_path)
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "out")
    fresh = next(c for c in client.copies() if c["seq"] == 2)
    line = f"abegin 9 save_in {TITLE} save fresh=2 pre=manifest:{fresh['manifest_sha']} copy=1"
    journal = rig.app.card.get(f"{STATE}/journal.txt") + f"{line} crc={zlib.crc32(line.encode()):08x}\n".encode()
    rig.app.card.put(f"{STATE}/journal.txt", journal)
    rig.app.archive.save = {"/slot0.sav": b"HALF-WRITTEN"}  # neither the old save nor the new one
    client.copies_path.unlink()  # the Mac forgot the copy (the power pull came before the answer): only the answer can bring it back
    assert client.copies() == []
    with pytest.raises(Unknown) as caught:
        await client.save(SESSION, TITLE, "wipe")
    assert caught.value.reason is Reason.ARCHIVE_UNSURE
    assert {"title": TITLE, "kind": "save", "seq": 2, "manifest_sha": fresh["manifest_sha"]} in client.copies()
    assert client.copies().count(fresh) == 1


async def test_a_write_whose_start_undo_ends_unsure_latches_unknown_through_the_kit_app(tmp_path):
    """K10-FIX2 N1: a start-time undo that turned unsure is UNKNOWN journal_unsure with its seq, never a plain REFUSED."""
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    client, rig, _ = setup(tmp_path)
    await client.locale(SESSION, TITLE, "eur", "fr")
    rig.app.card.put(f"/luma/titles/{TITLE}/locale.txt", "EUR HAND\n")
    other = KitClient("n1", tmp_path, rig, rig.processes, rig, KIT, run_id="r2", poll_s=0.0, max_polls=3)
    with pytest.raises(Unknown) as caught:
        await other.locale(SESSION, TITLE, "eur", "en")
    assert caught.value.reason is Reason.JOURNAL_UNSURE
    assert other.open_unsure() == [1]


async def test_an_undo_with_an_unsure_then_an_io_error_latches_unknown_with_the_seq_through_the_kit_app(tmp_path):
    """K10-FIX3 N1b: the client latches the seq; the old order answered FAILED with journal 0 and nothing was latched."""
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    other_title = "0004000000112233"
    client, rig, _ = setup(tmp_path)
    rig.app.allow(f"{TITLE}\n{other_title}\n")
    await client.locale(SESSION, TITLE, "eur", "fr")  # seq 1
    await client.locale(SESSION, other_title, "eur", "fr")  # seq 2, undone first
    rig.app.card.put(f"/luma/titles/{other_title}/locale.txt", "EUR HAND\n")
    first = f"/luma/titles/{TITLE}/locale.txt"
    rig.app.card.on_call = lambda name, path: -3 if name == "remove" and path == first else None
    other = KitClient("n1", tmp_path, rig, rig.processes, rig, KIT, run_id="r2", poll_s=0.0, max_polls=3)
    with pytest.raises(Unknown) as caught:
        await other.locale(SESSION, TITLE, "eur", "en")
    assert caught.value.reason is Reason.JOURNAL_UNSURE
    assert other.open_unsure() == [2]


async def test_the_fresh_copy_of_a_cut_off_restore_is_recorded_under_the_open_lines_title_not_the_requests(tmp_path):
    """K10-FIX3 m-c (1): the request is for another title; the cut-off line is TITLE's, so the fresh copy is TITLE's."""
    import zlib  # noqa: PLC0415

    from tests.fakes.kitapp import STATE  # noqa: PLC0415
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    asked = "0004000000112233"
    client, rig, _ = setup(tmp_path)
    rig.app.allow(f"{TITLE}\n{asked}\n")
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "out")
    fresh = next(c for c in client.copies() if c["seq"] == 2)
    line = f"abegin 9 save_in {TITLE} save fresh=2 pre=manifest:{fresh['manifest_sha']} copy=1"
    journal = rig.app.card.get(f"{STATE}/journal.txt") + f"{line} crc={zlib.crc32(line.encode()):08x}\n".encode()
    rig.app.card.put(f"{STATE}/journal.txt", journal)
    rig.app.archive.save = {"/slot0.sav": b"HALF-WRITTEN"}
    client.copies_path.unlink()
    with pytest.raises(Unknown) as caught:
        await client.save(SESSION, asked, "out")  # any save op runs the start check first
    assert caught.value.reason is Reason.ARCHIVE_UNSURE
    assert client.copies() == [{"title": TITLE, "kind": "save", "seq": 2, "manifest_sha": fresh["manifest_sha"]}]
    assert not [c for c in client.copies() if c["title"] == asked]


async def _cut_off_world(tmp_path):
    import zlib  # noqa: PLC0415

    from tests.fakes.kitapp import STATE  # noqa: PLC0415

    client, rig, _ = setup(tmp_path)
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "out")
    fresh = next(c for c in client.copies() if c["seq"] == 2)
    line = f"abegin 9 save_in {TITLE} save fresh=2 pre=manifest:{fresh['manifest_sha']} copy=1"
    rig.app.card.put(f"{STATE}/journal.txt", rig.app.card.get(f"{STATE}/journal.txt") + f"{line} crc={zlib.crc32(line.encode()):08x}\n".encode())
    rig.app.archive.save = {"/slot0.sav": b"HALF-WRITTEN"}
    client.copies_path.unlink()
    return client, rig, fresh


async def test_a_locale_after_a_cut_off_restore_latches_and_records_the_fresh_copy_through_the_kit_app(tmp_path):
    """K10-FIX4 step 3 and 4: locale runs the start check (fake), and its archive_unsure fresh copy is recorded (client)."""
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    client, _, fresh = await _cut_off_world(tmp_path)
    with pytest.raises(Unknown) as caught:
        await client.locale(SESSION, TITLE, "eur", "fr")
    assert caught.value.reason is Reason.ARCHIVE_UNSURE
    assert client.copies() == [{"title": TITLE, "kind": "save", "seq": 2, "manifest_sha": fresh["manifest_sha"]}]


async def test_a_status_after_a_cut_off_restore_latches_unknown_through_the_kit_app(tmp_path):
    """K10-FIX4 m-c(2) on the real C words: OK status with archive_unsure=<seq> latches, whatever copies are on record."""
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    client, _, fresh = await _cut_off_world(tmp_path)
    client._record_copy(TITLE, "save", 9, fresh["manifest_sha"])  # noqa: SLF001  a record with the cut-off seq's own number
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.ARCHIVE_UNSURE and "9" in caught.value.text


async def test_a_status_undo_all_after_a_cut_off_restore_records_the_fresh_copy_through_the_kit_app(tmp_path):
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    client, _, fresh = await _cut_off_world(tmp_path)
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION, undo_all=True)
    assert caught.value.reason is Reason.ARCHIVE_UNSURE
    assert {"title": TITLE, "kind": "save", "seq": 2, "manifest_sha": fresh["manifest_sha"]} in client.copies()


async def test_an_undo_all_with_an_unsure_then_an_io_error_latches_unknown_with_the_seq_through_the_kit_app(tmp_path):
    """K10-FIX4 N1c: the same-run undo_all path (no start undo): the unsure count wins over the I/O error."""
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    other_title = "0004000000112233"
    client, rig, _ = setup(tmp_path)
    rig.app.allow(f"{TITLE}\n{other_title}\n")
    await client.locale(SESSION, TITLE, "eur", "fr")  # seq 1
    await client.locale(SESSION, other_title, "eur", "fr")  # seq 2, undone first
    rig.app.card.put(f"/luma/titles/{other_title}/locale.txt", "EUR HAND\n")
    first = f"/luma/titles/{TITLE}/locale.txt"
    rig.app.card.on_call = lambda name, path: -3 if name == "remove" and path == first else None
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION, undo_all=True)
    assert caught.value.reason is Reason.JOURNAL_UNSURE
    assert client.open_unsure() == [2]
