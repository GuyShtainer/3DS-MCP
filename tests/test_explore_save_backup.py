"""``explore.allow.backup_save``: a console explore of an app with a save backs it up first, or refuses before any press."""

from __future__ import annotations

import hashlib

import pytest

from tests.recipe_rf_support import make_manifest
from threeds_mcp.explore.allow import backup_save
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.server.results import Reason, Refused

FAKE_ID = "000400000F3DE7E0"  # tools/r14_fake_ids.txt: a made-up id
SAVE = "sdmc:/3ds-mcp/fakeapp/a.sav"
CAP = 4096

pytestmark = pytest.mark.anyio


class Card:
    """An in-memory card with the two reads the copy uses; every call is logged and nothing can be written."""

    def __init__(self, files, *, fail_read=False):
        self.files, self.fail_read, self.log = dict(files), fail_read, []

    async def exists_many(self, paths):
        self.log.append(("exists_many", tuple(paths)))
        return [p in self.files for p in paths]

    async def read_chunk(self, path, offset, count):
        self.log.append(("read", path, offset, count))
        if self.fail_read:
            raise FilesFailed("read broke", Reason.SAVE_COPY_SHORT)
        return self.files[path][offset : offset + count]


def saved_manifest(**kw):
    base = {"title_id": FAKE_ID, "kill_safe": True, "save_size": 10000, "saves": (SAVE,), "save_copy_kib": 64}
    base.update(kw)
    return make_manifest(**base)


async def test_the_backup_is_made_verified_and_recorded(tmp_path):
    data = bytes(range(256)) * 40  # 10240 bytes: three transfers
    card = Card({SAVE: data})
    result = await backup_save(card, saved_manifest(), tmp_path, cap_bytes=CAP)
    assert result is not None
    assert result.files == ((SAVE, len(data), hashlib.sha1(data).hexdigest()),)  # noqa: S324
    assert (result.folder / "00-a.sav").read_bytes() == data
    assert {entry[0] for entry in card.log} == {"exists_many", "read"}  # reads only


async def test_a_failed_backup_refuses_and_leaves_no_copy(tmp_path):
    card = Card({SAVE: b"x" * 100}, fail_read=True)
    with pytest.raises(Refused) as info:
        await backup_save(card, saved_manifest(), tmp_path, cap_bytes=CAP)
    assert "backup" in info.value.text
    assert not any((tmp_path / "save-copy").iterdir())  # no partial folder stays


async def test_a_missing_save_file_refuses_before_any_read(tmp_path):
    card = Card({})
    with pytest.raises(Refused) as info:
        await backup_save(card, saved_manifest(), tmp_path, cap_bytes=CAP)
    assert info.value.reason is Reason.SAVE_MISSING
    assert not [entry for entry in card.log if entry[0] == "read"]


async def test_a_declared_save_with_no_listed_file_refuses(tmp_path):
    card = Card({})
    with pytest.raises(Refused) as info:
        await backup_save(card, saved_manifest(saves=()), tmp_path, cap_bytes=CAP)
    assert "backed up" in info.value.text
    assert card.log == []


async def test_save_size_zero_skips_the_backup(tmp_path):
    card = Card({SAVE: b"x"})
    assert await backup_save(card, saved_manifest(save_size=0), tmp_path, cap_bytes=CAP) is None
    assert card.log == [] and not (tmp_path / "save-copy").exists()


async def test_a_copy_short_by_one_byte_refuses(tmp_path):
    card = Card({SAVE: b"x" * 99 + b"}"})  # Luma cannot return a trailing }: the tail is unverifiable by one byte
    with pytest.raises(Refused) as info:
        await backup_save(card, saved_manifest(), tmp_path, cap_bytes=CAP)
    assert "one byte short" in info.value.text
