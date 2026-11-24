"""R2.1's table (gdb/stops.py): each known reply maps to its kind, an unknown one to ``other`` (KIT-PLAN R13)."""

from __future__ import annotations

import pytest

from threeds_mcp.gdb import stops

_REGS = "0:00000000;d:00100000;f:00200000;19:10000060;"


@pytest.mark.parametrize(
    ("reply", "kwargs", "kind"),
    [
        (f"T0bthread:p1.2;core:0;{_REGS}", {}, "fault"),
        (f"T04thread:p1.2;{_REGS}", {}, "fault"),
        (f"T0cthread:p1.2;{_REGS}", {}, "fault"),
        (f"T05thread:p1.2;{_REGS}swbreak:;", {}, "breakpoint"),
        (f"T05thread:p1.2;{_REGS}rwatch:00123400;", {}, "breakpoint"),
        (f"T02thread:p1.2;{_REGS}", {}, "svcbreak"),
        (f"T02thread:p1.2;{_REGS}", {"interrupt_sent": True}, "interrupt"),
        (f"T02thread:p1.2;{_REGS}", {"entry": True}, "entry"),
        ("T05create:;", {}, "other"),
        (f"T05thread:p1.2;{_REGS}syscall_entry:0a;", {}, "other"),
        ("S00", {}, "other"),
        ("w00;2", {}, "other"),
        ("W00;process:1", {}, "exit"),
        ("X0f;process:1", {}, "exit"),
        ("E01", {}, "other"),
    ],
)
def test_reply_maps_to_kind(reply: str, kwargs: dict[str, bool], kind: str) -> None:
    assert stops.classify(reply.encode(), **kwargs)[0] == kind


def test_widening_kinds_exclude_entry_and_other() -> None:
    assert "entry" not in stops.WIDENING_KINDS and "other" not in stops.WIDENING_KINDS and "exit" not in stops.WIDENING_KINDS
    assert stops.STAYS_STOPPED == {"fault", "svcbreak", "breakpoint"}
