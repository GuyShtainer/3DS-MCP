"""The profile model (B3 plan section 8, lane P1): counts, folded lines, error bars, the flat text."""

from __future__ import annotations

import re
from dataclasses import dataclass

import pytest

from threeds_mcp.profile import model
from threeds_mcp.profile.model import Name, Profile, Sample


@dataclass(frozen=True)
class F:
    pc: int
    how: str = "cfi"


# fake addresses: 1 draw, 2 update, 3 main, 4 wait wrapper, 5 idle loop, 6 a name with odd characters
NAMES = {
    1: Name("draw_tiles", "/src/build/render.c", 88),
    2: Name("update", "update.c", 10),
    3: Name("main", "C:\\dev\\main.c", 5),
    4: Name("svcSendSyncRequest"),
    5: Name("idle_main"),
    6: Name("odd;name with  space", "odd.c", 1),
}


def make(mode: str = "running") -> Profile:
    return Profile(NAMES.get, mode=mode)


def stack(thread: str, *addresses: int, how: str = "cfi") -> Sample:
    return Sample(thread, tuple(F(a, how) for a in addresses))


def test_self_versus_total():
    prof = make()
    prof.add(stack("1", 1, 2, 3))
    prof.add(stack("1", 2, 3))
    rows = {r.function: r for r in prof.flat(10)}
    assert (rows["draw_tiles"].self_count, rows["draw_tiles"].total_count) == (1, 1)
    assert (rows["update"].self_count, rows["update"].total_count) == (1, 2)
    assert (rows["main"].self_count, rows["main"].total_count) == (0, 2)
    assert rows["update"].self_pct == 50.0 and rows["main"].total_pct == 100.0


def test_recursion_counts_a_function_once_in_total():
    prof = make()
    prof.add(stack("1", 2, 2, 2, 3))
    rows = {r.function: r for r in prof.flat(10)}
    assert rows["update"].total_count == 1 and rows["update"].self_count == 1


def test_folded_lines_exact():
    prof = make()
    prof.add(stack("1", 1, 2, 3))
    prof.add(stack("1", 1, 2, 3))
    prof.add(stack("1", 2, 3))
    assert prof.folded() == [
        "PERTURBED;stop-thread;main;update 1",
        "PERTURBED;stop-thread;main;update;draw_tiles 2",
    ]


def test_roots_running_and_all():
    running, every = make("running"), make("all")
    for prof in (running, every):
        prof.add(stack("7", 2, 3))
    assert running.folded() == ["PERTURBED;stop-thread;main;update 1"]
    assert every.folded() == ["PERTURBED;thread 7;main;update 1"]
    assert [line.split(";")[0] for line in every.folded()] == ["PERTURBED"]


def test_wait_idle_and_the_all_waiting_line():
    prof = make()
    prof.add(stack("1", 4, 3))
    prof.add(stack("1", 5))
    prof.add(stack("1", 2, 3))
    assert prof.folded() == [
        "PERTURBED;stop-thread;idle_main;_[idle] 1",
        "PERTURBED;stop-thread;main;svcSendSyncRequest;_[wait] 1",
        "PERTURBED;stop-thread;main;update 1",
    ]
    assert (prof.wait_samples, prof.idle_samples) == (1, 1)
    text = prof.flat_text("hdr")
    assert "(all threads waiting) 1 of 3 samples" in text and "(idle) 1 of 3 samples" in text


def test_all_threads_waiting_percent_with_enough_samples():
    prof = make()
    for _ in range(10):
        prof.add(stack("1", 4, 3))
    for _ in range(30):
        prof.add(stack("1", 2, 3))
    assert "(all threads waiting) 25.0%" in prof.flat_text("hdr")


def test_sanitize_semicolon_and_space():
    assert model.sanitize("a;b c\td  e") == "a:b_c_d_e"
    prof = make()
    prof.add(stack("1", 6, 3))
    assert prof.folded() == ["PERTURBED;stop-thread;main;odd:name_with_space 1"]


def test_ties_sort_by_self_then_total_then_name():
    prof = make()
    prof.add(stack("1", 2, 3))
    prof.add(stack("1", 1, 3))
    prof.add(stack("1", 3))
    assert [r.function for r in prof.flat(10)] == ["main", "draw_tiles", "update"]  # all self 1: total 3 first, then 1 and 1 by name


def test_error_bar():
    assert model.error_bar(0.5, 100) == 9.8
    assert model.error_bar(0.0, 100) == 0.0
    with pytest.raises(ValueError):
        model.error_bar(0.5, 0)


def test_under_30_samples_no_percentages():
    prof = make()
    for _ in range(29):
        prof.add(stack("1", 1, 3))
    assert prof.too_few and all(r.error_pct is None for r in prof.flat(5))
    text = prof.flat_text("hdr")
    assert "too few samples to rank" in text and "%" not in text.replace("(all threads waiting)", "")
    prof.add(stack("1", 1, 3))
    assert not prof.too_few
    text = prof.flat_text("hdr")
    assert "too few" not in text and "100.0% ±0.0  draw_tiles (render.c:88)  [self 30, total 30]" in text


def test_flat_text_shape_and_per_thread_tables():
    prof = make("all")
    for _ in range(30):
        prof.add(stack("1", 1, 3))
        prof.add(stack("2", 2, 3))
    text = prof.flat_text("perturbed: header line")
    lines = text.splitlines()
    assert lines[0] == "perturbed: header line"
    assert "thread 1:" in lines and "thread 2:" in lines
    assert "stop-thread samples are" not in text  # the note is for running mode only
    assert make().flat_text("h").splitlines()[1] == model.RUNNING_NOTE


def test_guessed_frames_dropped_and_counted():
    prof = make()
    prof.add(Sample("1", (F(1, "pc"), F(2, "guessed"), F(3, "guessed"))))
    prof.add(stack("1", 1, 3))
    assert prof.truncated == 1
    assert prof.folded() == [
        "PERTURBED;stop-thread;draw_tiles 1",
        "PERTURBED;stop-thread;main;draw_tiles 1",
    ]
    assert {r.function for r in prof.flat(10)} == {"draw_tiles", "main"}


def test_file_shown_as_basename_only():
    assert model.short_file("/src/build/render.c") == "render.c"
    assert model.short_file("C:\\dev\\main.c") == "main.c"
    assert model.short_file(None) is None and model.short_file("") is None
    prof = make()
    prof.add(stack("1", 1, 3))
    text = prof.flat_text("hdr")
    assert "render.c:88" in text and "main.c:5" in text
    assert "/src" not in text and "build/" not in text and "C:" not in text and "dev\\" not in text
    assert all(r.file in ("render.c", "main.c") for r in prof.flat(10))


def test_no_reply_line_has_long_hex():
    prof = make("all")
    for addr in (900, 70000, 4000000000):  # not in NAMES: shown as a short address
        prof.add(stack("1", addr, 3))
    for line in prof.flat_text("hdr").splitlines() + prof.folded():
        assert not re.search(r"[0-9a-fA-F]{9,}", line), line
    assert "0x0000" in prof.flat_text("hdr")


def test_fp_stacks_counted():
    prof = make()
    prof.add(stack("1", 1, 2, 3, how="fp"))
    prof.add(stack("1", 1, 3))
    assert prof.fp_stacks == 1
    assert "with fp frames 1" in prof.flat_text("hdr")


def test_bad_mode_and_empty_profile():
    with pytest.raises(ValueError):
        Profile(NAMES.get, mode="some")
    prof = make()
    assert prof.flat() == [] and prof.folded() == []
    assert prof.flat_text("hdr").splitlines()[-1] == "stacks cut short 0, with fp frames 0"


def test_no_verdict_and_no_claims_import():
    source = open(model.__file__, encoding="utf-8").read()
    assert "run.claims" not in source and "import anyio" not in source
    assert not re.search(r"\b(verdict|PASS)\b", source)
