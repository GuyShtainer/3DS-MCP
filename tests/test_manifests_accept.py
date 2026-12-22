"""Lane W1: first acceptance and re-acceptance by guard confirm, the 0600 record, the tool, the real files together."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.guard import FakeGuard
from tests.fakes.manifests import RECIPES, boot_text, fresh_real_elf_path
from threeds_mcp.manifests import ManifestRegistry, build_manifest_tools
from threeds_mcp.manifests.accept import ACCEPTED_FILE
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.results import ResultClass
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio

BASE = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds-mcp/myapp/"]
logs = ["sdmc:/3ds-mcp/myapp/log.txt"]
symbols = ["g_frame"]
[symbol.g_frame]
address = "0x00121000"
size = 4
"""


class TimeoutGuard(FakeGuard):
    async def confirm(self, question: str, tool: str) -> ConfirmResult:
        self.confirms.append((question, tool))
        return ConfirmResult(False, "no answer within the confirm bound")


def make(tmp_path: Path, text: str = BASE) -> ManifestRegistry:
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "myapp.toml").write_text(text)
    return ManifestRegistry(tmp_path / "state")


def rewrite(tmp_path: Path, text: str) -> None:
    (tmp_path / "state" / "manifests" / "myapp.toml").write_text(text)


async def test_first_load_is_pending_then_yes_accepts(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert [e.name for e in reg.pending()] == ["myapp"] and reg.get("myapp") is None
    guard = FakeGuard()
    outcome = await reg.accept("myapp", guard)
    assert outcome.accepted and reg.names() == ["myapp"] and reg.pending() == []
    question, tool = guard.confirms[0]
    assert tool == "n3ds_manifest_accept" and "myapp" in question and "000400000F3DE701" in question
    for field in ("writable", "logs", "symbols", "combo_inert"):
        assert f"- {field}:" in question  # first sight lists every widening field
    assert "sdmc:/3ds-mcp/myapp/" in question
    assert "0x00121000" not in question  # an address is a cross-check, never something the human approves (W1-1)
    got = reg.get("myapp")
    assert got is not None and got.process_name == "MYAPP" and got.writable == ("sdmc:/3ds-mcp/myapp/",)
    assert reg.for_process("MYAPP") is not None and reg.for_process("OTHER") is None


async def test_for_process_compares_the_first_8_characters(tmp_path: Path) -> None:
    reg = make(tmp_path, BASE.replace('"MYAPP"', '"LONGERNAME99"'))
    await reg.accept("myapp", FakeGuard())
    for seen in ("LONGERNA", "LONGERNAME99"):
        found = reg.for_process(seen)
        assert found is not None and found.process_name == "LONGERNA"
    assert reg.for_process("LONGERNB") is None


async def test_no_and_timeout_keep_it_pending_and_record_nothing(tmp_path: Path) -> None:
    reg = make(tmp_path)
    no = FakeGuard()
    no.confirm_answer = False
    assert not (await reg.accept("myapp", no)).accepted
    out = await ManifestRegistry(tmp_path / "state").accept("myapp", TimeoutGuard())  # a fresh process: asked again
    assert not out.accepted and "no answer" in out.reason
    assert reg.get("myapp") is None and len(reg.pending()) == 1
    assert not (tmp_path / "state" / ACCEPTED_FILE).exists()


async def test_guard_error_is_a_no(tmp_path: Path) -> None:
    class Dead(FakeGuard):
        async def confirm(self, question: str, tool: str) -> ConfirmResult:
            raise OSError("gone")

    out = await make(tmp_path).accept("myapp", Dead())
    assert not out.accepted and "did not answer" in out.reason


async def test_widening_change_re_pends_and_the_question_shows_old_and_new(tmp_path: Path) -> None:
    reg = make(tmp_path)
    await reg.accept("myapp", FakeGuard())
    rewrite(tmp_path, BASE.replace('writable = ["sdmc:/3ds-mcp/myapp/"]', 'writable = ["sdmc:/3ds-mcp/myapp/", "sdmc:/3ds-mcp/other/"]'))
    reg.reload()
    assert reg.get("myapp") is None and [e.name for e in reg.pending()] == ["myapp"]
    assert "changed" in reg.pending()[0].reason
    guard = FakeGuard()
    assert (await reg.accept("myapp", guard)).accepted
    question = guard.confirms[0][0]
    assert "CHANGED" in question and "- writable:" in question and "sdmc:/3ds-mcp/other/" in question and "  ->  " in question
    assert "- logs:" not in question and "- symbols:" not in question  # only what changed


async def test_size_change_re_pends_but_an_address_change_does_not(tmp_path: Path) -> None:
    # Changed with W1-1: addresses are a cross-check that moves with every rebuild, so they are not widening.
    reg = make(tmp_path)
    await reg.accept("myapp", FakeGuard())
    rewrite(tmp_path, BASE.replace("0x00121000", "0x00121008"))
    reg.reload()
    assert reg.get("myapp") is not None, "address-only change"
    rewrite(tmp_path, BASE.replace("size = 4", "size = 40"))
    reg.reload()
    assert reg.get("myapp") is None, "size change"
    rewrite(tmp_path, BASE)
    reg.reload()
    assert reg.get("myapp") is not None  # the accepted digest is still on record


async def test_comment_and_formatting_change_do_not_re_pend(tmp_path: Path) -> None:
    reg = make(tmp_path)
    await reg.accept("myapp", FakeGuard())
    rewrite(tmp_path, "# new comment\ntitle = 'Renamed'\n" + BASE.replace("\n", "\n\n"))
    reg.reload()
    assert reg.get("myapp") is not None and reg.pending() == []


async def test_record_is_0600_atomic_and_holds_the_answer_and_digest(tmp_path: Path) -> None:
    reg = make(tmp_path)
    await reg.accept("myapp", FakeGuard())
    path = tmp_path / "state" / ACCEPTED_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir() if "tmp" in p.name] == []
    entry = json.loads(path.read_text())["manifests"]["myapp"]
    model = reg.report()[0].model
    assert model is not None and entry["widening_digest"] == model.widening_digest and entry["answer"] == "yes"
    assert entry["digest"] == model.digest and entry["accepted_utc"].endswith("Z")


async def test_atomic_write_survives_a_failed_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = make(tmp_path)
    await reg.accept("myapp", FakeGuard())
    before = (tmp_path / "state" / ACCEPTED_FILE).read_bytes()
    rewrite(tmp_path, BASE.replace("size = 4", "size = 8"))
    reg.reload()

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    out = await reg.accept("myapp", FakeGuard())
    assert not out.accepted and "could not write" in out.reason
    assert (tmp_path / "state" / ACCEPTED_FILE).read_bytes() == before  # old record intact
    assert [p.name for p in (tmp_path / "state").iterdir() if "tmp" in p.name] == []


async def test_deleting_or_corrupting_the_record_re_asks(tmp_path: Path) -> None:
    reg = make(tmp_path)
    await reg.accept("myapp", FakeGuard())
    path = tmp_path / "state" / ACCEPTED_FILE
    path.write_text("{not json")
    reg.reload()
    assert reg.get("myapp") is None and "corrupt" in reg.describe()["acceptance_note"]
    path.write_text(json.dumps({"version": 1, "manifests": {"myapp": {"widening_digest": "x", "widening": {}, "answer": "no"}}}))
    reg.reload()
    assert reg.get("myapp") is None
    path.unlink()
    reg.reload()
    assert reg.get("myapp") is None and reg.describe()["manifests"][0]["status"] == "pending"


async def test_accept_unknown_refused_and_already_accepted(tmp_path: Path) -> None:
    reg = make(tmp_path, "garbage = 1")
    assert "no manifest" in (await reg.accept("zzz", FakeGuard())).reason
    out = await reg.accept("myapp", FakeGuard())
    assert not out.accepted and "refused" in out.reason
    reg2 = make(tmp_path)
    await reg2.accept("myapp", FakeGuard())
    again = FakeGuard()
    assert (await reg2.accept("myapp", again)).accepted and again.confirms == []


async def test_accept_through_a_session_uses_console_guard(tmp_path: Path) -> None:
    reg = make(tmp_path)
    guard = FakeGuard()
    session = SimpleNamespace(console=SimpleNamespace(guard=guard))
    assert (await reg.accept("myapp", session)).accepted and len(guard.confirms) == 1


async def test_tool_spec_kind_and_results(tmp_path: Path) -> None:
    reg = make(tmp_path)
    (spec,) = build_manifest_tools(reg)
    assert spec.name == "n3ds_manifest_accept" and spec.kind is Kind.CONSOLE and not spec.inert_ok
    guard = FakeGuard()
    session = SimpleNamespace(console=SimpleNamespace(guard=guard))
    guard.confirm_answer = False
    refused_result = await spec.fn(session, "myapp")
    assert refused_result.cls is ResultClass.REFUSED and reg.get("myapp") is None
    guard.confirm_answer = True
    (spec,) = build_manifest_tools(reg := ManifestRegistry(tmp_path / "state"))  # a fresh process: the no is forgotten
    done = await spec.fn(session, "myapp")
    assert done.cls is ResultClass.OK and reg.get("myapp") is not None
    assert (await spec.fn(session, "nope")).cls is ResultClass.REFUSED


# ---------------------------------------------------------------- the real files together
async def test_real_recipe_and_real_elf_load_and_resolve_together(tmp_path: Path) -> None:
    elf = fresh_real_elf_path()
    if elf is None:
        pytest.skip("testapp/0MCPTEST.elf not built here")
    from threeds_mcp.manifests import parse_elf

    syms = parse_elf(elf.read_bytes()).symbols
    addr = {n: syms[n].value for n in ("g_frame", "g_ms", "g_shot", "g_loss", "g_build_id")}
    # the recipe's addresses are a cross-check that moves with every build: rewrite them from this ELF's symbol table
    # into a copy of the real recipe, so the test proves the recipe's shape and the ELF resolve together on any build
    recipes = tmp_path / "recipes"
    shutil.copytree(RECIPES, recipes)
    toml = recipes / "testapp" / "app.toml"
    text_toml = toml.read_text()
    for name, value in addr.items():
        text_toml, n = re.subn(rf"(\[symbol\.{name}\](?:(?!\n\[).)*?address = )\"0x[0-9a-fA-F]+\"", rf'\g<1>"0x{value:08x}"', text_toml, count=1, flags=re.S)
        assert n == 1, name
    toml.write_text(text_toml)
    reg = ManifestRegistry(tmp_path / "state", recipes_dir=recipes, elf_dirs=[elf.parent])
    assert [(e.name, e.status) for e in reg.report()] == [("testapp", "pending")]
    assert (await reg.accept("testapp", FakeGuard())).accepted
    assert reg.for_process("0MCPTEST") is not None
    build_id = _elf_build_id(elf)
    # runtime addresses as the app prints them (all equal to the manifest's cross-check addresses here)
    text = boot_text(build_id, g_frame=addr["g_frame"], g_ms=addr["g_ms"], g_shot=addr["g_shot"], g_loss=addr["g_loss"])
    res = reg.refresh_boot("testapp", text)
    assert res.ok and res.elf_status == "matches boot.txt" and res.mismatches == ()
    sizes = {"g_frame": 4, "g_ms": 4, "g_shot": 44, "g_loss": 20, "g_build_id": syms["g_build_id"].size}
    assert set(res.regions) == {(addr[n], sizes[n]) for n in sizes}
    assert res.symbols["g_build_id"] == (addr["g_build_id"], syms["g_build_id"].size, "elf")
    facade = reg.get("testapp")
    assert facade is not None and facade.frame_symbol == "g_frame" and facade.build_id_symbol == "g_build_id"
    stale = reg.refresh_boot("testapp", boot_text("some-other-build", g_frame=addr["g_frame"]))
    assert stale.elf_status.endswith("not used") and stale.regions == ((addr["g_frame"], 4),)


def _elf_build_id(elf: Path) -> str:
    from threeds_mcp.manifests import parse_elf

    return parse_elf(elf.read_bytes()).text("g_build_id")


async def test_refresh_boot_with_unreadable_elf_and_unknown_manifest(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert not reg.refresh_boot("myapp", boot_text("x")).ok  # not accepted yet
    await reg.accept("myapp", FakeGuard())
    elfs = tmp_path / "elfs"
    elfs.mkdir()
    (elfs / "myapp.elf").write_bytes(b"not an elf")
    reg2 = ManifestRegistry(tmp_path / "state", elf_dirs=[elfs])
    res = reg2.refresh_boot("myapp", boot_text("x", g_frame=0x121000))
    assert res.ok and res.elf_status == "the ELF cannot be read" and res.regions == ((0x121000, 4),)


# ------------------------------------------------------------------------------------------------ AT1a (T7), AT1a.2
HOLD_LINE = "HOLDS KEYS: the assistant may HOLD buttons, the circle pad and the touch screen in this app for up to 9.8 seconds"


async def test_at1a_the_hold_line_is_first_and_adding_the_key_makes_an_accepted_manifest_pending(tmp_path: Path) -> None:
    reg = make(tmp_path)
    assert (await reg.accept("myapp", FakeGuard())).accepted
    rewrite(tmp_path, "max_hold_ms = 9800\n" + BASE)
    reg.reload()
    assert [e.name for e in reg.pending()] == ["myapp"] and reg.get("myapp") is None
    guard = FakeGuard()
    assert (await reg.accept("myapp", guard)).accepted
    question = guard.confirms[0][0]
    assert HOLD_LINE in question and "- max_hold_ms: 9800" in question
    assert question.index(HOLD_LINE) < question.index("- max_hold_ms:")
    assert question.split("use these: ", 1)[1].startswith(HOLD_LINE)


async def test_at1a_no_hold_line_without_the_key(tmp_path: Path) -> None:
    guard = FakeGuard()
    await make(tmp_path).accept("myapp", guard)
    assert "HOLDS KEYS" not in guard.confirms[0][0] and "max_hold_ms" not in guard.confirms[0][0]


async def test_at1a_the_accepted_key_reaches_the_facade_manifest_through_the_registry(tmp_path: Path) -> None:
    reg = make(tmp_path, "max_hold_ms = 1000\n" + BASE)
    assert reg.get("myapp") is None  # written, not accepted
    await reg.accept("myapp", FakeGuard())
    got = reg.get("myapp")
    assert got is not None and got.max_hold_ms == 1000
    rewrite(tmp_path, BASE)
    other = make(tmp_path)
    await other.accept("myapp", FakeGuard())
    plain = other.get("myapp")
    assert plain is not None and plain.max_hold_ms == 0
