"""HF-M (item mcp-344): only a pressed key is a decline; a non-answer is re-asked after a gap, at most 3 times."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.guard import FakeGuard
from threeds_mcp.manifests import ManifestRegistry
from threeds_mcp.manifests.registry import DECLINED_REASON
from threeds_mcp.server.answers import ReaskBook, is_human_no, is_human_yes
from threeds_mcp.server.facade import ConfirmResult

pytestmark = pytest.mark.anyio

BASE = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds-mcp/myapp/"]
symbols = ["g_frame", "g_build_id"]
[symbol.g_frame]
address = "0x00121000"
size = 4
[symbol.g_build_id]
address = "0x00100000"
"""
NON_ANSWERS = ["timeout", "key e", "key q", "client gone", "[Errno 32] Broken pipe", "guard quit", "no", ""]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Scripted(FakeGuard):
    def __init__(self, answer: ConfirmResult) -> None:
        super().__init__()
        self.answer = answer

    async def confirm(self, question: str, tool: str) -> ConfirmResult:
        self.confirms.append((question, tool))
        return self.answer


def make(tmp_path: Path) -> tuple[ManifestRegistry, Clock]:
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "myapp.toml").write_text(BASE)
    clock = Clock()
    return ManifestRegistry(tmp_path / "state", clock=clock), clock


def test_only_key_n_is_a_human_no() -> None:
    assert is_human_no(ConfirmResult(False, "key n"))
    for why in NON_ANSWERS:
        assert not is_human_no(ConfirmResult(False, why)), why
    assert not is_human_no(ConfirmResult(True, "key n"))


def test_only_a_pressed_yes_is_a_human_yes() -> None:
    assert is_human_yes(ConfirmResult(True, "key y")) and is_human_yes(ConfirmResult(True, ""))  # the wire carries no reason on a yes
    assert not is_human_yes(ConfirmResult(True, "standing ab12cd34"))
    assert not is_human_yes(ConfirmResult(False, "key y"))


def test_reask_book_gap_and_cap() -> None:
    book = ReaskBook(gap_s=30.0, cap=3)
    assert book.check("k", 0.0) is None
    book.note_unanswered("k", 0.0)
    assert "30" in (book.check("k", 10.0) or "") or book.check("k", 10.0)
    assert book.check("k", 30.0) is None
    book.note_unanswered("k", 30.0)
    book.note_unanswered("k", 60.0)
    assert book.check("k", 9000.0) is not None  # the cap is not a sliding window
    assert book.check("other", 9000.0) is None


async def test_a_key_n_is_remembered_and_never_asked_again(tmp_path: Path) -> None:
    reg, clock = make(tmp_path)
    guard = Scripted(ConfirmResult(False, "key n"))
    await reg.accept("myapp", guard)
    clock.now += 10_000
    out = await reg.accept("myapp", guard)
    assert len(guard.confirms) == 1 and out.reason == DECLINED_REASON


@pytest.mark.parametrize("why", NON_ANSWERS)
async def test_a_non_answer_is_not_a_no_and_is_asked_again_after_30_s(tmp_path: Path, why: str) -> None:
    reg, clock = make(tmp_path)
    guard = Scripted(ConfirmResult(False, why))
    first = await reg.accept("myapp", guard)
    assert not first.accepted and "not a no" in first.reason and "30" in first.reason
    assert reg.describe()["manifests"][0]["declined"] is False
    clock.now += 10
    soon = await reg.accept("myapp", guard)
    assert len(guard.confirms) == 1 and not soon.accepted and soon.reason != DECLINED_REASON  # refused, no prompt
    clock.now += 21
    await reg.accept("myapp", guard)
    assert len(guard.confirms) == 2


async def test_the_fourth_unanswered_ask_is_refused_even_after_600_s(tmp_path: Path) -> None:
    reg, clock = make(tmp_path)
    guard = Scripted(ConfirmResult(False, "timeout"))
    for _ in range(3):
        await reg.accept("myapp", guard)
        clock.now += 31
    assert len(guard.confirms) == 3
    clock.now += 600
    out = await reg.accept("myapp", guard)
    assert len(guard.confirms) == 3 and not out.accepted
    clock.now += 100_000
    await reg.accept("myapp", guard)
    assert len(guard.confirms) == 3
    fresh = ManifestRegistry(tmp_path / "state", clock=clock)  # a server restart opens it again
    await fresh.accept("myapp", guard)
    assert len(guard.confirms) == 4


async def test_a_changed_digest_asks_again_at_once(tmp_path: Path) -> None:
    reg, clock = make(tmp_path)
    guard = Scripted(ConfirmResult(False, "timeout"))
    for _ in range(3):
        await reg.accept("myapp", guard)
        clock.now += 31
    (tmp_path / "state" / "manifests" / "myapp.toml").write_text(BASE.replace("size = 4", "size = 8"))
    await reg.accept("myapp", guard)
    assert len(guard.confirms) == 4


async def test_an_oserror_from_the_guard_is_not_a_no(tmp_path: Path) -> None:
    class Broken(FakeGuard):
        async def confirm(self, question: str, tool: str) -> ConfirmResult:
            self.confirms.append((question, tool))
            raise OSError("socket gone")

    reg, clock = make(tmp_path)
    guard = Broken()
    out = await reg.accept("myapp", guard)
    assert not out.accepted and reg.describe()["manifests"][0]["declined"] is False
    clock.now += 31
    await reg.accept("myapp", guard)
    assert len(guard.confirms) == 2


async def test_a_yes_with_a_foreign_reason_records_nothing(tmp_path: Path) -> None:
    reg, _ = make(tmp_path)
    out = await reg.accept("myapp", Scripted(ConfirmResult(True, "standing ab12cd34")))
    assert not out.accepted and reg.get("myapp") is None
    assert not (tmp_path / "state" / "manifests.accepted.json").exists() or reg.get("myapp") is None


async def test_a_real_yes_is_recorded(tmp_path: Path) -> None:
    reg, _ = make(tmp_path)
    assert (await reg.accept("myapp", FakeGuard())).accepted and reg.get("myapp") is not None
    reg2, _ = make(tmp_path / "b")
    assert (await reg2.accept("myapp", Scripted(ConfirmResult(True, "key y")))).accepted


async def test_not_bound_names_the_step_and_puts_the_code_in_guard_code_not_the_text(tmp_path: Path) -> None:
    class Ident:
        code = "ZX81-QQ"

    class Session:
        identity = Ident()

        def __init__(self, guard: FakeGuard) -> None:
            self.console = type("C", (), {"guard": guard})()

    reg, _ = make(tmp_path)
    guard = Scripted(ConfirmResult(False, "not the bound client: answer the bind prompt in the guard window"))
    out = await reg.accept("myapp", Session(guard))
    assert "bind this server in the guard window first (n3ds_status shows its code)" in out.reason
    assert "ZX81-QQ" not in out.reason and out.guard_code == "ZX81-QQ"
    assert reg.describe()["manifests"][0]["declined"] is False


async def test_not_bound_spends_no_re_ask_so_later_timeouts_still_get_three_asks(tmp_path: Path) -> None:  # as-built MIN-1
    reg, clock = make(tmp_path)
    guard = Scripted(ConfirmResult(False, "not the bound client: answer the bind prompt in the guard window"))
    for _ in range(5):  # no gap needed between these: no question was shown, nothing was counted
        assert not (await reg.accept("myapp", guard)).accepted
    guard.answer = ConfirmResult(False, "timeout")
    asked_before = len(guard.confirms)
    for _ in range(3):
        assert "not a no" in (await reg.accept("myapp", guard)).reason
        clock.now += 31
    assert len(guard.confirms) == asked_before + 3
    await reg.accept("myapp", guard)  # the cap of 3 is now spent: no fourth ask
    assert len(guard.confirms) == asked_before + 3
