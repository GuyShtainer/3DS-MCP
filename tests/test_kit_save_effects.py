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
