"""K10-3b: the kit's 1d words reach the Mac as FAILED ``kit_refused`` with a hint, through the real C rules (tests/fakes/kitapp.py)."""

from __future__ import annotations

import pytest

from tests.fakes.kitapp import KitAppRig, core
from threeds_mcp.kit.client import SAVE_WORD_HINTS, KitClient
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Failed, Reason, Refused

pytestmark = pytest.mark.anyio

TITLE = "0004000000ABCDEF"  # a made-up id of tools/r14_fake_ids.txt
KIT = Manifest("kit", "0004000000AABBCD", "kit", save_size=0)
SESSION = object()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def rig_client(tmp_path):
    rig = KitAppRig()
    rig.app.allow(f"{TITLE}\n")
    rig.app.archive.save = {"/slot0.sav": b"hello"}
    client = KitClient("n1", tmp_path, rig, rig.processes, rig, KIT, effects=EffectLedger(tmp_path / "eff"), run_id="r1", poll_s=0.0, max_polls=3)
    return client, rig


def break_copy_bad(rig):
    rig.app.card.corrupt = {f"/luma/kit/saves/{TITLE}/1/files/slot0.sav"}


def break_unsupported(rig):
    rig.app.archive.save = {"/sé.sav": b"x"}


def break_path(rig):
    rig.app.no_hook = True


def break_fs(rig):
    rig.app.card.fail["write_new"] = -3


def break_journal(rig):
    rig.app.card.fail["append"] = -3


BREAKS = {"copy_bad": break_copy_bad, "save_unsupported": break_unsupported, "path_refused": break_path, "fs_error": break_fs, "journal_error": break_journal}


@pytest.mark.parametrize("word", sorted(BREAKS))
async def test_each_new_word_is_failed_kit_refused_with_the_word_and_its_hint(tmp_path, word):
    client, rig = rig_client(tmp_path)
    BREAKS[word](rig)
    with pytest.raises(Failed) as caught:
        await client.save(SESSION, TITLE, "out")
    assert caught.value.reason is Reason.KIT_REFUSED
    assert rig.app.answers[-1][2] == word, "the C rules said this word"
    assert word in caught.value.text and SAVE_WORD_HINTS[word] in caught.value.text
    assert not client.state_path.exists() or "latch" not in client.state_path.read_text(), "a failed copy is not an UNKNOWN latch"


async def test_a_new_word_is_failed_even_when_the_kit_says_refused(tmp_path):
    from threeds_mcp.kit.client import KitResult  # noqa: PLC0415

    with pytest.raises(Failed) as caught:
        KitClient._map(KitResult(1, "REFUSED", "fs_error", "0" * 8, 1, {}))
    assert caught.value.reason is Reason.KIT_REFUSED


async def test_a_refused_title_stays_refused(tmp_path):
    client, _ = rig_client(tmp_path)
    with pytest.raises(Refused) as caught:
        await client.save(SESSION, "0004000000112233", "out")
    assert caught.value.reason is Reason.KIT_REFUSED and "title_not_listed" in caught.value.text


def test_every_word_of_the_c_save_table_is_hinted_or_has_its_own_mapping():
    k = core()
    words = {k.s_word(i).decode() for i in range(1, 15)}
    own = {"bad_argument", "archive_open_failed", "extdata_id_unknown", "save_copy_foreign", "restore_refused", "restore_partial", "archive_unsure",
           "seq_taken", "journal_full"}  # answered with the kit_refused text, restore_*/archive_unsure with their own reasons
    assert words - own == set(SAVE_WORD_HINTS), sorted(words - own - set(SAVE_WORD_HINTS))
