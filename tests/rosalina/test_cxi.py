"""Row B0-1 support: the header checks of threeds_mcp.rosalina.cxi on synthetic module files (no console, no build)."""

import struct

import pytest

from threeds_mcp.rosalina import cxi

STOCK_SIZE = 0x6000  # a whole number of media units, above TINY_LIMIT
CAP = STOCK_SIZE


def make_file(size=STOCK_SIZE, content_units=None, magic=b"NCCH", title=b"rosalina"):
    """A synthetic module: zeros with the three header fields the loader reads."""
    data = bytearray(size)
    data[cxi.NCCH_MAGIC_OFFSET : cxi.NCCH_MAGIC_OFFSET + 4] = magic
    units = size // cxi.MEDIA_UNIT if content_units is None else content_units
    struct.pack_into("<I", data, cxi.CONTENT_SIZE_OFFSET, units)
    data[cxi.TITLE_OFFSET : cxi.TITLE_OFFSET + cxi.TITLE_LEN] = title
    return bytes(data)


def write(tmp_path, data, name="rosalina.cxi"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_constants_match_the_loader_struct():
    assert cxi.SIZEOF_CXI == 0x200 + 0x800
    assert cxi.TINY_LIMIT == 0xC00


def test_parse_reads_the_three_fields(tmp_path):
    info = cxi.parse(write(tmp_path, make_file()))
    assert info == cxi.CxiInfo(magic=b"NCCH", content_size=STOCK_SIZE // 0x200, title=b"rosalina", size=STOCK_SIZE)


def test_good_file_passes(tmp_path):
    path = write(tmp_path, make_file())
    assert cxi.problems(path, CAP) == []
    assert cxi.check(path, CAP).size == STOCK_SIZE


@pytest.mark.parametrize(
    ("data", "ids"),
    [
        (make_file(content_units=STOCK_SIZE // 0x200 + 4), ["length"]),  # cut: the file is shorter than its header claims
        (make_file(content_units=STOCK_SIZE // 0x200 - 4), ["length"]),  # padded: longer than its header claims
        (make_file(magic=b"NCCX"), ["magic"]),
        (make_file(title=b"rosalinX"), ["title"]),
        (make_file(title=b"rosalin\0"), ["title"]),  # the loader compares all 8 bytes
        (make_file(size=STOCK_SIZE + 0x200), ["cap"]),
        (make_file(size=cxi.TINY_LIMIT), ["tiny"]),  # exactly the limit is refused (firm.c:518 is <=)
        (b"", ["tiny"]),
        (b"NCCH", ["tiny"]),
    ],
)
def test_each_bad_file_fails_on_its_own_check(tmp_path, data, ids):
    assert cxi.problems(write(tmp_path, data), CAP) == ids
    with pytest.raises(cxi.CxiError) as err:
        cxi.check(write(tmp_path, data, "again.cxi"), CAP)
    assert list(err.value.problems) == ids


def test_size_just_above_tiny_limit_is_not_tiny(tmp_path):
    data = make_file(size=cxi.TINY_LIMIT + cxi.MEDIA_UNIT)
    assert cxi.problems_bytes(data, len(data)) == []


def test_cap_must_be_positive():
    with pytest.raises(ValueError):
        cxi.problems_bytes(make_file(), 0)


def test_drill_has_exact_size_and_fails_on_the_magic_only(tmp_path):
    stock = write(tmp_path, make_file())
    size = STOCK_SIZE + 0x18000
    data = cxi.make_drill(stock, size)
    assert len(data) == size
    assert data[0x100:0x104] == b"NCCX"
    assert cxi.problems_bytes(data, size) == ["magic"]
    # the body is the stock file then zero padding; only the magic and contentSize differ
    original = make_file()
    assert data[0x108 : len(original)] == original[0x108:]
    assert set(data[len(original) :]) == {0}


def test_drill_written_to_a_file(tmp_path):
    stock = write(tmp_path, make_file())
    out = tmp_path / "drill.cxi"
    cxi.make_drill(stock, STOCK_SIZE + 0x200, out)
    assert out.stat().st_size == STOCK_SIZE + 0x200
    assert cxi.problems(out, STOCK_SIZE + 0x200) == ["magic"]


def test_drill_refuses_bad_sizes_and_bad_stock(tmp_path):
    stock = write(tmp_path, make_file())
    with pytest.raises(ValueError):
        cxi.make_drill(stock, STOCK_SIZE + 1)  # not a multiple of 0x200
    with pytest.raises(ValueError):
        cxi.make_drill(stock, STOCK_SIZE - 0x200)  # below the stock size
    bad = write(tmp_path, make_file(magic=b"NCCX"), "bad.cxi")
    with pytest.raises(cxi.CxiError):
        cxi.make_drill(bad, STOCK_SIZE)


def test_round_up_media():
    assert cxi.round_up_media(0x200) == 0x200
    assert cxi.round_up_media(0x201) == 0x400
    assert cxi.round_up_media(1) == 0x200


def test_command_line(tmp_path, capsys):
    stock = write(tmp_path, make_file())
    assert cxi._main(["check", str(stock), "--cap", str(CAP)]) == 0
    assert cxi._main(["check", str(stock), "--cap", str(CAP - 1)]) == 1
    out = tmp_path / "d.cxi"
    assert cxi._main(["drill", str(stock), str(STOCK_SIZE + 1), str(out)]) == 0
    assert out.stat().st_size == STOCK_SIZE + 0x200
    capsys.readouterr()


def test_manifest_records_the_checked_file(tmp_path):
    path = write(tmp_path, make_file())
    content = cxi.manifest(path, CAP, {"luma_commit": "b3282131"})
    assert content["size"] == STOCK_SIZE
    assert content["title"] == "rosalina"
    assert content["size_cap"] == CAP
    assert len(content["sha256"]) == 64
    assert content["luma_commit"] == "b3282131"
    with pytest.raises(ValueError):
        cxi.manifest(path, CAP, {"size": 1})
    with pytest.raises(cxi.CxiError):
        cxi.manifest(write(tmp_path, make_file(magic=b"NCCX"), "x.cxi"), CAP, {})


def test_manifest_command_line(tmp_path):
    path = write(tmp_path, make_file())
    out = tmp_path / "MANIFEST.json"
    argv = ["manifest", str(path), "--cap", str(CAP), "--out", str(out), "--field", "name=mcp-0", "--json-field", "tools={\"a\": 1}"]
    assert cxi._main(argv) == 0
    text = out.read_text(encoding="utf-8")
    assert '"name": "mcp-0"' in text and '"a": 1' in text


def test_sf8_manifest_records_where_the_cap_came_from(tmp_path):
    path = write(tmp_path, make_file())
    assert cxi.manifest(path, CAP, {}, pins_cap=CAP)["size_cap_source"] == "pins"
    assert cxi.manifest(path, 99999999, {}, pins_cap=CAP)["size_cap_source"] == "override"
    assert cxi.manifest(path, CAP, {})["size_cap_source"] == "unknown"


def test_sf8_manifest_command_line_reads_the_cap_from_pins(tmp_path):
    path = write(tmp_path, make_file())
    pins = tmp_path / "pins.env"
    pins.write_text(f"LUMA_TAG=v13.4\nSIZE_CAP={CAP} # note\n", encoding="utf-8")
    out = tmp_path / "MANIFEST.json"
    assert cxi._main(["manifest", str(path), "--cap", str(CAP), "--out", str(out), "--pins", str(pins)]) == 0
    assert '"size_cap_source": "pins"' in out.read_text(encoding="utf-8")
    assert cxi._main(["manifest", str(path), "--cap", str(CAP + 0x200), "--out", str(out), "--pins", str(pins)]) == 0
    assert '"size_cap_source": "override"' in out.read_text(encoding="utf-8")


def test_read_pin_values_handles_quotes_and_comments(tmp_path):
    pins = tmp_path / "pins.env"
    pins.write_text("# c\nA=1\nB='D:\\x y'\nC=r68-1 # tail\n", encoding="utf-8")
    assert cxi.read_pin_values(pins) == {"A": "1", "B": "D:\\x y", "C": "r68-1"}
