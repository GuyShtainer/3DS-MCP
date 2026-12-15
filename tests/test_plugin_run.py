"""K11: ``n3ds_plugin_run`` on the fake kit app (KIT-PLAN 2.K11): the sequence, and each refusal before the first put."""

from __future__ import annotations

import hashlib

import pytest

from tests.kit_run_support import LISTED, OFFLINE, SESSION, make
from threeds_mcp.install import scan
from threeds_mcp.run.effects import PLUGIN
from threeds_mcp.server.results import Reason, Refused, ResultClass

pytestmark = pytest.mark.anyio

PLUGIN_BYTES = b"3GX0 a test plugin"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gx(tmp_path):
    path = tmp_path / "plug.3gx"
    path.write_bytes(PLUGIN_BYTES)
    return path


async def test_the_sequence_scans_puts_arms_and_launches(tmp_path, gx):
    r = make(tmp_path)
    result = await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert result.cls is ResultClass.OK and result.data["app"] == "listed-app"
    sha = hashlib.sha256(PLUGIN_BYTES).hexdigest()
    assert r.rig.puts == [f"/3ds-mcp/kit/plugins/{sha}.3gx"]
    assert r.rig.app.plugin_paths == r.rig.puts  # the kit app armed exactly that file
    assert r.vetted == [gx] and r.arm.title_launches == ["listed-app"] and r.arm.catches == [False]
    assert r.ledger.live_effects("n1", LISTED) == [PLUGIN]


async def test_catch_is_passed_to_the_launch(tmp_path, gx):
    r = make(tmp_path)
    await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app", catch=True)
    assert r.arm.catches == [True]


async def test_loader_off_is_refused_before_any_put(tmp_path, gx):
    r = make(tmp_path)
    r.rig.app.loader_on = False
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.PLUGIN_LOADER_OFF
    assert r.rig.puts == [] and r.arm.title_launches == [] and r.ledger.live_effects("n1", LISTED) == []


async def test_the_kits_own_loader_off_answer_maps_to_the_same_reason(tmp_path, gx):
    r = make(tmp_path)
    original = r.client.status

    async def stale_status(session, *, undo_all=False):  # a status that missed the change: the kit's own rule is the wall
        reply = await original(session, undo_all=undo_all)
        r.rig.app.loader_on = False
        return reply

    r.client.status = stale_status  # type: ignore[method-assign]
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.PLUGIN_LOADER_OFF and r.arm.title_launches == []


async def test_a_file_without_a_clean_build_record_is_refused_before_any_put(tmp_path, gx):
    r = make(tmp_path, untracked="the file's SHA-256 is not the one in the build record")
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.C10_UNTRACKED
    assert r.rig.puts == [] and r.rig.launches == 0


async def test_scan_hits_need_the_yes_and_a_no_puts_nothing(tmp_path, gx):
    hits = (scan.Hit("service", "ptm:sysm", "exheader"),)
    no = make(tmp_path / "a", hits=hits, guard_yes=False)
    (tmp_path / "a").mkdir(exist_ok=True)
    with pytest.raises(Refused) as caught:
        await no.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.C10_SCAN_HIT and no.guard.asked and no.rig.puts == []
    yes = make(tmp_path, hits=hits, guard_yes=True)
    result = await yes.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert result.cls is ResultClass.OK and yes.guard.asked and yes.log.lines[0][0] == "c10_scan"


async def test_a_secure_value_hit_has_no_yes_window(tmp_path, gx):
    r = make(tmp_path, hits=(scan.Hit(scan.SECURE_VALUE_KIND, "x", "symtab"),))
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.C10_SECURE_VALUE and r.guard.asked == [] and r.rig.puts == []


async def test_a_live_catch_is_refused_first(tmp_path, gx):
    r = make(tmp_path)
    r.deps.catch_live = lambda: True
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.CATCH_LIVE and r.vetted == [] and r.rig.puts == []


async def test_a_title_the_kit_does_not_list_is_refused_by_the_kit(tmp_path, gx):
    r = make(tmp_path)
    r.rig.app.allow(f"{LISTED}\n")  # the own app is neither listed nor... it is owned, so list only an unrelated id
    r.rig.app.owned("end = 1\n")
    r.rig.app.allow("0004000000ABCD00\n")
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.KIT_REFUSED and r.arm.title_launches == []


@pytest.mark.parametrize("name", ["plug.zip", "plug"])
async def test_only_a_3gx_is_taken(tmp_path, name):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(tmp_path / name), app="listed-app")
    assert caught.value.reason is Reason.BAD_ARGUMENT and r.vetted == []


@pytest.mark.parametrize("path", ["https://host/x.3gx", "//host/x.3gx"])
async def test_a_url_shaped_path_is_refused_and_nothing_is_read(tmp_path, path):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=path, app="listed-app")
    assert caught.value.reason is Reason.BAD_ARGUMENT and r.vetted == [] and r.rig.puts == []


async def test_an_unknown_app_is_refused_and_the_tool_text_ends_with_the_offline_sentence(tmp_path, gx):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="nope")
    assert caught.value.reason is Reason.BAD_ARGUMENT
    assert " ".join(r.tools["n3ds_plugin_run"].__doc__.split()).endswith(OFFLINE)


async def test_without_the_deps_the_tool_is_kit_absent(tmp_path, gx):
    from threeds_mcp.kit.tools import build_kit_tools

    r = make(tmp_path)
    tool = {s.name: s.fn for s in build_kit_tools(r.client, None)}["n3ds_plugin_run"]
    with pytest.raises(Refused) as caught:
        await tool(SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.KIT_ABSENT


async def test_loader_unknown_is_refused_before_any_put(tmp_path, gx):
    """H2: the status answers ``loader=unknown``: fail closed."""
    r = make(tmp_path)
    r.rig.app.loader_unknown = True
    with pytest.raises(Refused) as caught:
        await r.tools["n3ds_plugin_run"](SESSION, local_3gx=str(gx), app="listed-app")
    assert caught.value.reason is Reason.PLUGIN_LOADER_OFF and r.rig.puts == [] and r.arm.title_launches == []
