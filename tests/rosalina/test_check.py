"""`3ds-mcp rosalina check`: version go/no-go over a fake debugger stream, and the three-name card report."""

import io
import ftplib
from pathlib import Path

import pytest

from tests.rosalina.test_cxi import make_file
from tests.rosalina.test_install import FakeFtp, module
from threeds_mcp import cli
from threeds_mcp.gdb.rsp import frame
from threeds_mcp.rosalina import check, install

PINS = check.Pins("v13.4", "b3282131c4c091cfa9a57d59c1b6fc67f08a3a3f")

# Luma's own template (sysmodules/rosalina/source/gdb/xml/osdata_cfw_version_template.xml), filled as xfer.c:73 does.
TEMPLATE = (
    '<?xml version="1.0"?>\n<!DOCTYPE target SYSTEM "osdata.dtd">\n<osdata type="cfwversion">\n  <item>\n'
    '    <column name="Version">%s</column>\n    <column name="Commit hash">%08x</column>\n'
    '    <column name="Release">%s</column>\n  </item>\n</osdata>\n')


# The types listing a real New 3DS on v13.4 sent (H0-1, 2026-11-18): the column is "Type", capital T.
REAL_TYPES = (
    '<?xml version="1.0"?>\n<!DOCTYPE target SYSTEM "osdata.dtd">\n<osdata type="types">\n'
    '  <item>\n    <column name="Type">cfwversion</column>\n'
    '    <column name="Description">Listing of the Luma3DS version, commit hash, etc.</column>\n'
    '    <column name="Title">CFW</column>\n  </item>\n'
    '  <item>\n    <column name="Type">memory</column>\n'
    '    <column name="Description">Listing of memory usage per region</column>\n'
    '    <column name="Title">Memory</column>\n  </item>\n'
    '  <item>\n    <column name="Type">processes</column>\n'
    '    <column name="Description">Listing of all processes</column>\n'
    '    <column name="Title">Processes</column>\n  </item>\n</osdata>\n')


def table(version="v13.4", commit=0xB3282131, release="Yes"):
    return TEMPLATE % (version, commit, release)


class FakeStream:
    """A byte stream that answers each RSP request with the canned reply (acks every packet)."""

    def __init__(self, version_text):
        self.version_text = version_text
        self.incoming = b""
        self.closed = False
        self.sent = []

    async def send(self, data):
        self.sent.append(data)
        payload = data[1:data.index(b"#")]
        if payload == b"?":
            reply = b"W00"
        elif payload.startswith(b"qSupported"):
            reply = b"PacketSize=1000"
        elif payload == b"!":
            reply = b"OK"
        elif payload.startswith(b"qXfer:osdata:read::"):
            reply = b"l" + REAL_TYPES.encode()
        else:
            reply = b"l" + self.version_text.encode()
        self.incoming += b"+" + frame(reply)

    async def receive(self, max_bytes=65536):
        if not self.incoming:
            raise check.anyio.EndOfStream
        chunk, self.incoming = self.incoming[:max_bytes], self.incoming[max_bytes:]
        return chunk

    async def aclose(self):
        self.closed = True


def connector_for(text):
    stream = FakeStream(text)

    async def connect(host, port):
        return stream

    return connect, stream


def args(sd=None, ftp=None, build_dir=Path("/nonexistent-build-dir")):
    return type("A", (), {"sd": sd, "ftp": ftp, "build_dir": build_dir})()


def run(text, host="127.0.0.1", **kw):
    connect, stream = connector_for(text)
    out, err = io.StringIO(), io.StringIO()
    code = check.run_check(args(**kw), out, err, host, PINS, connect)
    return code, out.getvalue(), err.getvalue(), stream


def test_pinned_version_is_go():
    code, out, _, stream = run(table())
    assert code == 0 and out.startswith("GO") and stream.closed


@pytest.mark.parametrize("text", [table("v13.3"), table("v13.4-2-gabcdef0"), table("v14.0")])
def test_other_version_is_no_go(text):
    code, out, _, _ = run(text)
    assert code == 1 and out.startswith("NO-GO") and "version" in out


def test_sf2_same_tag_but_another_commit_is_no_go_and_names_the_commit():
    code, out, _, _ = run(table(commit=0xDEADBEEF))
    assert code == 1 and out.startswith("NO-GO") and "commit (pinned b3282131)" in out and "deadbeef" in out
    assert "version (" not in out and "release" not in out.split("differs:")[1]


def test_sf2_a_non_release_build_is_no_go_and_names_the_release_flag():
    code, out, _, _ = run(table(release="No"))
    assert code == 1 and "release flag" in out and "commit (" not in out


def test_sf2_a_table_without_a_commit_column_is_no_go():
    xml = '<osdata type="cfwversion"><item><column name="Version">v13.4</column></item></osdata>'
    code, out, _, _ = run(xml)
    assert code == 1 and "commit (pinned b3282131)" in out


def test_sf2_parse_cfw_table_reads_the_real_template():
    info = check.parse_cfw_table(table())
    assert (info.version, info.commit, info.release) == ("v13.4", "b3282131", "Yes")


def test_debugger_off_is_no_go():
    async def refuse(host, port):
        raise ConnectionRefusedError

    out = io.StringIO()
    code = check.run_check(args(), out, io.StringIO(), "127.0.0.1", PINS, refuse)
    assert code == 1 and "debugger is off" in out.getvalue()


def test_card_report_lists_three_names_and_flags_a_cut_swap(tmp_path):
    card = tmp_path / "card"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card, ".new").write_bytes(make_file())
    module(card, ".bak").write_bytes(b"old")
    code, out, _, _ = run(table(), sd=str(card))
    assert code == 1
    assert "rosalina.cxi: absent" in out and "rosalina.cxi.bak: 3 bytes" in out
    assert "a swap was cut; run the install again" in out


def test_card_report_healthy_over_ftp():
    ftp = FakeFtp({"/luma/sysmodules/rosalina.cxi": b"abc", "/boot.firm": b"x"})
    ftp.dirs.add("/luma/sysmodules")
    out = io.StringIO()
    connect, _ = connector_for(table())
    code = check.run_check(args(ftp="192.0.2.9:5000"), out, io.StringIO(), "127.0.0.1", PINS, connect, lambda h, p: ftp)
    assert code == 0 and "rosalina.cxi: 3 bytes" in out.getvalue() and "rosalina.cxi.new: absent" in out.getvalue()


def test_read_pins_reads_the_project_file():
    pins = check.read_pins()
    assert pins.tag == "v13.4" and pins.commit.startswith("b3282131")


def test_cli_check_without_a_console_address_says_so(capsys):
    assert cli.main(["rosalina", "check"]) == 1
    assert "no console address" in capsys.readouterr().err


def healthy_card(tmp_path, data=None):
    card = tmp_path / "card"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card).write_bytes(make_file() if data is None else data)
    return card


def manifest_dir(tmp_path):
    from tests.rosalina.test_install import write_build

    return write_build(tmp_path / "build")


def test_sf5_check_sd_compares_the_card_with_the_manifest(tmp_path):
    card = healthy_card(tmp_path)
    build = manifest_dir(tmp_path)
    out, err = io.StringIO(), io.StringIO()
    assert check.run_check(args(sd=str(card), build_dir=build), out, err, None, PINS) == 0
    assert "matches MANIFEST.json" in out.getvalue()
    module(card).write_bytes(make_file()[:-1] + b"\x01")
    out = io.StringIO()
    assert check.run_check(args(sd=str(card), build_dir=build), out, err, None, PINS) == 1
    assert "DIFFERS from MANIFEST.json" in out.getvalue()


def test_sf12_check_sd_without_a_console_address_still_prints_the_card_report(tmp_path):
    card = healthy_card(tmp_path, b"abc")
    out, err = io.StringIO(), io.StringIO()
    code = check.run_check(args(sd=str(card)), out, err, None, PINS)
    text = out.getvalue()
    assert code == 0 and err.getvalue() == ""
    assert "version: not checked (no console address)" in text and "rosalina.cxi: 3 bytes" in text


def test_sf12_cli_check_sd_with_no_console_toml_prints_the_card(tmp_path, capsys):
    card = healthy_card(tmp_path, b"abc")
    code = cli.main(["rosalina", "check", "--sd", str(card), "--build-dir", str(tmp_path / "none")])
    captured = capsys.readouterr()
    assert code == 0 and "rosalina.cxi: 3 bytes" in captured.out and "no console address" in captured.out


def test_sf12_cut_swap_without_a_host_is_still_exit_1(tmp_path):
    card = tmp_path / "card"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card, ".new").write_bytes(b"n")
    module(card, ".bak").write_bytes(b"b")
    out = io.StringIO()
    assert check.run_check(args(sd=str(card)), out, io.StringIO(), None, PINS) == 1
    assert "a swap was cut" in out.getvalue()


# ---- AU4a2: a card with an update record, and a card with .bad and .new but no module
def _trial_card(tmp_path, files, record):
    from tests.rosalina.test_trialcard import card as trial_card

    return trial_card(tmp_path, files, record)


def test_e6_a_record_gives_its_state_and_the_advice_and_is_false(tmp_path):
    from tests.rosalina.test_trialcard import NEW, OLD, STUCK, make_record

    root, target = _trial_card(tmp_path, {"cxi": NEW, "new": OLD}, make_record(STUCK))
    out = io.StringIO()
    assert check.card_report(target, out) is False
    text = out.getvalue()
    assert "update record: state STUCK" in text and "new build 22, old build 21" in text
    assert "rosalina.cxi.new: sha256 " in text and "rosalina.cxi.bad: absent" in text
    assert "rename rosalina.cxi.new to rosalina.cxi" in text and "never run the install: it would delete that file" in text
    assert "install again" not in text and "run the install again" not in text
    out = io.StringIO()  # over the CLI route too: exit 1
    assert check.run_check(args(sd=str(root)), out, io.StringIO(), None, PINS) == 1


def test_e6_a_damaged_record_says_row_9_and_never_install_again(tmp_path):
    from tests.rosalina.test_trialcard import OLD, STUCK, make_record

    broken = bytearray(make_record(STUCK))
    broken[20] ^= 1
    _, target = _trial_card(tmp_path, {"cxi": OLD}, bytes(broken))
    out = io.StringIO()
    assert check.card_report(target, out) is False
    text = out.getvalue()
    assert "update record: damaged" in text and "the record is damaged" in text and "no file here is provably the old module" not in text
    assert "run the install with a build you trust" in text and "install again" not in text


def test_e6_no_record_with_bad_and_new_but_no_module_is_false_and_names_the_new_set(tmp_path):
    from tests.rosalina.test_trialcard import FILES

    from tests.rosalina.test_sets import put_set

    build = tmp_path / "build"
    put_set(build, "release", make_file(), 5)  # MANIFEST-release.json describes make_file()
    card = tmp_path / "card"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    (card / "luma" / "sysmodules" / FILES["new"]).write_bytes(make_file())
    (card / "luma" / "sysmodules" / FILES["bad"]).write_bytes(b"bad")
    out = io.StringIO()
    assert check.card_report(install.FolderTarget(card), out, build) is False
    text = out.getvalue()
    assert "rename rosalina.cxi.new to rosalina.cxi if `check` names its set, else copy both files to the Mac first" in text
    assert "rosalina.cxi.new is set release" in text
    assert "update record" not in text


def test_e6_no_record_and_no_cut_keeps_todays_text(tmp_path):
    build = manifest_dir(tmp_path)
    out = io.StringIO()
    assert check.card_report(install.FolderTarget(healthy_card(tmp_path)), out, build) is True
    text = out.getvalue()
    assert "matches MANIFEST.json" in text and "update record" not in text and "rosalina.cxi.bad: absent" in text
