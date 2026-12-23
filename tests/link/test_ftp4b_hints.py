"""FTP-F4 part b, step 6: the tools that stay link only say what to do instead over FTP. The advice is proven true first
(``n3ds_ls`` and ``n3ds_get`` over FTP read a crash dump folder), then each of the three refusals carries it and makes no connection."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_put_tool import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture

pytestmark = pytest.mark.anyio
DUMPS = "/luma/dumps/arm11"
DUMP = f"{DUMPS}/crash_20260101_000000.dmp"


async def test_the_crash_advice_is_true_ls_and_get_over_ftp_read_the_dump_folder(rigs):
    with ModelFtpd({DUMP: b"DUMPBYTES"}, {"/luma", "/luma/dumps", DUMPS}) as card:
        r = rigs(card.port)
        listing = await r.h.text("n3ds_ls", path=f"sdmc:{DUMPS}", route="ftp")
        assert listing.startswith("OK") and "crash_20260101_000000.dmp" in listing, listing
        got = await r.h.text("n3ds_get", path=f"sdmc:{DUMP}", route="ftp")
        assert got.startswith("OK") and '"route": "ftp"' in got and '"size": 9' in got, got


async def test_the_three_link_only_tools_refuse_with_their_hint_and_make_no_ftp_connection(rigs):
    with ModelFtpd({DUMP: b"x"}, {"/luma", "/luma/dumps", DUMPS}) as card:
        r = rigs(card.port)
        want = {
            "n3ds_crash_list": ({}, "n3ds_ls", "n3ds_get", "sdmc:/luma/dumps/arm11"),
            "n3ds_crash_get": ({"name": "crash_20260101_000000.dmp"}, "n3ds_ls", "n3ds_get", "sdmc:/luma/dumps/arm11"),
            "n3ds_find": ({"pattern": "*.dmp", "root": "/luma/dumps"}, "n3ds_ls", "one folder at a time"),
        }
        for tool, (args, *words) in want.items():
            text = await r.h.text(tool, **args)
            assert text.startswith("REFUSED") and "over FTP" in text, (tool, text)
            for word in words:
                assert word in text, (tool, word, text)
        assert card.connections == 0 and r.stub.log == []
