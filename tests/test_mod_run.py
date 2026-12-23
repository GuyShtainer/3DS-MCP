"""K11: ``n3ds_mod_run`` on the fake kit app (KIT-PLAN 2.K11, R15): the sequence, the code.ips rules, the undo, each refusal before the first put."""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest

from tests.kit_run_support import KIT, LISTED, OFFLINE, OWNED, SESSION, make
from threeds_mcp.install import link_launch
from threeds_mcp.install.link_launch import build_link_hooks
from threeds_mcp.kit.client import KitClient
from threeds_mcp.kit.tools import RunDeps, build_kit_tools
from threeds_mcp.run.effects import CODE_IPS, ROMFS_MOD
from threeds_mcp.link import client as link
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.results import Reason, Refused, ResultClass, Unknown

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


async def test_two_files_that_differ_only_in_case_are_refused_before_any_put(tmp_path, local):
    """KIT-JOIN-FIX L3: the card ignores case, so the second staged file would replace the first."""
    r = make(tmp_path)
    with pytest.raises(Refused) as caught:
        await run(r, {"A.bin": local["rom"], "a.bin": local["ips"]})
    assert caught.value.reason is Reason.BAD_ARGUMENT and r.rig.puts == []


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


@pytest.mark.parametrize("rel", ["../x", "a/../../x", "/abs", "a b", "", "a//b", "C:\\x", "a/./b", ".", "a/.../b", "x.", "a./b"])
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


# ---- the K11 as-built review's fixes (H1, H2, M1, M2, M3, M4) ---------------------------------------------------------------
async def test_staged_files_sit_where_the_kit_app_reads_them(tmp_path, local):
    """H1: romfs files go under ``romfs/`` and ``code.ips`` at the folder's top (kitops.c:428-431); the fake refuses anything else."""
    r = make(tmp_path)
    await copied(r, OWNED)
    await run(r, {"code.ips": local["ips"], "dir/title.bin": local["rom"]}, app="own-app")
    assert sorted(p.split("/", 5)[5] for p in r.rig.puts) == ["code.ips", "romfs/dir/title.bin"]
    assert r.rig.app.card.get(f"/luma/titles/{OWNED}/romfs/dir/title.bin") == b"replacement bytes"


async def test_game_patching_is_asked_as_on_off(tmp_path, local):
    """H2: the status words are ``on`` and ``off``; anything but ``on`` refuses before any put."""
    r = make(tmp_path)
    original = r.client.status

    async def odd(session, *, undo_all=False):
        reply = await original(session, undo_all=undo_all)
        return type(reply)(reply.n, {**reply.fields, "game_patching": "unknown"}, reply.journal)

    r.client.status = odd  # type: ignore[method-assign]
    with pytest.raises(Refused) as caught:
        await run(r, {"a.bin": local["rom"]})
    assert caught.value.reason is Reason.GAME_PATCHING_OFF and r.rig.puts == []


async def test_a_failed_ledger_entry_means_no_write(tmp_path, local):
    """M1: ``open_entry`` raising OSError stops before ``mod_write``: nothing put, nothing live."""
    r = make(tmp_path)
    await copied(r, OWNED)

    def broken(*_a):
        raise OSError("disk")

    r.ledger.open_entry = broken  # type: ignore[method-assign]
    with pytest.raises(OSError):
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert r.rig.puts == [] and r.ledger.live_effects("n1", OWNED) == []


async def test_an_audit_oserror_after_the_write_leaves_the_row_the_record_and_the_tag(tmp_path, local):
    r = make(tmp_path)
    await copied(r, OWNED)

    def broken(*_a):
        raise OSError("disk")

    r.ledger.audit = broken  # type: ignore[method-assign]
    with pytest.raises(OSError):
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert r.rig.app.card.get(f"/luma/titles/{OWNED}/code.ips") is not None  # the card did change
    assert r.ledger.live_effects("n1", OWNED) == [CODE_IPS] and Tag.CODE_PATCHED.value in r.ledger.tags("n1")
    assert {"kind": CODE_IPS, "title": OWNED} in r.ledger._read_entries("n1")  # noqa: SLF001


async def test_an_unknown_from_the_write_leaves_the_row_the_record_and_the_tag(tmp_path, local):
    r = make(tmp_path)
    await copied(r, OWNED)

    async def lost(*_a, **_k):
        raise Unknown(Reason.KIT_NO_RESULT, "no result of ours")

    r.client.mod_write = lost  # type: ignore[method-assign]
    with pytest.raises(Unknown):
        await run(r, {"code.ips": local["ips"], "x.bin": local["rom"]}, app="own-app")
    assert sorted(r.ledger.live_effects("n1", OWNED)) == sorted([CODE_IPS, ROMFS_MOD]) and Tag.CODE_PATCHED.value in r.ledger.tags("n1")
    assert {"kind": CODE_IPS, "title": OWNED} in r.ledger._read_entries("n1")  # noqa: SLF001
    assert r.arm.title_launches == []


async def test_a_refused_write_ends_the_records_it_opened(tmp_path, local):
    r = make(tmp_path, owned_check=False)
    await copied(r, LISTED)
    with pytest.raises(Refused):
        await run(r, {"code.ips": local["ips"]})  # the kit's own rule refuses a listed code.ips
    assert r.ledger.live_effects("n1", LISTED) == [] and r.ledger._read_entries("n1") == []  # noqa: SLF001


async def test_the_audit_line_has_no_old_hash_and_names_the_outcome(tmp_path, local):
    r = make(tmp_path, run_dir=tmp_path / "run")
    await run(r, {"a.bin": local["rom"]})
    line = json.loads((tmp_path / "run" / "effects.jsonl").read_text().splitlines()[0])
    assert line["old_sha256"] is None and line["result"] == "written"
    r.rig.app.game_patching_on = False
    with pytest.raises(Refused):
        await run(r, {"b.bin": local["rom"]})  # refused at the status: before the records, so no line
    r.rig.app.game_patching_on = True
    r.rig.app.card.put("/3ds-mcp/kit/junk", b"")
    r.client.mod_write = _refusing  # type: ignore[method-assign]
    with pytest.raises(Refused):
        await run(r, {"c.bin": local["rom"]})
    assert json.loads((tmp_path / "run" / "effects.jsonl").read_text().splitlines()[-1])["result"] == "refused"


async def _refusing(*_a, **_k):
    raise Refused(Reason.KIT_REFUSED, "no")


def test_run_deps_has_no_fail_open_default():
    """M2: every seam of ``RunDeps`` but ``shot`` is a required field."""
    fields = {f.name: f for f in dataclasses.fields(RunDeps)}
    defaulted = {n for n, f in fields.items() if f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING}
    assert defaulted == {"shot"}


async def test_undo_all_kills_a_title_of_this_run_first(tmp_path, local):
    """M3 (N9): the title launched with this run's mod is killed before the kit's ``undo all``."""
    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    target = f"/luma/titles/{LISTED}/romfs/a.bin"
    order: list[str] = []
    kill = r.arm.kill

    async def kill_noting(session, manifest):
        order.append(f"kill {manifest.name} (file there: {r.rig.app.card.get(target) is not None})")
        return await kill(session, manifest)

    r.deps.kill = kill_noting
    result = await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
    assert result.cls is ResultClass.OK and order == ["kill listed-app (file there: True)"]
    assert r.rig.app.card.get(target) is None and r.ledger.live_effects("n1", LISTED) == []


async def test_undo_all_with_a_title_that_cannot_be_ended_sends_no_undo(tmp_path, local):
    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    r.arm.killable = False
    sent = len(r.rig.writes)
    result = await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
    assert "could not be ended" in result.text and result.data["stuck"] == ["listed-app"]
    assert len(r.rig.writes) == sent and r.rig.app.card.get(f"/luma/titles/{LISTED}/romfs/a.bin") is not None
    assert r.ledger.live_effects("n1", LISTED) == [ROMFS_MOD]


async def test_undo_all_with_a_close_refused_lists_the_title_and_says_close_it_from_home(tmp_path, local):
    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    r.arm.close_refused = True
    sent = len(r.rig.writes)
    result = await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
    assert result.cls is ResultClass.OK and "not undone" in result.text and "close it from HOME" in result.text
    assert result.data["stuck"] == ["listed-app"] and len(r.rig.writes) == sent  # no undo was sent
    assert r.ledger.live_effects("n1", LISTED) == [ROMFS_MOD]


async def test_undo_all_with_nothing_launched_kills_nothing(tmp_path):
    r = make(tmp_path)
    await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
    assert r.arm.kills == []


def test_both_run_tools_need_the_link_launch_flag(tmp_path):
    """M4."""
    specs = {s.name: s for s in build_kit_tools(make(tmp_path).client, make(tmp_path).deps)}
    assert specs["n3ds_plugin_run"].required_flags == specs["n3ds_mod_run"].required_flags == ("link_launch_app",)


def test_the_plugin_and_mod_run_budgets_grow_with_the_bytes_and_stop_at_the_cap(tmp_path, monkeypatch):
    """KIT-JOIN-FIX step 6: base + bytes / the slow-link floor, capped; a missing file adds nothing."""
    from threeds_mcp.kit import tools as kit_tools

    r = make(tmp_path)
    specs = {s.name: s for s in build_kit_tools(r.client, r.deps)}
    big, small = tmp_path / "big.bin", tmp_path / "small.bin"
    big.write_bytes(b"x" * (10 * kit_tools.UPLOAD_BYTES_PER_S))  # 10 s at the floor
    small.write_bytes(b"x")
    plug, mod = specs["n3ds_plugin_run"], specs["n3ds_mod_run"]
    base = kit_tools.RUN_CALL_BUDGET_S
    assert plug.budget_for({"local_3gx": str(small)}).deadline_s == pytest.approx(base, abs=0.01)
    assert plug.budget_for({"local_3gx": str(big)}).deadline_s == pytest.approx(base + 10.0, abs=0.01)
    assert mod.budget_for({"files": {"a": str(big), "b": str(big), "c": str(tmp_path / "none")}}).deadline_s == pytest.approx(base + 20.0, abs=0.01)
    assert mod.budget_for({}).deadline_s == base
    huge = tmp_path / "huge.bin"
    huge.write_bytes(b"x" * (200 * kit_tools.UPLOAD_BYTES_PER_S))
    monkeypatch.setattr(kit_tools, "RUN_CALL_CAP_S", base + 50.0)
    assert mod.budget_for({"files": {"h": str(huge)}}).deadline_s == base + 50.0


class _ListRunner:
    """A runner whose one link call answers with ``got`` (the console's title list as the link settled it)."""

    async def decide(self, tool, *, bit, link_only):
        return SimpleNamespace(refusal=None, route="link")

    async def run(self, session, tool, name, with_box, **kw):
        with_box(SimpleNamespace(last_status=None), 5.0)


def _real_owned(monkeypatch, got):
    """The real ``link_hooks.owned`` over a fake link whose TITLE_LIST settles as ``got``."""
    monkeypatch.setattr(link_launch, "LinkTitles", lambda lk: SimpleNamespace(list=lambda budget: got))
    return build_link_hooks(_ListRunner()).owned


def _listing(*entries):
    return link.Settled(link.ResultKind.OK, "ok", "", "", b"", SimpleNamespace(find=lambda tid: next((e for e in entries if e.title_id == tid), None)))


async def test_code_ips_passes_the_owned_check_on_the_consoles_real_list(tmp_path, local, monkeypatch):
    owned = _real_owned(monkeypatch, _listing(SimpleNamespace(title_id=int(OWNED, 16), owned=True)))
    r = make(tmp_path, owned=owned)
    put_untouched_files(r)
    await copied(r, OWNED)
    result = await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert result.cls is ResultClass.OK and len(r.guard.asked) == 1


async def test_code_ips_on_a_title_the_list_marks_not_owned_is_refused_before_any_kit_write(tmp_path, local, monkeypatch):
    owned = _real_owned(monkeypatch, _listing(SimpleNamespace(title_id=int(OWNED, 16), owned=False)))
    r = make(tmp_path, owned=owned)
    await copied(r, OWNED)
    writes = len(r.rig.puts)
    with pytest.raises(Refused) as caught:
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert caught.value.reason is Reason.KIT_REFUSED and len(r.rig.puts) == writes and r.rig.app.mod_writes == [] and r.guard.asked == []


@pytest.mark.parametrize("got", [
    link.Settled(link.ResultKind.FAILED, "io", "", "", b"", None),
    link.Settled(link.ResultKind.UNKNOWN, "lost", "", "", b"", None),
    _listing(),  # the title is absent from the list
])
async def test_a_title_list_failure_or_an_absent_title_counts_as_not_owned(tmp_path, local, monkeypatch, got):
    r = make(tmp_path, owned=_real_owned(monkeypatch, got))
    await copied(r, OWNED)
    with pytest.raises(Refused) as caught:
        await run(r, {"code.ips": local["ips"]}, app="own-app")
    assert caught.value.reason is Reason.KIT_REFUSED and r.rig.app.mod_writes == [] and r.guard.asked == []


# ---- LF-CLOSE-FIX1 H: the kit undo with the real arming and the real ``confirm_closed`` -------------------------------------------
async def _real_kill_rig(r, rig, monkeypatch_calls):
    """Wire ``deps.kill`` to the real ``LaunchArming.kill`` (closes refused) over the next-app rig's client; the title is launched there."""
    from tests.test_kill_app_close import refusing  # noqa: PLC0415
    from tests.test_launch_link import Man, counts  # noqa: PLC0415
    from threeds_mcp.gdb.arming import LaunchArming  # noqa: PLC0415

    arming = LaunchArming(rig.client, refusing(rig, counts(), caught=False))
    await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]

    async def kill(session, manifest):
        monkeypatch_calls.append(manifest.name)
        return await arming.kill(None, Man())  # type: ignore[arg-type]

    r.deps.kill = kill
    return arming, Man


async def test_undo_all_after_a_hand_close_and_n3ds_kill_works_with_the_real_confirm_closed(isolated_env, tmp_path, monkeypatch, local):
    from tests.next_app_support import next_app_rig  # noqa: PLC0415

    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    calls: list[str] = []
    async with next_app_rig(tmp_path / "gdb", monkeypatch) as rig:
        arming, Man = await _real_kill_rig(r, rig, calls)
        rig.g.stub.processes[:] = [p for p in rig.g.stub.processes if p.name != "0MCPTEST"]  # the person closed it from HOME
        assert await arming.kill(None, Man()) is True  # n3ds_kill saw it gone: the client forgot the title
        result = await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
        assert result.cls is ResultClass.OK and "stuck" not in result.data and "not undone" not in result.text
        assert r.rig.app.card.get(f"/luma/titles/{LISTED}/romfs/a.bin") is None and r.ledger.live_effects("n1", LISTED) == []


async def test_an_undo_all_whose_later_kit_step_failed_works_the_second_time(isolated_env, tmp_path, monkeypatch, local):
    from tests.next_app_support import next_app_rig  # noqa: PLC0415

    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    calls: list[str] = []
    async with next_app_rig(tmp_path / "gdb", monkeypatch) as rig:
        _, _ = await _real_kill_rig(r, rig, calls)
        rig.g.stub.processes[:] = [p for p in rig.g.stub.processes if p.name != "0MCPTEST"]
        real_status = r.client.status
        failures = [True]

        async def status(session, undo_all=False):
            if failures:
                failures.clear()
                raise OSError("the kit step failed")
            return await real_status(session, undo_all=undo_all)

        r.client.status = status  # type: ignore[method-assign]
        with pytest.raises(OSError):
            await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
        second = await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
        assert second.cls is ResultClass.OK and "not undone" not in second.text
        assert calls == ["listed-app"]  # the ended title was dropped: the second undo did not look for it again


async def test_an_undo_all_with_an_unreadable_process_list_still_raises(tmp_path, local):
    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})

    async def kill(session, manifest):
        raise Refused(Reason.GDB_UNAVAILABLE, "the process list cannot be read")

    r.deps.kill = kill
    with pytest.raises(Refused):
        await r.tools["n3ds_kit_status"](SESSION, undo_all=True)


async def test_undo_all_with_the_close_switch_on_and_the_app_listed_still_sends_no_close_and_no_undo(isolated_env, tmp_path, monkeypatch, local):
    """The opt-in hand close belongs to the client's own n3ds_kill; the kit undo's kill never reaches it."""
    import dataclasses  # noqa: PLC0415

    from tests.next_app_support import next_app_rig  # noqa: PLC0415
    from tests.test_kill_app_close import refusing  # noqa: PLC0415
    from tests.test_launch_link import Man, counts  # noqa: PLC0415
    from threeds_mcp.gdb.arming import LaunchArming  # noqa: PLC0415

    r = make(tmp_path)
    await run(r, {"a.bin": local["rom"]})
    called: list[str] = []

    async def hand_close(session, title_id_hex):
        called.append(title_id_hex)

    async with next_app_rig(tmp_path / "gdb", monkeypatch) as rig:
        hooks = dataclasses.replace(refusing(rig, counts(), caught=False), hand_close=hand_close)
        arming = LaunchArming(rig.client, hooks)
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]

        async def kill(session, manifest):
            return await arming.kill(None, Man())  # type: ignore[arg-type]

        r.deps.kill = kill
        sent = len(r.rig.writes)
        result = await r.tools["n3ds_kit_status"](SESSION, undo_all=True)
        assert "not undone" in result.text and result.data["stuck"] == ["listed-app"]
        assert called == [] and rig.closed == 0 and len(r.rig.writes) == sent
