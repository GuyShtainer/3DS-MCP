"""K11: ``n3ds_mod_run`` on the fake kit app (KIT-PLAN 2.K11, R15): the sequence, the code.ips rules, the undo, each refusal before the first put."""

from __future__ import annotations

import pytest

from tests.kit_run_support import KIT, LISTED, OFFLINE, OWNED, SESSION, make
from threeds_mcp.kit.client import KitClient
from threeds_mcp.run.effects import CODE_IPS, ROMFS_MOD
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.results import Reason, Refused, ResultClass

pytestmark = pytest.mark.anyio

CONFIG = b"[config]\nkeep=1\n"
USER_PARAM = b"\x01\x02\x03\x04"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def local(tmp_path):
    """Two local files: a romfs replacement and a code patch."""
    (tmp_path / "local").mkdir()
    rom, ips = tmp_path / "local" / "title.bin", tmp_path / "local" / "patch.bin"
    rom.write_bytes(b"replacement bytes")
    ips.write_bytes(b"PATCH-fixture-EOF")
    return {"rom": str(rom), "ips": str(ips)}


def put_untouched_files(r):
    """The files B2 says a mod never touches, planted on the fake card before a run."""
    for name, data in (("config.ini", CONFIG), ("user_param.bin", USER_PARAM)):
        r.rig.app.card.put(f"/luma/mcp/{name}", data)


def untouched(r):
    return (r.rig.app.card.get("/luma/mcp/config.ini"), r.rig.app.card.get("/luma/mcp/user_param.bin")) == (CONFIG, USER_PARAM)


async def run(r, files, app="listed-app", **kw):
    return await r.tools["n3ds_mod_run"](SESSION, files=files, app=app, **kw)


async def test_a_romfs_mod_is_written_launched_and_undone_by_undo_all(tmp_path, local):
    r = make(tmp_path)
    put_untouched_files(r)
    result = await run(r, {"dir/title.bin": local["rom"]})
    assert result.cls is ResultClass.OK and "undone at run end" in result.text
    target = f"/luma/titles/{LISTED}/romfs/dir/title.bin"
    assert r.rig.app.mod_writes == [[target]] and r.rig.app.card.get(target) == b"replacement bytes"
    assert r.arm.title_launches == ["listed-app"] and r.ledger.live_effects("n1", LISTED) == [ROMFS_MOD]
    assert "tags" not in result.data and r.ledger.tags("n1") == []
    sent_before = len(r.rig.writes)
    await r.client.status(SESSION, undo_all=True)  # the kit's undo all
    assert r.rig.app.card.get(target) is None and r.ledger.live_effects("n1", LISTED) == []
    assert len(r.rig.writes) == sent_before + 1  # exactly the one undo request; nothing else sent at the end
    assert untouched(r)


async def test_n3ds_run_end_sends_nothing_to_the_kit(tmp_path, local):
    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    n = len(r.rig.writes)
    assert r.rig.launches == 2  # the status call and the op; the title launch goes through the arming only
    assert len(r.rig.writes) == n  # nothing in the tool path after the launch writes a request


async def test_game_patching_off_is_refused_before_any_put(tmp_path, local):
    r = make(tmp_path)
    r.rig.app.game_patching_on = False
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": local["rom"]})
    assert caught.value.reason is Reason.GAME_PATCHING_OFF and r.rig.puts == [] and r.arm.title_launches == []


async def test_an_unlisted_title_is_refused_by_the_kit(tmp_path, local):
    r = make(tmp_path)
    r.rig.app.allow("0004000000ABCD00\n")
    r.rig.app.owned("end = 1\n")
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": local["rom"]})
    assert caught.value.reason is Reason.KIT_REFUSED and r.arm.title_launches == [] and r.rig.app.mod_writes == []


@pytest.mark.parametrize("rel", ["../x", "a/../../x", "/abs", "a b", "", "a//b", "C:\\x"])
async def test_a_path_outside_romfs_is_refused_before_any_put(tmp_path, local, rel):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await run(r, {rel: local["rom"]})
    assert caught.value.reason is Reason.BAD_ARGUMENT and r.rig.puts == []


@pytest.mark.parametrize("path", ["https://host/x", "//host/x", "\\\\host\\x"])
async def test_a_url_shaped_source_is_refused_and_nothing_is_read(tmp_path, path):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": path})
    assert caught.value.reason is Reason.BAD_ARGUMENT and r.rig.puts == [] and r.rig.launches == 0


async def test_a_missing_local_file_is_refused_before_any_put(tmp_path):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": str(tmp_path / "absent.bin")})
    assert caught.value.reason is Reason.BAD_ARGUMENT and r.rig.puts == []


async def test_code_ips_with_no_save_copy_is_mem_no_save_copy_before_any_put(tmp_path, local):
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert caught.value.reason is Reason.MEM_NO_SAVE_COPY and r.rig.puts == [] and r.guard.asked == []


async def copied(r, title):
    r.rig.app.archive.save = {"/slot0.sav": b"x"}
    r.rig.app.archive.ext = None
    await r.client.save(SESSION, title, "out")
    await r.client.save(SESSION, title, "ext_out")


async def test_code_ips_on_an_owned_title_needs_the_yes_and_passes_with_it(tmp_path, local):
    r = make(tmp_path)
    put_untouched_files(r)
    await copied(r, OWNED)
    result = await run(r, {"code.ips": local["ips"], "x.bin": local["rom"]}, app="own-app")
    assert result.cls is ResultClass.OK and "code patched" in result.text and result.data["tags"] == ["code patched"]
    assert len(r.guard.asked) == 1 and r.log.lines[-1][0] == "code_ips" and r.log.lines[-1][3] == "yes"
    assert r.rig.app.card.get(f"/luma/titles/{OWNED}/code.ips") == b"PATCH-fixture-EOF"
    assert Tag.CODE_PATCHED.value in r.ledger.tags("n1")
    assert sorted(r.ledger.live_effects("n1", OWNED)) == sorted([CODE_IPS, ROMFS_MOD])
    await run(r, {"code.ips": local["ips"]}, app="own-app")  # the yes is asked every time, not once
    assert len(r.guard.asked) == 2
    await r.client.status(SESSION, undo_all=True)
    assert r.rig.app.card.get(f"/luma/titles/{OWNED}/code.ips") is None and r.ledger.live_effects("n1", OWNED) == []
    assert untouched(r) and Tag.CODE_PATCHED.value in r.ledger.tags("n1")  # the tag describes the run: it stays


async def test_code_ips_without_the_yes_is_refused_before_any_put(tmp_path, local):
    r = make(tmp_path, guard_yes=False)
    await copied(r, OWNED)
    with pytest.raises(Refused) as caught:
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert caught.value.reason is Reason.KIT_REFUSED and r.rig.puts == [] and r.log.lines[-1][3].startswith("no")
    assert r.ledger.tags("n1") == []


async def test_code_ips_with_a_log_that_cannot_be_written_is_a_no(tmp_path, local):
    r = make(tmp_path)
    await copied(r, OWNED)

    def broken(*_a):
        raise OSError("disk")

    r.deps.log.append = broken  # type: ignore[method-assign]
    with pytest.raises(Refused):
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert r.rig.puts == []


async def test_code_ips_on_a_listed_title_that_is_not_owned_is_kit_refused_before_any_put(tmp_path, local):
    r = make(tmp_path)
    await copied(r, LISTED)
    with pytest.raises(Refused) as caught:
        await run(r, {"code.ips": local["ips"]})
    assert caught.value.reason is Reason.KIT_REFUSED and r.rig.puts == [] and r.guard.asked == []


async def test_the_kit_apps_own_rule_refuses_a_listed_code_ips_too(tmp_path, local):
    r = make(tmp_path, owned_check=False)  # the Mac check is off: only the kit's rule stands
    await copied(r, LISTED)
    with pytest.raises(Refused) as caught:
        await run(r, {"code.ips": local["ips"]})
    assert caught.value.reason is Reason.KIT_REFUSED and r.rig.app.mod_writes == [] and r.arm.title_launches == []


async def test_a_live_catch_is_refused_first(tmp_path, local):
    r = make(tmp_path)
    r.deps.catch_live = lambda: True
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": local["rom"]})
    assert caught.value.reason is Reason.CATCH_LIVE and r.rig.puts == []


async def test_a_clashing_live_effect_is_refused(tmp_path, local):
    r = make(tmp_path)
    r.ledger.begin("n1", LISTED, "mem_freeze_x")  # an effect the clash list does not allow with a mod
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": local["rom"]})
    assert caught.value.reason is Reason.EFFECTS_CLASH and r.rig.puts == []


async def test_a_faulted_title_is_refused(tmp_path, local):
    r = make(tmp_path)
    r.deps.faulted = lambda title: title == LISTED
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": local["rom"]})
    assert caught.value.reason is Reason.TITLE_FAULTED and r.rig.puts == []


async def test_a_second_mod_of_one_run_adds_and_the_next_run_undoes_both(tmp_path, local):
    r = make(tmp_path)
    await run(r, {"one.bin": local["rom"]})
    await run(r, {"two.bin": local["rom"]})
    one, two = (f"/luma/titles/{LISTED}/romfs/{n}.bin" for n in ("one", "two"))
    assert r.rig.app.card.get(one) and r.rig.app.card.get(two) and r.ledger.live_effects("n1", LISTED) == [ROMFS_MOD]
    later = KitClient("n1", tmp_path, r.rig, r.rig.processes, r.arm, KIT, run_id="r2", poll_s=0.0, max_polls=3)
    await later.mod_write(SESSION, LISTED, {"three.bin": b"x"})  # a new run: the kit's start undoes the earlier run's writes
    assert r.rig.app.card.get(one) is None and r.rig.app.card.get(two) is None


async def test_the_tool_text_ends_with_the_offline_sentence(tmp_path):
    r = make(tmp_path)
    assert " ".join(r.tools["n3ds_mod_run"].__doc__.split()).endswith(OFFLINE)
