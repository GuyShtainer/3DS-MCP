"""Row B0-5: the install CLI (PLAN sections 3.1, 3.2, 6.2a, 8.3). Folder back end plus a fake FTP object; no console."""

import ftplib
import hashlib
import io
import json
import re
import stat

import pytest

from tests.rosalina.test_cxi import CAP, make_file
from threeds_mcp import cli, config
from threeds_mcp.rosalina import cxi, install

DRILL_SIZE = CAP + 0x2000


class FakeFtp:
    """Just enough of ftplib.FTP: a dict of files, a set of folders, strict about renames onto existing names."""

    def __init__(self, files=None, flip_on_store=None):
        self.files = dict(files or {})
        self.dirs = {"/", "/luma"}
        self.flip_on_store = flip_on_store  # a name suffix whose stored copy gets one byte flipped
        self.log = []

    def nlst(self, path):
        path = path.rstrip("/") or "/"
        if path not in self.dirs:
            raise ftplib.error_perm("550 no such folder")
        prefix = path.rstrip("/") + "/"
        names = {p[len(prefix):].split("/")[0] for p in list(self.files) + list(self.dirs) if p.startswith(prefix) and p != path}
        return [prefix + n for n in sorted(names)]

    def size(self, path):
        if path not in self.files:
            raise ftplib.error_perm("550 no such file")
        return len(self.files[path])

    def retrbinary(self, command, callback):
        callback(self.files[command[5:]])

    def storbinary(self, command, fp):
        path = command[5:]
        data = bytearray(fp.read())
        if self.flip_on_store and path.endswith(self.flip_on_store):
            data[len(data) // 2] ^= 1
        self.files[path] = bytes(data)
        self.log.append(("store", path))

    def delete(self, path):
        del self.files[path]
        self.log.append(("delete", path))

    def rename(self, source, destination):
        assert destination not in self.files, "rename onto an existing name"
        self.files[destination] = self.files.pop(source)
        self.log.append(("rename", source, destination))

    def mkd(self, path):
        self.dirs.add(path)


class Cut(install.FolderTarget):
    """A folder card that loses power at the n-th rename (before it happens)."""

    def __init__(self, root, cut_at_rename):
        super().__init__(root)
        self.renames = 0
        self.cut_at = cut_at_rename
        self.log = []

    def rename(self, source, destination):
        self.renames += 1
        if self.renames == self.cut_at:
            raise install.TargetError("power cut")
        self.log.append(("rename", source, destination))
        super().rename(source, destination)

    def delete(self, path):
        self.log.append(("delete", path))
        super().delete(path)


class FlipFolder(install.FolderTarget):
    """A folder card whose write damages one byte of the module copy."""

    def write(self, path, data):
        if path.endswith(".new"):
            data = bytearray(data)
            data[100] ^= 1
            data = bytes(data)
        super().write(path, data)


def write_build(directory, data=None, manifest_from=None):
    directory.mkdir(parents=True, exist_ok=True)
    data = make_file() if data is None else data
    (directory / "rosalina.cxi").write_bytes(data)
    reference = data if manifest_from is None else manifest_from
    manifest = {"sha256": hashlib.sha256(reference).hexdigest(), "size": len(reference), "size_cap": CAP}
    (directory / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@pytest.fixture
def build(tmp_path):
    return write_build(tmp_path / "build")


@pytest.fixture
def card(tmp_path):
    root = tmp_path / "card"
    root.mkdir()
    return root


def run(target, build_dir, keep=(), drill=False):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        install.install(target, build_dir, keep, drill, out)
    except install.InstallError as exc:
        err.write(str(exc))
        code = 1
    return code, out.getvalue(), err.getvalue()


def module(card, suffix=""):
    return card / "luma" / "sysmodules" / f"rosalina.cxi{suffix}"


def test_clean_install(card, build):
    code, out, err = run(install.FolderTarget(card), build)
    assert (code, err) == (0, "")
    assert module(card).read_bytes() == make_file()
    assert not module(card, ".new").exists() and not module(card, ".bak").exists()
    assert hashlib.sha256(make_file()).hexdigest() in out


@pytest.mark.parametrize("name,data", [
    ("cut", make_file()[:-0x200]),
    ("padded", make_file() + bytes(0x200)),
    ("title", make_file(title=b"notrosal")),
    ("magic", make_file(magic=b"NCCX")),
    ("wrongmagic", make_file(magic=b"ABCD")),
])
def test_refuses_bad_file_and_touches_nothing(card, tmp_path, name, data):
    directory = write_build(tmp_path / name, data, manifest_from=data)
    code, _, err = run(install.FolderTarget(card), directory)
    assert code == 1 and err
    assert list(card.iterdir()) == []


def test_refuses_file_that_differs_from_manifest(card, tmp_path):
    directory = write_build(tmp_path / "m", make_file(), manifest_from=make_file(title=b"rosalina") + b"")
    other = bytearray(make_file())
    other[0x400] = 7  # same size and header, different hash
    (directory / "rosalina.cxi").write_bytes(bytes(other))
    code, _, err = run(install.FolderTarget(card), directory)
    assert code == 1 and "SHA-256" in err and list(card.iterdir()) == []


def test_normal_install_names_a_drill_file(card, tmp_path):
    drill = tmp_path / "stock"
    drill.mkdir()
    stock = drill / "stock.cxi"
    stock.write_bytes(make_file())
    data = cxi.make_drill(stock, DRILL_SIZE)
    directory = write_build(tmp_path / "d", data)
    code, _, err = run(install.FolderTarget(card), directory)
    assert code == 1 and "drill" in err and list(card.iterdir()) == []


def test_drill_installs_only_nccx_and_writes_no_key(card, tmp_path):
    stock = tmp_path / "stock.cxi"
    stock.write_bytes(make_file())
    directory = tmp_path / "d"
    directory.mkdir()
    cxi.make_drill(stock, DRILL_SIZE, directory / "rosalina-drill.cxi")
    code, out, err = run(install.FolderTarget(card), directory, drill=True)
    assert (code, err) == (0, "")
    assert module(card).read_bytes()[0x100:0x104] == b"NCCX" and len(module(card).read_bytes()) == DRILL_SIZE
    assert not (card / "luma" / "mcp").exists()


def test_drill_flag_refuses_a_normal_file(card, build, tmp_path):
    (build / "rosalina-drill.cxi").write_bytes(make_file())
    code, _, err = run(install.FolderTarget(card), build, drill=True)
    assert code == 1 and "not a drill" in err and list(card.iterdir()) == []


@pytest.mark.parametrize("leftover", ["luma/native.firm", "luma/native.firm.cetk", "luma/sysmodules/other.cxi"])
def test_leftover_stops_and_is_named(card, build, leftover):
    path = card / leftover
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    code, _, err = run(install.FolderTarget(card), build)
    assert code == 1 and leftover in err
    assert not module(card).exists() and not module(card, ".new").exists()


def test_keep_lets_a_leftover_pass(card, build):
    (card / "luma").mkdir()
    (card / "luma" / "native.firm").write_bytes(b"x")
    code, _, err = run(install.FolderTarget(card), build, keep=["native.firm"])
    assert (code, err) == (0, "")
    assert module(card).exists()


def test_dot_underscore_files_are_ignored(card, build):
    (card / "luma" / "sysmodules").mkdir(parents=True)
    (card / "luma" / "._native.firm").write_bytes(b"x")
    (card / "luma" / "sysmodules" / "._rosalina.cxi").write_bytes(b"x")
    (card / "luma" / "sysmodules" / "._other.cxi").write_bytes(b"x")
    code, _, err = run(install.FolderTarget(card), build)
    assert (code, err) == (0, "")


def test_swap_is_delete_then_rename_and_never_onto_an_existing_name(card, build):
    sysdir = card / "luma" / "sysmodules"
    sysdir.mkdir(parents=True)
    module(card).write_bytes(b"old build")
    module(card, ".bak").write_bytes(b"older build")
    target = Cut(card, cut_at_rename=0)
    code, _, err = run(target, build)
    assert (code, err) == (0, "")
    assert target.log == [
        ("delete", "luma/sysmodules/rosalina.cxi.bak"),
        ("rename", "luma/sysmodules/rosalina.cxi", "luma/sysmodules/rosalina.cxi.bak"),
        ("rename", "luma/sysmodules/rosalina.cxi.new", "luma/sysmodules/rosalina.cxi"),
    ]
    assert module(card).read_bytes() == make_file() and module(card, ".bak").read_bytes() == b"old build"


def test_folder_target_refuses_rename_onto_existing(card):
    (card / "a").write_bytes(b"1")
    (card / "b").write_bytes(b"2")
    with pytest.raises(install.TargetError):
        install.FolderTarget(card).rename("a", "b")


def test_stop_between_the_renames_then_check_then_second_run_finishes(card, build):
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card).write_bytes(b"old build")
    code, _, err = run(Cut(card, cut_at_rename=2), build)
    assert code == 1 and "power cut" in err
    assert not module(card).exists()
    assert module(card, ".new").exists() and module(card, ".bak").read_bytes() == b"old build"
    from threeds_mcp.rosalina import check

    report = io.StringIO()
    assert check.card_report(install.FolderTarget(card), report) is False
    assert "a swap was cut; run the install again" in report.getvalue()
    code, _, err = run(install.FolderTarget(card), build)
    assert (code, err) == (0, "")
    assert module(card).read_bytes() == make_file()
    assert module(card, ".bak").read_bytes() == b"old build"  # the previous build was not thrown away
    assert not module(card, ".new").exists()


def test_read_back_catches_a_flipped_byte(card, build):
    code, _, err = run(FlipFolder(card), build)
    assert code == 1 and "read-back" in err and "SHA-256" in err
    assert not module(card).exists()
    assert not (card / "luma" / "mcp").exists()


def test_key_made_written_read_back_and_stored_0600(card, build):
    code, text, _ = run(install.FolderTarget(card), build)
    assert code == 0
    on_card = (card / "luma" / "mcp" / "key.bin").read_bytes()
    assert len(on_card) == 32
    assert config.read_rosalina_key() == on_card
    assert stat.S_IMODE(config.rosalina_key_path().stat().st_mode) == 0o600
    assert on_card.hex() not in text
    assert repr(on_card) not in text


def test_existing_card_key_is_never_replaced_or_stored(card, build):
    (card / "luma" / "mcp").mkdir(parents=True)
    (card / "luma" / "mcp" / "key.bin").write_bytes(b"K" * 32)
    code, text, _ = run(install.FolderTarget(card), build)
    assert code == 0 and (card / "luma" / "mcp" / "key.bin").read_bytes() == b"K" * 32
    assert config.read_rosalina_key() is None
    assert "KKKK" not in text


def test_new_card_reuses_the_macs_stored_key(card, build):
    config.store_rosalina_key(b"M" * 32)
    run(install.FolderTarget(card), build)
    assert (card / "luma" / "mcp" / "key.bin").read_bytes() == b"M" * 32


def test_store_refuses_a_different_key():
    config.store_rosalina_key(b"A" * 32)
    with pytest.raises(config.ConfigError):
        config.store_rosalina_key(b"B" * 32)


def test_key_read_back_mismatch_removes_the_key_file(card, build):
    class FlipKey(install.FolderTarget):
        def write(self, path, data):
            super().write(path, bytes([data[0] ^ 1]) + data[1:] if path.endswith("key.bin") else data)

    code, _, err = run(FlipKey(card), build)
    assert code == 1 and "key.bin" in err
    assert not (card / "luma" / "mcp" / "key.bin").exists()
    assert config.read_rosalina_key() is None


# ---- the FTP back end, on a fake FTP object ------------------------------------------------------------------------
def test_ftp_clean_install_and_swap_order(build):
    ftp = FakeFtp({"/luma/sysmodules/rosalina.cxi": b"old", "/luma/sysmodules/rosalina.cxi.bak": b"older"})
    ftp.dirs.add("/luma/sysmodules")
    code, _, err = run(install.FtpTarget(ftp), build)
    assert (code, err) == (0, "")
    assert ftp.files["/luma/sysmodules/rosalina.cxi"] == make_file()
    assert ftp.files["/luma/sysmodules/rosalina.cxi.bak"] == b"old"
    ops = [entry for entry in ftp.log if entry[0] != "store"]
    assert ops == [("delete", "/luma/sysmodules/rosalina.cxi.bak"),
                   ("rename", "/luma/sysmodules/rosalina.cxi", "/luma/sysmodules/rosalina.cxi.bak"),
                   ("rename", "/luma/sysmodules/rosalina.cxi.new", "/luma/sysmodules/rosalina.cxi")]
    assert len(ftp.files["/luma/mcp/key.bin"]) == 32


def test_ftp_flipped_byte_is_caught(build):
    ftp = FakeFtp(flip_on_store=".new")
    code, _, err = run(install.FtpTarget(ftp), build)
    assert code == 1 and "read-back" in err
    assert "/luma/sysmodules/rosalina.cxi" not in ftp.files


def test_ftp_leftover_is_named_and_dot_underscore_ignored(build):
    ftp = FakeFtp({"/luma/native.firm": b"x", "/luma/._twl.firm": b"x"})
    code, _, err = run(install.FtpTarget(ftp), build)
    assert code == 1 and "luma/native.firm" in err and "twl" not in err


def test_open_target_ftp_uses_the_factory_and_validates(monkeypatch):
    ftp = FakeFtp()
    seen = []
    target = install.open_target(None, "192.0.2.9:5000", lambda host, port: seen.append((host, port)) or ftp)
    assert isinstance(target, install.FtpTarget) and seen == [("192.0.2.9", 5000)]
    for bad in ("nohost", "192.0.2.9:x", "not-an-ip:5000"):
        with pytest.raises(install.InstallError):
            install.open_target(None, bad, lambda h, p: ftp)
    with pytest.raises(install.InstallError):
        install.open_target(None, None)
    with pytest.raises(install.InstallError):
        install.open_target("/tmp", "192.0.2.9:5000")


# ---- the command line ----------------------------------------------------------------------------------------------
def test_cli_exit_codes_and_help(card, build, capsys):
    assert cli.main(["rosalina", "install", "--sd", str(card), "--build-dir", str(build)]) == 0
    first = capsys.readouterr().out
    assert "Rosalina-MCP" in first and "key:" in first
    assert module(card).exists()
    bad = write_build(build.parent / "bad", make_file()[:-0x200])
    assert cli.main(["rosalina", "install", "--sd", str(card), "--build-dir", str(bad)]) == 1
    assert capsys.readouterr().err.startswith("3ds-mcp: rosalina install:")
    with pytest.raises(SystemExit):
        cli.main(["rosalina", "install", "--help"])
    helptext = capsys.readouterr().out
    assert "rosalina check" in helptext and "SELECT" in helptext and "toggle" in helptext
    assert re.search(r"\b1\. .*\n.*\n? *2\. .*\n.*\n *3\. ", helptext)
