"""FTPFIX M1: on ``auto`` the FTP fence runs only once ftpd is there. With ftpd closed a save goes on to the stock road with the
stock road's own rules; with ftpd open a save stays REFUSED and stock is not tried. ``route="ftp"`` keeps the fence in front."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_exists import free_port
from tests.link.test_ftp_put_tool import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.files import ftpput
from threeds_mcp.files.ftpfence import SAVE_FIX

pytestmark = pytest.mark.anyio
SAV = "sdmc:/3ds-mcp/z.sav"


async def test_m1_ftpd_closed_a_save_goes_to_stock_with_stocks_own_words_for_put_then_rm(rigs):
    r = rigs(free_port())
    put = await r.put(data=b"hello", path=SAV)  # the fake console runs the test app: stock's own rule refuses a save, in stock's words
    assert "save-file put refused" in put and SAVE_FIX not in put and '"route": "ftp"' not in put, put
    rm = await r.h.text("n3ds_rm", path=SAV)  # stock deletes only what this server made: its own words again
    assert SAVE_FIX not in rm and '"route": "ftp"' not in rm and "over FTP" not in rm, rm


async def test_m1_ftpd_closed_a_big_host_file_gets_stock_words_not_ftps_limit(rigs):
    r = rigs(free_port())
    text = await r.put(data=b"x" * (ftpput.FTP_PUT_CAP_BYTES + 1), path="/3ds-mcp/up.bin")
    assert str(ftpput.FTP_PUT_CAP_BYTES) not in text and "over FTP" not in text, text


async def test_m1_ftpd_open_a_save_stays_refused_and_stock_is_not_tried(rigs):
    with ModelFtpd({}, {"/3ds-mcp", "/3ds-mcp/testapp"}) as card:
        r = rigs(card.port)
        put = await r.put(data=b"hello", path=SAV)
        assert put.startswith("REFUSED path_policy") and SAVE_FIX in put and '"route": "ftp"' in put, put
        rm = await r.h.text("n3ds_rm", path=SAV)
        assert rm.startswith("REFUSED path_policy") and '"route": "ftp"' in rm, rm
        assert card.path_commands() == [] and r.stub.log == []


async def test_m1_route_ftp_keeps_the_fence_in_front(rigs):
    with ModelFtpd({}, {"/3ds-mcp"}) as card:
        r = rigs(card.port)
        for text in (await r.put(path=SAV, route="ftp"), await r.h.text("n3ds_rm", path=SAV, route="ftp")):
            assert text.startswith("REFUSED path_policy"), text
        assert card.connections == 0
