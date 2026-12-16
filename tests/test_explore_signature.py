"""``explore.signature``: what counts as the same failure (B2 plan section 3)."""

from __future__ import annotations

import pytest

from threeds_mcp.explore.signature import (
    WAIT_WRAPPERS,
    from_emulator,
    from_hang,
    from_stop,
)


def stop(kind="fault", signal=11, pc=0x100200, frames=None):
    """A catch session's ``last_summary`` (``gdb/catch.py`` collect)."""
    return {"kind": kind, "signal": signal, "thread": 1, "pc": pc, "frames": frames if frames is not None else []}


def test_frames_vs_pc_match():
    summary = stop(frames=["kit_crash_here+0x1c", "kit_poll+0x40 [fp]", "main+0x8 [fp]"])
    assert from_stop(summary, {}, "frames") == ("fault", 11, "kit_crash_here", "kit_poll")
    assert from_stop(summary, {}, "pc") == ("fault", 11, 0x100200)
    moved = stop(pc=0x100210, frames=["kit_crash_here+0x2c", "kit_poll+0x44 [fp]"])
    assert from_stop(moved, {}, "frames") == from_stop(summary, {}, "frames")  # frames ignore the exact pc
    assert from_stop(moved, {}, "pc") != from_stop(summary, {}, "pc")  # strict match does not


def test_offsets_stripped():
    for text in ("kit_crash_here+0x1c", "kit_crash_here + 0x1c", "kit_crash_here", "kit_crash_here+28",
                 "0x00100204 kit_crash_here+0x1c (src/main.c:41)", "#0 0x00100204 kit_crash_here+0x1c [fp]"):
        assert from_stop(stop(frames=[text]), {}, "frames") == ("fault", 11, "kit_crash_here")


def test_guessed_frames_never_enter():
    summary = stop(frames=["kit_crash_here+0x1c", "noise_a+0x4 [guessed]", "noise_b+0x4 [guessed]"])
    assert from_stop(summary, {}, "frames") == ("fault", 11, "kit_crash_here")
    only_guessed = stop(frames=["noise_a+0x4 [guessed]"], pc=0x100300)
    assert from_stop(only_guessed, {}, "frames") == ("fault", 11, 0x100300)  # nothing sure: the pc form


def test_panic_r0_2_is_user_break():
    frames = ["mcp_break_target+0x8"]
    svc = stop(kind="svcbreak", signal=5, frames=frames)
    assert from_stop(svc, {"r0": 2}, "frames") == ("user_break", "mcp_break_target")
    for r0 in (0, 1):
        assert from_stop(svc, {"r0": r0}, "frames") == ("panic", r0, "mcp_break_target")


def test_no_symbols_gives_pc_form():
    assert from_stop(stop(frames=[]), {}, "frames") == ("fault", 11, 0x100200)
    svc = stop(kind="svcbreak", signal=5, frames=[], pc=0x1234)
    assert from_stop(svc, {"r0": 2}, "frames") == ("user_break", 0x1234)
    assert from_stop(svc, {"r0": 0}, "frames") == ("panic", 0, 0x1234)
    assert from_stop(stop(frames=["0x00100204", "?"]), {}, "frames") == ("fault", 11, 0x100200)  # an address or "?" names nothing


def test_hang_signature_skips_wait_wrappers_and_sorts_threads():
    rows = [
        {"id": 3, "pc": 0x10, "frames": ["svcWaitSynchronization+0x8", "LightLock_Lock+0x20", "kit_deadlock_b+0x14 [fp]", "main+0x4"]},
        {"id": 2, "pc": 0x20, "frames": ["svcArbitrateAddress+0x8", "syncArbitrateAddress+0x1", "kit_deadlock_a+0x30", "main+0x4"]},
        {"id": 1, "pc": 0x30, "frames": ["svcSleepThread+0x4", "threadJoin+0x9", "main+0x4"]},
    ]
    assert from_hang(rows) == ("hang", "probe", ("kit_deadlock_a", "kit_deadlock_b", "main"))
    assert from_hang(list(reversed(rows))) == from_hang(rows)  # thread order never matters
    assert "svcWaitSynchronization" in WAIT_WRAPPERS and "LightEvent_Wait" in WAIT_WRAPPERS


def test_hang_rows_with_errors_or_only_waits_are_skipped():
    rows = [{"id": 1, "error": "no registers"}, {"id": 2, "pc": 1, "frames": ["svcSleepThread+0x4"]},
            {"id": 3, "pc": 1, "frames": ["__libc_wait_x+0x4", "worker+0x4"]}]
    assert from_hang(rows) == ("hang", "probe", ("worker",))
    assert from_hang([]) == ("hang", "probe", ())


def test_emulator_signatures():
    symbolize = {0x100204: "kit_crash_here"}.get
    assert from_emulator({"pc": 0x100204}, symbolize) == ("fault", "kit_crash_here")
    assert from_emulator({"pc": 0x999}, symbolize) == ("fault", 0x999)
    assert from_emulator({"guest_error": "Assertion failed: x > 0"}, symbolize) == ("guest_error", "Assertion")


def test_bad_match_is_refused():
    with pytest.raises(ValueError, match="match"):
        from_stop(stop(), {}, "bogus")


def test_other_stop_kinds_get_their_own_form():
    assert from_stop(stop(kind="breakpoint", signal=5, frames=["f+0x1"]), {}, "frames") == ("stop", "breakpoint", 5, "f")
