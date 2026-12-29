"""FTP-F4 part a: ``n3ds_mkdir``, ``n3ds_rename`` and ``n3ds_rm`` over FTP through the real gate (FTP-PLAN section 6: T11 wiring, T19, T20).
The functions are proven in ``tests/files/test_ftp_change.py``; here only the wiring is: the road, the fence order, the marks and the latch."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_exists import free_port
from tests.link.test_ftp_put_tool import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.server.ftprun import NO_LOGIN_NOTICE

pytestmark = pytest.mark.anyio
A, B = "/3ds/a.txt", "/3ds/b.txt"


async def test_t19_mkdir_makes_a_folder_names_its_road_and_carries_the_notice_once(rigs):
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        first = await r.h.text("n3ds_mkdir", path="/3ds/new")
        assert first.startswith("OK") and '"route": "ftp"' in first and NO_LOGIN_NOTICE in first, first
        assert "/3ds/new" in card.dirs and r.stub.log == []
        again = await r.h.text("n3ds_mkdir", path="/3ds/new")
        assert again.startswith("FAILED") and '"code": "exists"' in again and NO_LOGIN_NOTICE not in again, again
        assert [c for c in card.commands if c.startswith("MKD")] == ["MKD /3ds/new"]  # the second call sent no MKD


async def test_t19_rename_and_rename_onto_an_existing_file(rigs):
    with ModelFtpd({A: b"AAA", "/3ds/c.txt": b"CCC"}) as card:
        r = rigs(card.port)
        clash = await r.h.text("n3ds_rename", source=A, target="/3ds/c.txt")
        assert clash.startswith("FAILED") and '"code": "exists"' in clash and card.files == {A: b"AAA", "/3ds/c.txt": b"CCC"}, clash
        assert not [c for c in card.commands if c.startswith("RNFR")]
        done = await r.h.text("n3ds_rename", source=A, target=B)
        assert done.startswith("OK") and '"route": "ftp"' in done and card.files == {B: b"AAA", "/3ds/c.txt": b"CCC"}, done


async def test_t19_rm_a_file_a_missing_name_and_a_full_folder(rigs):
    with ModelFtpd({A: b"AAA", "/3ds/d/x": b"x"}) as card:
        r = rigs(card.port)
        assert (await r.h.text("n3ds_rm", path=A)).startswith("OK") and A not in card.files
        gone = await r.h.text("n3ds_rm", path=A)
        assert gone.startswith("OK") and "already gone" in gone and '"deleted": false' in gone, gone
        full = await r.h.text("n3ds_rm", path="/3ds/d")
        assert full.startswith("FAILED") and "recursive=true" in full and "/3ds/d/x" in card.files, full
        assert r.stub.log == []


async def test_t20_rm_recursive_deletes_the_tree_and_a_sav_inside_refuses_it(rigs):
    tree = {"/3ds/t/a": b"a", "/3ds/t/s/b": b"b", "/3ds/u/a": b"a", "/3ds/u/s/deep.SAV": b"x"}
    with ModelFtpd(tree) as card:
        r = rigs(card.port)
        refused = await r.h.text("n3ds_rm", path="/3ds/u", recursive=True)
        assert refused.startswith("REFUSED path_policy") and not [c for c in card.commands if c.split(" ")[0] in ("DELE", "RMD")], refused
        done = await r.h.text("n3ds_rm", path="/3ds/t", recursive=True)
        assert done.startswith("OK") and '"entries": 4' in done and '"route": "ftp"' in done, done
        assert set(card.files) == {"/3ds/u/a", "/3ds/u/s/deep.SAV"}


async def test_t19_a_cut_rnto_with_no_reconnect_is_unknown_and_latched_for_every_road(rigs):
    with ModelFtpd({A: b"AAA"}, cut_at=("RNTO", "after"), refuse_reconnect=True) as card:
        r = rigs(card.port)
        text = await r.h.text("n3ds_rename", source=A, target=B)
        assert "UNKNOWN ftp_unsettled" in text and '"route": "ftp"' in text, text
        for tool, args in (("n3ds_mkdir", {"path": "/3ds/n"}), ("n3ds_rm", {"path": B}), ("n3ds_rename", {"source": B, "target": A})):
            assert "REFUSED latch_set" in await r.h.text(tool, **args), tool


async def test_t11_every_fence_is_wired_before_any_command(rigs):
    with ModelFtpd({"/3ds/plain": b"p"}, {"/3ds"}) as card:
        r = rigs(card.port)
        for tool, args in (("n3ds_mkdir", {"path": "/luma/mcp/x"}), ("n3ds_rename", {"source": "/3ds/plain", "target": "/3ds-mcp/kit/x"}),
                           ("n3ds_rm", {"path": "/3ds-mcp/probe/x"}), ("n3ds_rm", {"path": "/3ds/other/x.sav", "recursive": True}),
                           ("n3ds_mkdir", {"path": "/boot9strap/new"}), ("n3ds_rename", {"source": "/3ds/plain", "target": "/boot.3dsx"})):
            text = await r.h.text(tool, **args)
            assert text.startswith("REFUSED path_policy"), (tool, args, text)
        assert card.path_commands() == []  # auto looks for ftpd first: a connection is made, no command names a path


async def test_with_two_consoles_no_change_goes_over_ftp(rigs):
    with ModelFtpd({A: b"AAA"}) as card:
        r = rigs(card.port, consoles=2)
        for tool, args in (("n3ds_mkdir", {"path": "/3ds/n"}), ("n3ds_rename", {"source": A, "target": B}), ("n3ds_rm", {"path": A})):
            text = await r.h.text(tool, **args)
            assert text.startswith("REFUSED ftp_not_proven"), (tool, text)
        assert card.path_commands() == [] and card.files == {A: b"AAA"}


async def test_the_roads_named_by_route(rigs):
    r = rigs(free_port())
    for tool, args in (("n3ds_mkdir", {"path": "/3ds/n"}), ("n3ds_rename", {"source": A, "target": B}), ("n3ds_rm", {"path": A})):
        assert (await r.h.text(tool, route="ftp", **args)).startswith("REFUSED ftp_unreachable"), tool
        assert (await r.h.text(tool, route="bogus", **args)).startswith("REFUSED bad_argument"), tool
    for tool, args in (("n3ds_mkdir", {"path": "/3ds/n"}), ("n3ds_rename", {"source": A, "target": B})):
        assert (await r.h.text(tool, route="stock", **args)).startswith("REFUSED"), tool  # no such road
    assert r.stub.log == []
    text = await r.h.text("n3ds_mkdir", path="/3ds/n")  # auto with nothing on the port: the link's refusal plus the way out
    assert text.startswith("REFUSED") and "ftpd" in text, text


async def test_rm_gets_thirty_seconds_always(rigs):
    from threeds_mcp.files.tools import build_file_tools  # noqa: PLC0415

    r = rigs(free_port())
    spec = next(s for s in build_file_tools(r.rig.console, None, link_files=r.link_files, ftp=r.ftp) if s.name == "n3ds_rm")
    assert spec.budget.deadline_s == 30.0  # one number for every call: one entry over FTP needs 8 s and a finding out of 10.5 s
