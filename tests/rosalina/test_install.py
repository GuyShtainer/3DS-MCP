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

    def __init__(self, files=None, flip_on_store=None, size_error=None, nlst_errors=None):
        self.files = dict(files or {})
        self.dirs = {"/", "/luma"}
        self.flip_on_store = flip_on_store  # a name suffix whose stored copy gets one byte flipped
        self.size_error = size_error  # a reply such as "502 not implemented" for every SIZE
        self.nlst_errors = dict(nlst_errors or {})  # path -> reply for NLST of that path, though it exists
        self.log = []

    def nlst(self, path):
        path = path.rstrip("/") or "/"
        if path in self.nlst_errors:
            raise ftplib.error_perm(self.nlst_errors[path])
        if path not in self.dirs:
            raise ftplib.error_perm("550 no such folder")
        prefix = path.rstrip("/") + "/"
        names = {p[len(prefix):].split("/")[0] for p in list(self.files) + list(self.dirs) if p.startswith(prefix) and p != path}
        return [prefix + n for n in sorted(names)]

    def size(self, path):
        if self.size_error:
            raise ftplib.error_perm(self.size_error)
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


def write_build(directory, data=None, manifest_from=None, build_number=None):
    directory.mkdir(parents=True, exist_ok=True)
    data = make_file() if data is None else data
    (directory / "rosalina.cxi").write_bytes(data)
    reference = data if manifest_from is None else manifest_from
    manifest = {"sha256": hashlib.sha256(reference).hexdigest(), "size": len(reference), "size_cap": CAP}
    if build_number is not None:
        manifest["build_number"] = build_number
    (directory / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def pinned_cap(tmp_path, monkeypatch):
    """pins.env with the test files' cap (the install takes its cap from there, not from the manifest)."""
    pins = tmp_path / "pins.env"
    pins.write_text(f"LUMA_TAG=v13.4\nSIZE_CAP={CAP}\n", encoding="utf-8")
    monkeypatch.setattr(install, "PINS_FILE", pins)
    return pins


@pytest.fixture
def build(tmp_path):
    return write_build(tmp_path / "build")


@pytest.fixture
def card(tmp_path):
    root = tmp_path / "card"
    root.mkdir()
    return root


def run(target, build_dir, keep=(), drill=False, key_over_ftp=False):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        install.install(target, build_dir, keep, drill, out, key_over_ftp)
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
    config.store_rosalina_key(b"M" * 32)
    code, text, err = run(install.FolderTarget(card), build)
    assert (code, err) == (0, "") and (card / "luma" / "mcp" / "key.bin").read_bytes() == b"K" * 32
    assert config.read_rosalina_key() == b"M" * 32
    assert "KKKK" not in text and "never read" in text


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
    code, _, err = run(install.FtpTarget(ftp), build, key_over_ftp=True)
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
    ftp = FakeFtp({"/boot.firm": b"x"})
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
    (card / "luma").mkdir()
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


# ---- review fixes (M0-ASBUILT) --------------------------------------------------------------------------------------
def ftp_with_key():
    ftp = FakeFtp({"/luma/mcp/key.bin": b"K" * 32, "/boot.firm": b"x"})
    ftp.dirs.add("/luma/mcp")
    return ftp


def test_sf1_size_502_on_an_existing_key_stops_and_does_not_overwrite():
    ftp = ftp_with_key()
    ftp.size_error = "502 not implemented"
    with pytest.raises(install.TargetError):
        install.FtpTarget(ftp).write("luma/mcp/key.bin", b"N" * 32)
    assert ftp.files["/luma/mcp/key.bin"] == b"K" * 32 and ("store", "/luma/mcp/key.bin") not in ftp.log


def test_sf1_size_502_blocks_rename_onto_an_existing_name():
    ftp = FakeFtp({"/luma/a": b"1", "/luma/b": b"2"})
    ftp.size_error = "500 syntax error"
    with pytest.raises(install.TargetError):
        install.FtpTarget(ftp).rename("luma/a", "luma/b")
    assert ftp.files == {"/luma/a": b"1", "/luma/b": b"2"}


def test_sf1_nlst_550_on_a_listed_folder_stops_the_leftover_check(build):
    ftp = FakeFtp({"/luma/native.firm": b"x"}, nlst_errors={"/luma": "550 cannot list"})
    code, _, err = run(install.FtpTarget(ftp), build)
    assert code == 1 and "550" in err and "/luma/sysmodules/rosalina.cxi" not in ftp.files
    assert not any(entry[0] == "store" for entry in ftp.log)


def test_sf1_missing_folder_is_empty_other_5xx_stops():
    target = install.FtpTarget(FakeFtp())
    assert target.listdir("luma/nothing") == [] and target.size("luma/nothing/x") is None
    with pytest.raises(install.TargetError):
        install.FtpTarget(FakeFtp(nlst_errors={"/luma": "500 what"})).listdir("luma")


def test_sf1_connect_probe_refuses_a_server_without_size():
    ftp = FakeFtp({"/boot.firm": b"x"}, size_error="502 not implemented")
    with pytest.raises(install.InstallError, match="SIZE"):
        install.open_target(None, "192.0.2.9:5000", lambda h, p: ftp)


def test_sf1_connect_probe_skips_folders_and_accepts_a_working_size():
    ftp = FakeFtp({"/luma/boot.bin": b"abc"})  # root holds only the folder luma (SIZE 550); the file is inside it
    assert isinstance(install.open_target(None, "192.0.2.9:5000", lambda h, p: ftp), install.FtpTarget)


class StubFtpClient:
    """Stands in for ftplib.FTP in `_connect_ftp`: records the login, never touches a socket."""

    instances = []

    def __init__(self):
        self.calls = []
        StubFtpClient.instances.append(self)

    def connect(self, host, port, timeout=None):
        self.calls.append(("connect", host, port))

    def login(self, *credentials):
        self.calls.append(("login", *credentials))

    def voidcmd(self, command):
        self.calls.append(("cmd", command))


@pytest.fixture
def stub_ftp(monkeypatch):
    StubFtpClient.instances = []
    monkeypatch.setattr(install.ftplib, "FTP", StubFtpClient)
    return StubFtpClient


def logins():
    return [call[1:] for call in StubFtpClient.instances[-1].calls if call[0] == "login"]


def test_sf3_login_from_env(stub_ftp, monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "guy")
    monkeypatch.setenv("THREEDS_MCP_FTP_PASS", "s3cret")
    install._connect_ftp("192.0.2.9", 5000)
    assert logins() == [("guy", "s3cret")]


def test_sf3_login_from_console_toml_when_env_is_unset(stub_ftp):
    path = config.console_toml_path()
    path.write_text('host = "192.0.2.9"\n[ftp]\nuser = "tomluser"\npassword = "tomlpass"\n', encoding="utf-8")
    install._connect_ftp("192.0.2.9", 5000)
    assert logins() == [("tomluser", "tomlpass")]


def test_sf3_env_wins_over_console_toml(stub_ftp, monkeypatch):
    config.console_toml_path().write_text('[ftp]\nuser = "t"\npassword = "t"\n', encoding="utf-8")
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "e")
    monkeypatch.setenv("THREEDS_MCP_FTP_PASS", "e")
    install._connect_ftp("192.0.2.9", 5000)
    assert logins() == [("e", "e")]


def test_sf3_no_login_configured_stays_anonymous(stub_ftp):
    install._connect_ftp("192.0.2.9", 5000)
    assert logins() == [()]


def test_sf3_half_a_login_is_an_error_that_names_no_secret(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "guy")
    with pytest.raises(install.InstallError) as caught:
        install.open_target(None, "192.0.2.9:5000", install._connect_ftp)
    assert "THREEDS_MCP_FTP_PASS" in str(caught.value) and "guy" not in str(caught.value).replace("THREEDS_MCP_FTP_USER", "")


def test_sf3_530_says_ftpd_refused_the_login_and_prints_no_login(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "guyuser")
    monkeypatch.setenv("THREEDS_MCP_FTP_PASS", "hunter2")

    def refuse(host, port):
        raise ftplib.error_perm("530 Login incorrect")

    with pytest.raises(install.InstallError) as caught:
        install.open_target(None, "192.0.2.9:5000", refuse)
    text = str(caught.value)
    assert "ftpd refused the login" in text and "guyuser" not in text and "hunter2" not in text


def test_t3_430_says_ftpd_refused_the_login_and_prints_no_login(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_FTP_USER", "guyuser")
    monkeypatch.setenv("THREEDS_MCP_FTP_PASS", "hunter2")

    def refuse(host, port):
        raise ftplib.error_temp("430 Invalid username or password")

    with pytest.raises(install.InstallError) as caught:
        install.open_target(None, "192.0.2.9:5000", refuse)
    text = str(caught.value)
    assert "ftpd refused the login" in text and "guyuser" not in text and "hunter2" not in text


def key_on_card(ftp):
    return ftp.files.get("/luma/mcp/key.bin")


def test_sf4_ftp_install_writes_no_key_without_the_flag(build):
    ftp = FakeFtp()
    code, out, err = run(install.FtpTarget(ftp), build)
    assert (code, err) == (0, "")
    assert key_on_card(ftp) is None and "/luma/mcp" not in ftp.dirs and config.read_rosalina_key() is None
    assert "key: not written" in out and "--sd" in out and "--key-over-ftp" in out
    assert ftp.files["/luma/sysmodules/rosalina.cxi"] == make_file()


def test_sf4_flag_writes_the_key_over_ftp(build):
    ftp = FakeFtp()
    code, _, err = run(install.FtpTarget(ftp), build, key_over_ftp=True)
    assert (code, err) == (0, "") and len(key_on_card(ftp)) == 32 and config.read_rosalina_key() == key_on_card(ftp)


def test_sf4_flag_needs_ftp_and_help_says_clear(card, build, capsys):
    (card / "luma").mkdir()
    assert cli.main(["rosalina", "install", "--sd", str(card), "--key-over-ftp", "--build-dir", str(build)]) == 1
    assert "--key-over-ftp" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["rosalina", "install", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--key-over-ftp" in text and "IN CLEAR over the Wi-Fi" in text


def test_sf5_folder_write_does_a_full_fsync(card, monkeypatch):
    calls = []

    class FakeFcntl:
        F_FULLFSYNC = 51

        @staticmethod
        def fcntl(fd, command, *rest):
            calls.append((fd, command))

    monkeypatch.setattr(install, "fcntl", FakeFcntl)
    install.FolderTarget(card).write("a.bin", b"data")
    assert len(calls) == 1 and calls[0][1] == 51


def test_sf5_next_steps_say_eject_reinsert_and_check_sd():
    text = " ".join(install.NEXT_STEPS.split())
    assert "eject the card" in text and "put it back in the Mac" in text and "rosalina check --sd" in text
    assert "MANIFEST.json" in text


def test_sf6_a_bad_mac_key_stops_before_the_card_is_touched(card, build):
    config.rosalina_key_path().write_bytes(b"short")
    code, _, err = run(install.FolderTarget(card), build)
    assert code == 1 and "key is unusable" in err and list(card.iterdir()) == []


def test_sf6_unreadable_mac_key_is_a_clear_error_not_a_traceback(card, build):
    path = config.rosalina_key_path()
    path.write_bytes(b"K" * 32)
    path.chmod(0)
    try:
        code, _, err = run(install.FolderTarget(card), build)
    finally:
        path.chmod(0o600)
    assert code == 1 and "PermissionError" in err and list(card.iterdir()) == []


def test_sf6_running_the_same_build_again_keeps_the_previous_build_in_bak(card, build):
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card).write_bytes(b"old build")
    assert run(install.FolderTarget(card), build)[0] == 0
    assert module(card, ".bak").read_bytes() == b"old build"
    code, out, err = run(install.FolderTarget(card), build)
    assert (code, err) == (0, "") and "already is this build" in out
    assert module(card, ".bak").read_bytes() == b"old build"  # the identical build was not rotated into .bak
    assert module(card).read_bytes() == make_file() and not module(card, ".new").exists()


def test_sf6_rerun_removes_a_stale_new_and_keeps_bak(card, build):
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card).write_bytes(make_file())
    module(card, ".bak").write_bytes(b"old build")
    module(card, ".new").write_bytes(b"junk")
    assert run(install.FolderTarget(card), build)[0] == 0
    assert not module(card, ".new").exists() and module(card, ".bak").read_bytes() == b"old build"


def test_sf7_card_key_and_no_mac_key_is_exit_1_with_the_reason(card, build):
    (card / "luma" / "mcp").mkdir(parents=True)
    (card / "luma" / "mcp" / "key.bin").write_bytes(b"K" * 32)
    code, _, err = run(install.FolderTarget(card), build)
    assert code == 1 and "Mac holds no key" in err and "cannot connect" in err
    assert (card / "luma" / "mcp" / "key.bin").read_bytes() == b"K" * 32 and config.read_rosalina_key() is None


def test_sf7_failed_store_and_failed_delete_keeps_both_causes(card, build, monkeypatch):
    class StuckDelete(install.FolderTarget):
        def delete(self, path):
            if path.endswith("key.bin"):
                raise install.TargetError("stuck")
            super().delete(path)

    def refuse(key):
        raise config.ConfigError("store refused")

    monkeypatch.setattr(config, "store_rosalina_key", refuse)
    code, _, err = run(StuckDelete(card), build)
    assert code == 1 and "ConfigError" in err and "stuck" in err and "delete luma/mcp/key.bin by hand" in err


def test_sf8_manifest_cap_that_differs_from_pins_is_refused(card, tmp_path):
    directory = write_build(tmp_path / "big")
    manifest = json.loads((directory / "MANIFEST.json").read_text())
    manifest["size_cap"] = 99999999
    (directory / "MANIFEST.json").write_text(json.dumps(manifest))
    code, _, err = run(install.FolderTarget(card), directory)
    assert code == 1 and "SIZE_CAP" in err and "99999999" in err and list(card.iterdir()) == []


def test_sf8_file_over_the_pinned_cap_is_refused_even_with_a_matching_manifest(card, tmp_path, pinned_cap):
    pinned_cap.write_text(f"SIZE_CAP={CAP - 0x200}\n", encoding="utf-8")
    directory = write_build(tmp_path / "over")
    manifest = json.loads((directory / "MANIFEST.json").read_text())
    manifest["size_cap"] = CAP - 0x200
    (directory / "MANIFEST.json").write_text(json.dumps(manifest))
    code, _, err = run(install.FolderTarget(card), directory)
    assert code == 1 and "size" in err and list(card.iterdir()) == []


@pytest.mark.parametrize("content", ["[]", "3", '{"size": true, "size_cap": 1, "sha256": "x"}', '{"size": 5, "size_cap": 0, "sha256": "' + "a" * 64 + '"}'])
def test_note_bad_manifest_is_one_clear_error(card, build, content):
    (build / "MANIFEST.json").write_text(content)
    code, _, err = run(install.FolderTarget(card), build)
    assert code == 1 and "MANIFEST.json" in err and list(card.iterdir()) == []


def test_note_mac_key_copy_is_read_back_after_storing(monkeypatch):
    real_replace = config.os.replace

    def corrupt(src, dst):
        real_replace(src, dst)
        config.Path(dst).write_bytes(b"X" * 32)

    monkeypatch.setattr(config.os, "replace", corrupt)
    with pytest.raises(config.ConfigError, match="read back"):
        config.store_rosalina_key(b"A" * 32)
    assert config.read_rosalina_key() is None


def test_sf11_a_cut_swap_says_state_unknown_and_lists_the_three_names(card, build):
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card).write_bytes(b"old build")
    code, _, err = run(Cut(card, cut_at_rename=2), build)
    assert code == 1 and "power cut" in err and "state unknown: run `3ds-mcp rosalina check" in err
    assert "rosalina.cxi: absent" in err and "rosalina.cxi.new: " in err and "rosalina.cxi.bak: 9 bytes" in err


def test_sf11_ftp_drop_after_rename_reports_on_a_new_connection(build):
    class Drops(FakeFtp):
        def rename(self, source, destination):
            super().rename(source, destination)
            if destination.endswith(".bak"):
                raise EOFError  # the reply was lost; the rename happened

    ftp = Drops({"/luma/sysmodules/rosalina.cxi": b"old"})
    ftp.dirs.add("/luma/sysmodules")
    second = FakeFtp()
    second.files, second.dirs = ftp.files, ftp.dirs
    reopened = []
    target = install.FtpTarget(ftp, lambda: reopened.append(1) or second)
    code, _, err = run(target, build)
    assert code == 1 and "EOFError" in err and "state unknown" in err and reopened == [1]
    assert "rosalina.cxi: absent" in err and "rosalina.cxi.bak: 3 bytes" in err


def test_sf13_sd_needs_an_existing_luma_folder(tmp_path):
    wrong = tmp_path / "Backup"
    wrong.mkdir()
    with pytest.raises(install.InstallError, match="/luma"):
        install.open_target(str(wrong), None)
    assert list(wrong.iterdir()) == []
    (wrong / "luma").mkdir()
    assert isinstance(install.open_target(str(wrong), None), install.FolderTarget)


def test_sf13_ftp_needs_an_existing_luma_folder():
    ftp = FakeFtp({"/boot.firm": b"x"})
    ftp.dirs.discard("/luma")
    with pytest.raises(install.InstallError, match="/luma"):
        install.open_target(None, "192.0.2.9:5000", lambda h, p: ftp)


# ---- AU4a2: the install refuses while a module update on the card is not finished (P11)
from tests.rosalina.test_trialcard import NEW as TRIAL_NEW, OLD as TRIAL_OLD, STUCK as TRIAL_STUCK, make_record  # noqa: E402

REFUSED_TEXT = "a module update on this card is not finished; nothing was changed"
TRIAL_REC = "3ds-mcp/link/update-trial"


def _trial_files(card, files, record=None, tmp_record=None):
    for name, data in files.items():
        module(card, name).parent.mkdir(parents=True, exist_ok=True)
        module(card, name).write_bytes(data)
    (card / "3ds-mcp" / "link").mkdir(parents=True)
    if record is not None:
        (card / TRIAL_REC).write_bytes(record)
    if tmp_record is not None:
        (card / (TRIAL_REC + ".tmp")).write_bytes(tmp_record)


def _everything(card):
    return {str(p.relative_to(card)): p.read_bytes() for p in card.rglob("*") if p.is_file()}


TRIAL_CARDS = {
    "record": dict(files={"": TRIAL_NEW, ".bak": TRIAL_OLD}, record=make_record(TRIAL_STUCK)),
    "only the tmp": dict(files={".bak": TRIAL_OLD}, tmp_record=make_record(TRIAL_STUCK)),
    "bad and new, no module": dict(files={".bad": b"bad", ".new": TRIAL_OLD}),
}


@pytest.mark.parametrize("case", TRIAL_CARDS)
def test_e3_the_install_over_sd_refuses_and_changes_nothing(card, build, case):
    spec = TRIAL_CARDS[case]
    _trial_files(card, spec["files"], spec.get("record"), spec.get("tmp_record"))
    before = _everything(card)
    code, out, err = run(install.FolderTarget(card), build)
    assert code == 1 and REFUSED_TEXT in err and "3ds-mcp rosalina check" in err and "do not run the install before that" in err
    assert "installed:" not in out and _everything(card) == before


def test_e3_the_install_over_ftp_refuses_with_the_record_and_changes_nothing(build):
    ftp = FakeFtp({"/" + TRIAL_REC: make_record(TRIAL_STUCK), "/luma/sysmodules/rosalina.cxi.bak": TRIAL_OLD})
    ftp.dirs.update({"/luma/sysmodules", "/3ds-mcp", "/3ds-mcp/link"})
    before = dict(ftp.files)
    code, _, err = run(install.FtpTarget(ftp), build)
    assert code == 1 and REFUSED_TEXT in err
    assert ftp.files == before and ftp.log == []


def test_e3_a_card_that_cannot_be_asked_is_refused_not_installed_onto(card, build):
    class Mute(install.FolderTarget):
        def size(self, path):
            if path == TRIAL_REC:
                raise install.TargetError("cannot stat: I/O error")
            return super().size(path)

    code, _, err = run(Mute(card), build)
    assert code == 1 and REFUSED_TEXT in err and "I/O error" in err and not list(card.rglob("*.cxi*"))


def test_e3_the_new_key_install_is_refused_too_before_anything_is_asked(card, build):
    from tests.rosalina.test_install_newkey import run_new

    _trial_files(card, {".bak": TRIAL_OLD}, make_record(TRIAL_STUCK))
    before = _everything(card)
    code, _, err = run_new(install.FolderTarget(card), build, new_key=True)
    assert code == 1 and REFUSED_TEXT in err and _everything(card) == before


def test_e3_the_state_unknown_text_never_says_install_again_while_a_record_is_there(card, build):
    cause = install.TargetError("power cut")
    _trial_files(card, {".bak": TRIAL_OLD}, make_record(TRIAL_STUCK))
    text = str(install.state_unknown(install.FolderTarget(card), cause))
    assert "then the install again" not in text and "never the install while the update record is there" in text
    other = card.parent / "plain"
    (other / "luma" / "sysmodules").mkdir(parents=True)
    assert "then the install again" in str(install.state_unknown(install.FolderTarget(other), cause))
