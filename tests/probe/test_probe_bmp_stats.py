import struct
import zlib

import pytest

from probe import analyze_edges as ae
from probe import bmp


def test_bmp_header_rows_and_png():
    image = bmp.make_test_bmp(7, 5, lambda x, y: (x * 30, y * 40, 7))
    header = bmp.read_header(lambda count, offset: image[offset:offset + count])
    assert (header.width, header.height, header.row_bytes) == (7, 5, 24)
    row = bmp.read_row(lambda count, offset: image[offset:offset + count], header, 2)
    assert row[:3] == bytes((7, 80, 0))  # BGR of pixel (0, 2)
    png = bmp.bmp_bytes_to_png(image)
    assert png.startswith(b"\x89PNG")
    idat = png[png.index(b"IDAT") + 4:png.index(b"IEND") - 8]
    raw = zlib.decompress(idat)
    assert len(raw) == 5 * (1 + 21)
    ihdr = png[16:29]
    assert struct.unpack(">II", ihdr[:8]) == (7, 5)


def test_bmp_rejects_garbage():
    with pytest.raises(bmp.BmpError):
        bmp.parse_header(b"XX" + b"\0" * 80)


def test_sequence_is_seeded_and_chunked():
    a = ae.gen_sequence(5, 40, 100, 100)
    assert a == ae.gen_sequence(5, 40, 100, 100)
    assert a != ae.gen_sequence(6, 40, 100, 100)
    chunks = ae.chunk_sequence(a)
    assert all(sum(p.hold_ms + p.gap_ms for p in c) <= 10_000 for c in chunks)
    assert sum(len(c) for c in chunks) == 40


def test_align_names_loss_duplicate_reorder():
    expected = list("ABCDEFGH")
    assert ae.align(expected, expected).events == []
    lost = ae.align(expected, list("ABDEFGH"))
    assert [e.kind for e in lost.events] == ["loss"] and lost.events[0].detail == "C"
    dup = ae.align(expected, list("ABCCDEFGH"))
    assert [e.kind for e in dup.events] == ["duplicate"]
    swap = ae.align(expected, list("ABDCEFGH"))
    assert [e.kind for e in swap.events] == ["reorder"]
    sub = ae.align(expected, list("ABCXEFGH"))
    assert [e.kind for e in sub.events] == ["substitution"]


def test_edges_csv_and_drop_seconds():
    text = "ms,frame,input,edge\n1000,60,A,down\n1100,66,A,up\n2000,120,B,down\n"
    rows = ae.parse_edges_csv(text)
    assert ae.down_inputs(rows) == ["A", "B"]
    frames = ("ms,frames,ge50ms,max_us,event\n1000,60,0,16000,\n2000,50,0,40000,\n"
              "3000,58,2,17000,\n4000,10,5,900000,resume\n")
    assert ae.drop_seconds(frames) == [2000, 3000]
    assert ae.mark_app_drops([2500, 1500], [2000]) == [True, False]


def test_bounds():
    assert ae.rule_of_three(1000) == pytest.approx(0.003)
    # one-sided 95 % Clopper-Pearson upper bound for 0 events equals 1 - 0.05^(1/n)
    assert ae.clopper_pearson_upper(0, 100) == pytest.approx(1 - 0.05 ** (1 / 100), rel=1e-6)
    # known value: 1 event in 10 trials -> 0.3942 (one-sided 95 %)
    assert ae.clopper_pearson_upper(1, 10) == pytest.approx(0.3942, abs=1e-3)
    assert ae.upper_bound(0, 500)[1] == "rule-of-three"
    assert ae.upper_bound(2, 500)[1] == "clopper-pearson-95"
    with pytest.raises(ValueError):
        ae.clopper_pearson_upper(5, 3)


def test_summarize_attributes_events_per_segment():
    expected = ["A"] * 4 + ["B"] * 4
    rows = [(i, i, name, "down") for i, name in enumerate(list("AAAABBB"))]
    report = ae.summarize(expected, rows, [("50/50", 4), ("100/100", 4)])
    assert report["loss"]["count"] == 1
    assert report["per_segment"]["100/100"]["events"] == 1
    assert report["per_segment"]["50/50"]["events"] == 0
    assert report["loss"]["method"] == "clopper-pearson-95"
