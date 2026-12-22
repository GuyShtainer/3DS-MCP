"""HF-L2: ``n3ds_find`` over the link, the scrub of title-id names and the hiding of game file names (the C1-HF-L2 brief)."""

from __future__ import annotations

import json
import struct

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeLister, FakeVFileStub, build_sdfiles, open_run
from tests.link.test_m6b_fix import Tools
from tests.link.test_routing import SCALE, anyio_backend, make  # noqa: F401 - fixtures
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import DEFAULT_LIST_ROOTS, console_toml_path
from threeds_mcp.files.service import _default_list_settings
from threeds_mcp.files import build_file_tools
from threeds_mcp.files.policy import ListSettings, Policy
from threeds_mcp.files.tools import FIND_BUDGET, TITLE_NAME, scrub_path, scrub_title_names
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio
TID = "0004000000AABBCC"  # tools/r14_fake_ids.txt
TID2 = "0004000000AABBCD"
TID_CIA = "000400000F3DE7E0.cia"


def fake_card(make, card, log, *, clock=None, bump=0.0):
    """A scripted console whose LIST answers from ``card`` (folder -> [(name, is_dir)]) and logs every path asked for."""
    def list_handler(c, f):
        path, _ = frames._decode_path(f.payload, 0)
        log.append(path)
        if clock is not None:
            clock.bump += bump
        entries = card.get(path)
        if entries is None:
            return c.err(frames.ErrorCode.NOT_FOUND)
        body = b"".join(frames.encode_path(n) + struct.pack("<QBQ", 7, int(d), 5) for n, d in entries)
        c.ok(body + b"\x00")

    def scenario(conn):
        from tests.link.scripted import status_payload  # noqa: PLC0415
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_GRANT_LIST: lambda c, f: c.ok(b"\x00"),
                    frames.T_FS_LIST: list_handler})

    return make(scenario)


def roots(*read_paths, scope="roots") -> Policy:
    return Policy(lambda: [], lambda: list(read_paths), lambda: [], list_settings=lambda: ListSettings(scope, DEFAULT_LIST_ROOTS))


def data(text: str) -> dict:
    return json.loads(text[text.index("{"):])


async def find(t, pattern, root, **kw):
    return await t.text("n3ds_find", pattern=pattern, root=root, **kw)


CARD = {"/3ds": [("a", True), ("b", True)], "/3ds/a": [("x.3dsx", False)], "/3ds/b": [("c", True), ("y.txt", False)], "/3ds/b/c": [("x.3dsx", False)]}


async def test_find_matches_by_name_breadth_first(make, isolated_env, tmp_path):  # T1
    log: list[str] = []
    t = Tools(fake_card(make, CARD, log), isolated_env, tmp_path, policy=roots())
    text = await find(t, "*.3DSX", "/3ds")
    got = data(text)
    assert text.startswith("OK") and [m["path"] for m in got["matches"]] == ["/3ds/a/x.3dsx", "/3ds/b/c/x.3dsx"]
    assert got["seen"] == 6 and not got["truncated"] and got["skipped"] == 0 and log == ["/3ds", "/3ds/a", "/3ds/b", "/3ds/b/c"]
    assert "2 matches in 6 entries under /3ds" in text


async def test_the_depth_cap_sends_no_deeper_list(make, isolated_env, tmp_path):  # T2
    log: list[str] = []
    t = Tools(fake_card(make, CARD, log), isolated_env, tmp_path, policy=roots())
    got = data(await find(t, "*.3dsx", "/3ds", max_depth=2))
    assert [m["path"] for m in got["matches"]] == ["/3ds/a/x.3dsx"] and "/3ds/b/c" not in log


async def test_the_entry_cap_truncates(make, isolated_env, tmp_path):  # T3
    card = {"/3ds": [(f"f{i}.txt", False) for i in range(30)]}
    t = Tools(fake_card(make, card, []), isolated_env, tmp_path, policy=roots())
    got = data(await find(t, "*", "/3ds", max_entries=10))
    assert got["truncated"] is True and got["seen"] == 10 and len(got["matches"]) == 10


async def test_never_list_folders_are_skipped_counted_and_not_sent(make, isolated_env, tmp_path):  # T4
    card = {"/3ds": [("app", True)], "/3ds/app": [("saves", True), ("data", True), ("x.3dsx", False)], "/3ds/app/data": [("d.3dsx", False)],
            "/3ds/app/saves": [("s.3dsx", False)]}
    log: list[str] = []
    t = Tools(fake_card(make, card, log), isolated_env, tmp_path, policy=roots())
    got = data(await find(t, "*.3dsx", "/3ds"))
    assert got["skipped"] == 1 and not any("saves" in p for p in log) and "/3ds/app/data" in log
    assert [m["path"] for m in got["matches"]] == ["/3ds/app/x.3dsx", "/3ds/app/data/d.3dsx"]


class SlowClock(link.Clock):
    bump = 0.0

    def now(self) -> float:
        return super().now() + self.bump


async def test_the_budget_end_returns_the_partial_result(make, isolated_env, tmp_path):  # T5
    card = {"/3ds": [("top.3dsx", False), ("a", True)], "/3ds/a": [("x.3dsx", False)]}
    log: list[str] = []
    clock = SlowClock(SCALE)
    t = Tools(fake_card(make, card, log, clock=clock, bump=53.5), isolated_env, tmp_path, policy=roots())
    target = t.runner._target()
    t.runner._factory = lambda tgt: link.Link(tgt, clock=clock, io_timeout=10.0)
    got = data(await find(t, "*.3dsx", "/3ds"))
    assert got["budget_end"] is True and got["truncated"] is True and [m["path"] for m in got["matches"]] == ["/3ds/top.3dsx"]
    assert log == ["/3ds"] and target is not None


async def test_a_refused_root_sends_nothing(make, isolated_env, tmp_path):  # T6
    console = fake_card(make, CARD, [])
    t = Tools(console, isolated_env, tmp_path, policy=roots())
    text = await find(t, "*", "/luma")
    assert text.startswith("REFUSED") and "path_policy" in text and console.connections == []


async def test_a_title_id_name_never_comes_back(make, isolated_env, tmp_path, tmp_path_factory):  # T7 (link half)
    card = {"/3ds": [(TID, True), (TID_CIA, False), ("n.txt", False)], f"/3ds/{TID}": [("n.txt", False)]}
    t = Tools(fake_card(make, card, []), isolated_env, tmp_path, policy=roots())
    found = await find(t, "n.txt", "/3ds")
    assert TID not in found and "000400000F3DE7E0" not in found and "/3ds/[a title id]/n.txt" in found
    listed = await t.text("n3ds_ls", path="/3ds")
    assert TID not in listed and "000400000F3DE7E0" not in listed and listed.count("[a title id]") == 2


async def test_a_hidden_name_looks_like_a_missing_one(make, isolated_env, tmp_path):  # T11
    card = {"/3ds": [(TID, True)]}
    t = Tools(fake_card(make, card, []), isolated_env, tmp_path, policy=roots())
    hidden, missing = await find(t, TID, "/3ds"), await find(t, TID2, "/3ds")
    assert hidden == missing and data(hidden)["matches"] == [] and data(hidden)["seen"] == 1


@pytest.mark.parametrize("bad", [{"max_depth": 0}, {"max_depth": 13}, {"max_entries": 20001}, {"max_entries": 0}, {"pattern": ""}, {"pattern": "x" * 129}])
async def test_arguments_out_of_range_are_refused(make, isolated_env, tmp_path, bad):  # T8
    console = fake_card(make, CARD, [])
    t = Tools(console, isolated_env, tmp_path, policy=roots())
    args = {"pattern": "*", "root": "/3ds", **bad}
    text = await t.text("n3ds_find", **args)
    assert text.startswith("REFUSED") and "bad_argument" in text and console.connections == []


async def test_kind_and_fence(make, isolated_env, tmp_path):  # T9
    from types import SimpleNamespace  # noqa: PLC0415

    from threeds_mcp.fence import hook  # noqa: PLC0415
    from threeds_mcp.files.tools import LinkFiles, build_link_file_tools  # noqa: PLC0415
    t = Tools(fake_card(make, CARD, []), isolated_env, tmp_path, policy=roots())
    stub = SimpleNamespace(run=SimpleNamespace(current=lambda: None, record=lambda event: None))
    spec = next(s for s in build_link_file_tools(LinkFiles(t.runner, roots()), stub) if s.name == "n3ds_find")  # type: ignore[arg-type]
    assert spec.kind is Kind.CONSOLE and spec.budget_for({}).deadline_s == FIND_BUDGET.deadline_s == 60.0
    assert "n3ds_find" not in hook.SUB_AGENT_OK


async def test_game_file_names_are_hidden_only_where_the_scope_opened_the_folder(make, isolated_env, tmp_path):  # T14
    names = [("game.cia", False), ("tool.3dsx", False), ("note.txt", False), ("dir.cia", True)]
    card = {"/cias": names, "/mf": names}
    t = Tools(fake_card(make, card, []), isolated_env, tmp_path, policy=roots("sdmc:/mf"))
    opened = data(await t.text("n3ds_ls", path="/cias"))
    assert [e["name"] for e in opened["entries"]] == ["[a game file]", "tool.3dsx", "note.txt", "dir.cia"] and opened["seen"] == 4
    own = data(await t.text("n3ds_ls", path="/mf"))
    assert [e["name"] for e in own["entries"]] == ["game.cia", "tool.3dsx", "note.txt", "dir.cia"]
    assert data(await find(t, "*.cia", "/cias"))["matches"][0]["path"] == "/cias/dir.cia"  # the folder; the file is dropped
    assert data(await find(t, "game.cia", "/cias")) == data(await find(t, "nothere.cia", "/cias"))
    assert data(await find(t, "game.cia", "/mf"))["matches"]


async def test_the_card_root_is_walked_with_a_clean_join(make, isolated_env, tmp_path):  # T12
    card = {"/": [("3ds", True), ("luma", True)], "/3ds": [("x.txt", False)]}
    log: list[str] = []
    t = Tools(fake_card(make, card, log), isolated_env, tmp_path, policy=roots(scope="all"))
    got = data(await find(t, "x.txt", "/"))
    assert [m["path"] for m in got["matches"]] == ["/3ds/x.txt"] and got["skipped"] == 1 and log == ["/", "/3ds"]


def test_the_settings_come_from_the_real_file(isolated_env):  # T13
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    seen = []
    for scope in ("read", "roots"):
        path.write_text(f'host = "127.0.0.1"\nlist_scope = "{scope}"\n', encoding="utf-8")
        seen.append(Policy(lambda: [], lambda: [], lambda: [], list_settings=_default_list_settings).can_list("sdmc:/cias"))
    assert seen == [False, True]


async def test_the_stock_ls_scrubs_and_hides_too(isolated_env, tmp_path):  # T7 (stock half) and T14 (stock half)
    where = tmp_path / "state"
    stub = FakeVFileStub({})
    rig = make_rig(loaded(where, CALIBRATED))
    open_run(rig, where / "runs" / "r1")
    lister = FakeLister({"/cias": [TID, TID_CIA, "game.cia", "tool.3dsx"], "/mf": ["game.cia"]})
    try:
        sd = build_sdfiles(rig, stub, lister=lister, read_paths=("sdmc:/mf",), list_settings=lambda: ListSettings("roots", DEFAULT_LIST_ROOTS))
        specs = build_file_tools(rig.console, sd)
        registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs, directory=where)
        h = Harness(rig, registry, gate, registry.build_mcp())
        from threeds_mcp.server.facade import ProcessInfo  # noqa: PLC0415
        rig.gdb.process_list = [ProcessInfo(9, "ftpd")]
        text = await h.text("n3ds_ls", path="sdmc:/cias")
        assert TID not in text and "000400000F3DE7E0" not in text and data(text)["entries"] == ["[a title id]", "[a title id]", "[a game file]", "tool.3dsx"]
        assert data(await h.text("n3ds_ls", path="sdmc:/mf"))["entries"] == ["game.cia"]
    finally:
        stub.close()


def test_the_scrub_helpers():
    assert scrub_title_names([TID, {"name": TID_CIA, "size": 1}, "x"]) == ["[a title id]", {"name": "[a title id]"}, "x"]  # a masked row keeps no size
    assert scrub_path(f"/3ds/{TID}/a") == "/3ds/[a title id]/a" and not TITLE_NAME.fullmatch("x" + TID)


async def test_a_latched_console_refuses_find_before_any_frame(make, isolated_env, tmp_path):  # T10
    console = fake_card(make, CARD, [])
    t = Tools(console, isolated_env, tmp_path, policy=roots())
    t.rig.rig.guard.latch_reason = "an earlier UNKNOWN"
    text = await find(t, "*", "/3ds")
    assert "REFUSED latch_set" in text and console.connections == []
