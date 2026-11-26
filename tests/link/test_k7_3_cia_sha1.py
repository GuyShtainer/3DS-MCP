"""K7-3 Part A: the real ``n3ds_title_install`` OK result names the SHA-1 of the CIA it delivered (``cia_sha1``), the key the recipe
runner's install check reads. Through the same rig as the M7-2 install tests (fake console, generated CIA, made-up title id)."""

import hashlib
from pathlib import Path

import pytest

from tests.link.test_m7_2 import TID, TRig, cia_file, trig  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture

pytestmark = pytest.mark.anyio


async def test_the_install_ok_result_carries_the_sha1_of_the_delivered_cia(trig):
    t = trig()
    path = cia_file(t, pad=20000)
    text = await t.text("n3ds_title_install", path=path, app="app1")
    assert text.startswith("OK"), text
    assert f'"cia_sha1": "{hashlib.sha1(Path(path).read_bytes()).hexdigest()}"' in text, text
    assert t.ops().list().value.find(TID).owned
