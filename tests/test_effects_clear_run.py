"""``EffectLedger.clear_run`` (X11 b): a new run drops the console's tags and save copies and keeps its live effects."""

from __future__ import annotations

import pytest

from threeds_mcp.run.effects import SAVE_KINDS, EffectLedger
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.results import Reason, Refused


def _both_copies(ledger: EffectLedger, console: str, title: str) -> None:
    for kind in SAVE_KINDS:
        assert ledger.record_save_copy(console, title, kind, "copy")


def test_clear_run_drops_the_tags_of_that_console(tmp_path) -> None:
    ledger = EffectLedger(directory=tmp_path)
    tag = next(iter(Tag))
    ledger.tag("c1", tag)
    ledger.tag("c2", tag)
    ledger.clear_run("c1")
    assert ledger.tags("c1") == []
    assert ledger.tags("c2") == [tag.value]


def test_clear_run_drops_the_save_copies_of_that_console_only(tmp_path) -> None:
    ledger = EffectLedger(directory=tmp_path)
    _both_copies(ledger, "c1", "t1")
    _both_copies(ledger, "c1", "t2")
    _both_copies(ledger, "c2", "t1")
    ledger.clear_run("c1")
    assert not ledger.has_save_copy("c1", "t1") and not ledger.has_save_copy("c1", "t2")
    assert ledger.has_save_copy("c2", "t1")
    with pytest.raises(Refused) as caught:
        ledger.require_save_copy("c1", "t1")
    assert caught.value.reason is Reason.MEM_NO_SAVE_COPY
    ledger.require_save_copy("c2", "t1")


def test_clear_run_keeps_the_live_effects(tmp_path) -> None:
    ledger = EffectLedger(directory=tmp_path)
    ledger.begin("c1", "t1", "break_any")
    ledger.clear_run("c1")
    assert ledger.live_effects("c1", "t1") == ["break_any"]
    assert ledger.left_on("c1") == ["break_any in t1"]


def test_clear_run_on_an_unknown_console_is_a_no_op(tmp_path) -> None:
    ledger = EffectLedger(directory=tmp_path)
    ledger.clear_run("never-seen")
    assert ledger.tags("never-seen") == []
