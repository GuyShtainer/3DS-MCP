"""Lane RN: the checks (PLAN 4.9), the mark baseline (review B5), build-id decoding (4.3) and the app-state tracker (4.6.4)."""

from __future__ import annotations

import itertools

import pytest

from threeds_mcp.recipes import predicates as pred
from threeds_mcp.server.results import ResultClass

HEADER = b"ms,frame,input,edge\n"
CSV_Y = {"csv_count": {"where": {"input": "Y", "edge": "down"}, "op": "==", "value": 1}}


# ---- compare and the simple checks -----------------------------------------------------------------
@pytest.mark.parametrize(
    ("op", "a", "b", "want"),
    [("==", 1, 1, True), ("!=", 1, 2, True), ("<", 1, 2, True), ("<=", 2, 2, True), (">", 3, 2, True), (">=", 2, 3, False),
     ("<", "a", 1, False), ("==", "a", "a", True)],
)  # fmt: skip
def test_compare_ops_and_type_mismatch_is_false(op, a, b, want):
    assert pred.compare(op, a, b) is want


def test_compare_unknown_op_raises():
    with pytest.raises(ValueError):
        pred.compare("~=", 1, 1)


def test_memory_check_value_and_advances():
    assert pred.check_memory({"op": "==", "value": 5}, 5).ok
    res = pred.check_memory({"op": "==", "value": 5}, 6)
    assert not res.ok and "observed 6" in res.text
    assert pred.check_memory({"op": "advances", "gap_ms": 500}, 10, 11).ok
    assert not pred.check_memory({"op": "advances", "gap_ms": 500}, 10, 10).ok
    assert not pred.check_memory({"op": "advances", "gap_ms": 500}, 10, "x").ok
    assert pred.check_memory({"op": "==", "value": "abc"}, "abc").ok
    assert not pred.check_memory({"op": "<", "value": 3}, "abc").ok  # cannot order a string against a number


def test_probe_field_check_dotted():
    data = {"counters": {"max_ms": 12}}
    assert pred.check_probe({"field": "counters.max_ms", "op": "<=", "value": 20}, data).ok
    assert not pred.check_probe({"field": "counters.max_ms", "op": "<=", "value": 5}, data).ok
    missing = pred.check_probe({"field": "counters.nope", "op": "==", "value": 1}, data)
    assert not missing.ok and "not in the probe result" in missing.text


def test_peek_value_unwraps_the_entry():
    assert pred.peek_value({"values": {"g_frame": {"type": "u32", "value": 9}}}, "g_frame") == 9
    with pytest.raises(KeyError):
        pred.peek_value({"values": {}}, "g_frame")


# ---- build ids (4.3) ------------------------------------------------------------------------------
def test_build_id_decoding():
    assert pred.build_id_from_peek({"type": "char[64]", "value": "20261102-ab.c+probe"}) == ("20261102-ab.c+probe", "")
    assert pred.build_id_from_peek({"type": "bytes", "value": b"abc-1\0junk".hex()}) == ("abc-1", "")
    for bad in ({"type": "char[64]", "value": ""}, {"type": "char[64]", "value": "has space"}, {"type": "char[64]", "value": "x" * 65},
                {"type": "bytes", "value": "zz"}, {"type": "u32", "value": 7}):  # fmt: skip
        assert pred.build_id_from_peek(bad)[0] is None
        assert pred.build_id_from_peek(bad)[1] == "unreadable build id"


# ---- regions (4.9, B5) ----------------------------------------------------------------------------
def mark_of(data: bytes, path: str = "p") -> pred.Mark:
    return pred.Mark(path, len(data), pred.sha1_hex(data))


def test_region_after_a_mark_ignores_earlier_rows():
    before = HEADER + b"1,1,Y,down\n2,2,Y,up\n"
    after = before + b"3,3,Y,down\n"
    region = pred.log_region(after, "mark", mark_of(before))
    assert region.error == "" and region.lines == ["3,3,Y,down"]
    assert pred.check_log(CSV_Y, region).ok  # the old Y row does not count: exactly the one new row


def test_prefilled_log_with_the_key_row_fails_when_the_press_is_lost():
    """B5: a down row of an earlier run is in the file at the mark; the press is lost; the check must not see it."""
    before = HEADER + b"1,1,Y,down\n"
    region = pred.log_region(before, "mark", mark_of(before))  # nothing was pressed since the mark
    res = pred.check_log(CSV_Y, region)
    assert not res.ok and res.observed == 0


def test_whole_file_region_counts_old_rows_and_header_is_not_a_row():
    data = HEADER + b"1,1,Y,down\n"
    region = pred.log_region(data, "file", None)
    assert pred.check_log(CSV_Y, region).ok
    assert pred.check_log({"csv_count": {"where": {"input": "input"}, "op": "==", "value": 0}}, region).ok  # header not a row


def test_mark_of_size_zero_takes_the_whole_file():
    zero = pred.Mark("p", 0, pred.sha1_hex(b""))
    data = HEADER + b"1,1,Y,down\n"
    region = pred.log_region(data, "mark", zero)
    assert region.offset == 0 and pred.check_log(CSV_Y, region).ok


def test_rewritten_or_shorter_log_is_an_error():
    before = HEADER + b"1,1,Y,down\n"
    other = HEADER + b"9,9,Y,down\n"
    assert pred.log_region(other, "mark", mark_of(before)).error == pred.REWRITTEN
    assert pred.log_region(HEADER, "mark", mark_of(before)).error == pred.REWRITTEN
    res = pred.check_log(CSV_Y, pred.log_region(other, "mark", mark_of(before)))
    assert not res.ok and res.text == pred.REWRITTEN


def test_partial_last_line_is_left_out_and_noted():
    data = HEADER + b"1,1,Y,down\n2,2,Y,do"
    region = pred.log_region(data, "file", None)
    assert region.lines == ["ms,frame,input,edge", "1,1,Y,down"]
    assert any("no newline" in n for n in region.notes)
    assert pred.check_log(CSV_Y, region).notes == tuple(region.notes)


def test_mark_that_ended_inside_a_line_drops_the_remainder():
    full = HEADER + b"1,1,Y,down\n2,2,Y,down\n"
    cut = len(HEADER) + 5  # inside the first row
    mark = pred.Mark("p", cut, pred.sha1_hex(full[:cut]))
    region = pred.log_region(full, "mark", mark)
    assert region.lines == ["2,2,Y,down"] and any("inside a line" in n for n in region.notes)


def test_missing_mark_and_unknown_since():
    assert pred.log_region(b"x\n", "mark", None).error
    assert pred.log_region(b"x\n", "later", None).error


def test_contains_absent_lines():
    region = pred.log_region(b"a one\nb two\n", "file", None)
    assert pred.check_log({"contains": "two"}, region).ok
    assert not pred.check_log({"contains": "three"}, region).ok
    assert pred.check_log({"absent": "three"}, region).ok
    assert not pred.check_log({"absent": "one"}, region).ok
    assert pred.check_log({"lines": {"op": "==", "value": 2}}, region).ok
    assert not pred.check_log({"lines": {"op": ">", "value": 2}}, region).ok
    assert not pred.check_log({"bogus": 1}, region).ok


def test_csv_count_errors():
    region = pred.log_region(HEADER + b"1,1,Y,down\n", "file", None)
    assert "not in the header" in pred.check_log({"csv_count": {"where": {"nope": "x"}, "op": "==", "value": 0}}, region).text
    no_header = pred.log_region(b"partial", "file", None)
    assert "no complete header" in pred.check_log(CSV_Y, no_header).text
    ragged = pred.log_region(HEADER + b"1,1,Y\n1,1,Y,down\n", "file", None)
    assert pred.check_log(CSV_Y, ragged).ok  # the short row cannot be matched to the header and is ignored


# ---- AT5a: the number check (T17) ------------------------------------------------------------------
FPS_LOG = b"".join(
    f"t {i} fps {v} slider 40\n".encode() for i, v in enumerate(["5.0", "29.8", "30", "29.6", "30.2", "1.5"])
)


def _num(**spec):
    spec.setdefault("after", "fps ")
    spec.setdefault("op", ">=")
    spec.setdefault("value", 29)
    return {"number": spec}


def _fps(check):
    return pred.check_log(check, pred.log_region(FPS_LOG, "file", None))


def test_t17_all_needs_the_skips_to_drop_the_disturbed_edges():
    assert not _fps(_num()).ok  # the first and last values are bad
    bad = _fps(_num())
    assert bad.observed == 5.0
    assert _fps(_num(skip_first=1, skip_last=1)).ok


def test_t17_any_and_last():
    assert _fps(_num(which="any", op="<", value=2)).ok  # 1.5 is under 2
    assert not _fps(_num(which="any", op="<", value=2, skip_last=1)).ok
    last = _fps(_num(which="last", op="<", value=2))
    assert last.ok and last.observed == 1.5
    last = _fps(_num(which="last", skip_last=1))
    assert last.ok and last.observed == 30.2


def test_t17_no_line_nothing_left_and_a_line_without_a_number_are_false():
    none = _fps(_num(after="zzz "))
    assert not none.ok and "no line" in none.text
    left = _fps(_num(skip_first=3, skip_last=3))
    assert not left.ok and "nothing left" in left.text
    assert not _fps(_num(skip_first=6)).ok
    data = FPS_LOG + b"t 7 fps off slider 40\n"
    res = pred.check_log(_num(skip_first=1, skip_last=0, value=0), pred.log_region(data, "file", None))
    assert not res.ok and "no number" in res.text
    skipped = pred.check_log(_num(skip_first=1, skip_last=1, op=">", value=0), pred.log_region(b"fps x\nfps 3\nfps y\n", "file", None))
    assert skipped.ok  # bad lines inside the skipped ones do not matter


def test_t17_the_first_place_of_the_text_counts_and_negatives_read():
    region = pred.log_region(b"a fps -4.5 fps 99\n", "file", None)
    res = pred.check_log(_num(op="<", value=0), region)
    assert res.ok and res.observed == -4.5


# ---- AT-FIX1 M3, m5, m15: a number followed by something that makes it another number is no number --------------------
def _line(text: str, **spec):
    return pred.check_log(_num(after="state ", **spec), pred.log_region(f"state {text}\n".encode(), "file", None))


@pytest.mark.parametrize(
    "text", ["0x2", "1e5", "29abc", "30,5", "1.2.3", "5-30", "12_3", "7x", "2E3", "40ms"],
)
def test_m3_a_figure_with_more_after_it_is_never_read_by_its_front_part(text):
    res = _line(text, op="==", value=int(text[0]) if text[0] != "4" else 40)
    assert not res.ok and "not a plain number" in res.text, (text, res)
    assert not _line(text, op="<=", value=100).ok


@pytest.mark.parametrize(("text", "want"), [("0", 0), ("0 ", 0), ("60.", 60), ("60, then", 60), ("-4.5)", -4.5), ("3 ms", 3)])
def test_m3_a_figure_that_ends_cleanly_still_reads(text, want):
    res = _line(text, op="==", value=want)
    assert res.ok and res.observed == want, (text, res)


def test_m5_a_figure_of_thousands_of_digits_is_a_false_check_not_an_error():
    res = _line("9" * 4400, op=">", value=0)
    assert not res.ok and "not a plain number" in res.text


def test_m15_all_looks_at_every_line_not_the_first_only():
    log = pred.log_region(b"fps 30\nfps 30\nfps 12\nfps 30\n", "file", None)
    res = pred.check_log(_num(op=">=", value=29), log)
    assert not res.ok and res.observed == 12
    assert pred.check_log(_num(op=">=", value=12), log).ok


# ---- AT5b.2, T16: the check of a hold on its samples at 500 and 1500 ms ----------------------------------------------
def _rows(first, second, **second_extra):
    def row(ms, value):
        return {"ms": ms, "kind": "read", "during": True, "values": {"g_x": {"type": "u32", "value": value}}}

    return [row(500, first), {**row(1500, second), **second_extra}]


@pytest.mark.parametrize("first, second, op, value, want", [
    (5, 9, "changed", None, True), (5, 9, "same", None, False),
    (5, 5, "changed", None, False), (5, 5, "same", None, True),
    (5, 9, ">=", 9, True), (9, 5, ">=", 9, False),
    ("00ff", "00fe", "changed", None, True),
])
def test_t16_a_hold_check_on_two_samples(first, second, op, value, want):
    check = {"symbol": "g_x", "op": op, **({} if value is None else {"value": value})}
    assert pred.check_samples(check, _rows(first, second)).ok is want


@pytest.mark.parametrize("extra", [{"during": False}, {"error": "no answer"}])
@pytest.mark.parametrize("op", ["changed", "same"])
def test_t16_a_sample_outside_the_hold_or_failed_does_not_count(extra, op):
    got = pred.check_samples({"symbol": "g_x", "op": op}, _rows(5, 9, **extra))
    assert not got.ok and "no sample inside the hold" in got.text


NAN = float("nan")


@pytest.mark.parametrize("first, second, op, value", [
    (NAN, NAN, "changed", None), (1.0, NAN, "changed", None), (NAN, NAN, "same", None), (5.0, NAN, "!=", 0.0), (5.0, 5.0, "!=", NAN),
])
def test_a_nan_on_either_side_is_false_and_says_so(first, second, op, value):
    got = pred.check_samples({"symbol": "g_x", "op": op, **({} if value is None else {"value": value})}, _rows(first, second))
    assert not got.ok and "not a number" in got.text, got.text
    assert pred.compare("!=", NAN, 0.0) is False and "not a number" in pred.check_memory({"op": "!=", "value": 0.0}, NAN).text


def test_a_hold_check_without_samples_is_false():
    assert not pred.check_samples({"symbol": "g_x", "op": "==", "value": 0}, []).ok


# ---- AT5b.3 (ruling m4): a smallest number of lines ------------------------------------------------------------------
@pytest.mark.parametrize("count, want", [(7, False), (8, True)])
def test_min_lines_counts_the_lines_left_after_the_skips(count, want):
    check = {"number": {"after": "fps ", "op": ">=", "value": 29, "skip_first": 2, "skip_last": 2, "min_lines": 4}}
    got = pred.check_log(check, pred.log_region(b"fps 30\n" * count, "file", None))
    assert got.ok is want
    if not want:
        assert got.text == "3 line(s) left, 4 needed"
