"""``3ds-mcp policy check`` and ``policy doctor`` (brief UN-U1c-1; UNATTENDED-PLAN 6.1 row P8).

Every id, path and address here is made up; addresses are built at run time.
"""

import functools
import hashlib
import io
import json
import shlex
import stat
import subprocess
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import BUILD_ID, elf
from tests.test_c10_scan import git_ok
from tests.test_unattended_policy import FIXTURE, TITLE_ID, TODAY, WIRELESS_ROWS, FakeFs, edit
from threeds_mcp import cli, config, consoles, testapp
from threeds_mcp.rosalina.ledger import BuildRow, LedgerStore
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended import policycmd

NAND_WORD, SAVE_ID_WORD = 0x1234567D, 0x086700C4


def address(last: int) -> str:
    return ".".join(str(part) for part in (192, 0, 2, last))


def mac(last: str = "01") -> str:
    return ":".join(["02", "00", "00", "00", "00", last])


@pytest.fixture(autouse=True)
def two_consoles(monkeypatch):
    monkeypatch.setattr(consoles, "enabled_ids", lambda: ["n1", "o3"])
    monkeypatch.setattr(consoles, "host_of", {"n1": address(10), "o3": address(11)}.get)


def app_repo(folder: Path, image: bytes | None) -> Path:
    """A project folder; ``image`` None leaves it without a build record."""
    folder.mkdir()
    if image is None:
        return folder
    (folder / "app.elf").write_bytes(image)
    record = {"commit": "a" * 40, "dirty": False, "build_id": BUILD_ID, "sha256": "0" * 64, "elf": "app.elf"}
    (folder / "build-record.json").write_text(json.dumps(record))
    return folder


def registry(title_id: str = TITLE_ID.lower(), **repos: Path) -> SimpleNamespace:
    """Accepted manifests by name (``fake_app`` stands for the app ``fake-app``)."""
    table = {name.replace("_", "-"): SimpleNamespace(repo=str(repo), title_id=title_id) for name, repo in repos.items()}
    return SimpleNamespace(get=table.get)


def run_check(tmp_path: Path, text: str, *, reader=lambda host: mac(), apps: SimpleNamespace | None = None):
    draft = tmp_path / "draft.toml"
    draft.write_text(text)
    out = io.StringIO()
    code = policycmd.check(draft, today=TODAY, out=out, reader=reader, registry=apps or registry(), git=git_ok)
    return code, out.getvalue()


def state_files() -> list[Path]:
    return sorted(path for path in config.state_dir().resolve().rglob("*") if path.is_file())


def copy_path() -> Path:
    return config.state_dir().resolve() / policycmd.COPY_NAME


# ----------------------------------------------------------------------------------------------------------- check
def test_p8_a_good_draft_prints_each_find_and_writes_one_copy(tmp_path):
    """Red when the unnamed find is left out, or the copy goes anywhere but the state folder."""
    repo = app_repo(tmp_path / "repo", elf(services=("cfg:s", "am:u")))
    code, out = run_check(tmp_path, FIXTURE, apps=registry(fake_app=repo))
    assert code == 0, out
    assert state_files() == [copy_path()] and stat.S_IMODE(copy_path().stat().st_mode) == 0o600
    assert "  service cfg:s: named in scan_ok\n" in out
    assert "  service am:u: **stops every install**\n" in out
    assert 'scan_ok = ["service am:u", "service cfg:s"]\n' in out
    assert f"repo: {repo}" in out and policycmd._NO_COMMAND in out and "2027-03-01" in out
    data = copy_path().read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    assert f"SHA-256: {digest}\n" in out
    pol.check_gateway(pol.parse_policy(data.decode(), today=TODAY), mac())
    first, second = out.splitlines()[-2:]
    assert shlex.split(first)[-1] == str(pol.POLICY_PATH.parent)
    words = shlex.split(second)
    assert words[:3] == ["sudo", "/bin/sh", "-c"] and words[-3:] == [str(copy_path()), str(pol.POLICY_PATH.parent), digest]
    assert mac() not in out and address(10) not in out


@pytest.mark.parametrize("text", [FIXTURE.replace("enabled = true", "enabled = true\nsurprise = 1"), "x" * (64 * 1024 + 1)],
                         ids=["unknown-key", "too-big"])
def test_p8b_a_bad_draft_writes_nothing(tmp_path, text):
    """Red when the copy is written before the draft is judged."""
    code, out = run_check(tmp_path, text)
    assert code == 1 and out.startswith("refused") and state_files() == [] and "sudo" not in out


def test_a_save_id_and_a_nand_find_are_never_put_in_the_line(tmp_path):
    """Red when every find goes into the line to paste."""
    repo = app_repo(tmp_path / "repo", elf(services=("am:u",), words=(NAND_WORD, SAVE_ID_WORD)))
    code, out = run_check(tmp_path, FIXTURE, apps=registry(fake_app=repo))
    assert code == 0, out
    refused = [line for line in out.splitlines() if line.endswith(": cannot be allowed")]
    assert sorted(line.split()[0] for line in refused) == ["nand", "secure_value"]
    pasted = next(line for line in out.splitlines() if "scan_ok = " in line)
    assert pasted.endswith('scan_ok = ["service am:u"]')


def test_an_app_without_a_record_does_not_end_the_scan(tmp_path):
    """Red when the first ``Untracked`` ends the command."""
    second = '[titles."other-app"]\ntitle_ids = ["000400000F3DE701"]\nsave_folder = ""\nscan_ok = []\n[tools]'
    apps = registry(fake_app=app_repo(tmp_path / "bare", None), other_app=app_repo(tmp_path / "built", elf(services=("am:u",))))
    code, out = run_check(tmp_path, edit("[tools]", second), apps=apps)
    assert code == 0, out
    assert "no readable build-record.json" in out and "commit, build, install" in out
    assert "service am:u: **stops every install**" in out


@pytest.mark.parametrize("wrong", [{"build_id": "another-build"}, {"elf_sha256": "0" * 64}], ids=["build-id", "elf-sha"])
def test_a_stale_elf_gives_no_finds_and_no_line(tmp_path, wrong):
    """Red when the ELF is scanned without being compared with the record."""
    repo = app_repo(tmp_path / "repo", elf(services=("am:u",)))
    record = json.loads((repo / "build-record.json").read_text())
    (repo / "build-record.json").write_text(json.dumps(record | wrong))
    code, out = run_check(tmp_path, FIXTURE, apps=registry(fake_app=repo))
    assert code == 0 and policycmd._STALE_ELF in out
    assert "am:u" not in out and "scan_ok = " not in out and "not found now" not in out


def test_a_named_find_that_is_not_there_is_said_and_left_out_of_the_line(tmp_path):
    """Red when the draft's scan_ok is carried into the line, or the missing name is not said."""
    repo = app_repo(tmp_path / "repo", elf(services=("cfg:s",)))
    code, out = run_check(tmp_path, FIXTURE, apps=registry(fake_app=repo))
    assert code == 0 and "  service ptm:sysm: named, not found now\n" in out
    assert 'scan_ok = ["service cfg:s"]\n' in out and "service cfg:s: named, not found" not in out


def test_the_test_app_without_a_repo_line_is_scanned_at_the_checkout(tmp_path, monkeypatch):
    """UN-FC2 R6. Red when ``_app_lines`` reads ``manifest.repo``: the test app is then "not scanned"."""
    repo = app_repo(tmp_path / "repo", elf(services=("cfg:s",)))
    monkeypatch.setattr(policycmd, "source_folder", functools.partial(testapp.source_folder, checkout=lambda: repo))
    manifest = SimpleNamespace(repo="", title_id=testapp.TEST_APP_TITLE_ID)
    code, out = run_check(tmp_path, FIXTURE, apps=SimpleNamespace(get={"fake-app": manifest}.get))
    assert code == 0, out
    assert f"repo: {repo}" in out and "  service cfg:s: named in scan_ok\n" in out
    assert 'scan_ok = ["service cfg:s"]\n' in out and "not scanned" not in out


def test_each_scanned_app_says_the_cia_list_is_not_known(tmp_path):
    """Red when the line is not printed, or printed for an app that was not scanned."""
    apps = registry(fake_app=app_repo(tmp_path / "repo", elf()))
    assert run_check(tmp_path, FIXTURE, apps=apps)[1].count(policycmd._CIA_NOT_HERE) == 1
    assert policycmd._CIA_NOT_HERE not in run_check(tmp_path, FIXTURE, apps=registry(fake_app=app_repo(tmp_path / "bare", None)))[1]


def test_a_title_id_the_draft_does_not_list_is_said_without_any_id(tmp_path):
    """Red when the manifest's id is not compared (or compared as written), or an id is printed."""
    repo = app_repo(tmp_path / "repo", elf())
    said = "installs will be refused"
    assert said not in run_check(tmp_path, FIXTURE, apps=registry(fake_app=repo))[1]  # lower case in the manifest
    other = "000400000F3DE701"
    code, out = run_check(tmp_path, FIXTURE, apps=registry(other, fake_app=repo))
    assert code == 0 and said in out and "fake-app: the manifest's title id" in out
    assert other not in out.upper() and TITLE_ID not in out.upper()


def test_an_app_with_no_accepted_manifest_is_said_so_with_the_real_registry(tmp_path):
    """Red when a missing manifest raises, or the default registry cannot be built."""
    draft = tmp_path / "draft.toml"
    draft.write_text(FIXTURE)
    out = io.StringIO()
    assert policycmd.check(draft, today=TODAY, out=out, reader=lambda host: mac()) == 0
    assert "App fake-app: no accepted manifest; not scanned" in out.getvalue()


def test_each_other_listed_console_says_what_it_misses(tmp_path):
    """Red when only the first console's manifests are looked at, or a console that is not set up is passed over."""
    code, out = run_check(tmp_path, edit('consoles = "every-paired"', 'consoles = ["n1", "o3", "n2"]'), apps=registry(fake_app=tmp_path / "none"))
    assert code == 0 and "App fake-app: manifest accepted" in out
    assert "Console o3: no accepted manifest for fake-app" in out and "Console n2: not set up on this Mac yet" in out
    assert "Console n1:" not in out


def unreadable(host: str) -> str:
    raise pol.PolicyError("gateway_unreadable", "cannot read the home router; is a VPN on?")


@pytest.mark.parametrize("reader", [unreadable, {address(10): mac("01"), address(11): mac("02")}.get], ids=["none", "two"])
def test_no_router_or_two_routers_writes_nothing(tmp_path, reader):
    """Red when the first answer is taken."""
    code, out = run_check(tmp_path, FIXTURE, reader=reader)
    assert code == 1 and "gateway_unreadable" in out and "is a VPN on?" in out and state_files() == []
    for private in (mac("01"), mac("02"), address(10), address(11)):
        assert private not in out


def test_no_paired_console_is_said(tmp_path, monkeypatch):
    """Red when an empty set of routers counts as agreement."""
    monkeypatch.setattr(consoles, "host_of", lambda console_id: None)
    code, out = run_check(tmp_path, FIXTURE)
    assert code == 1 and "pair a console first" in out and state_files() == []


def test_a_state_folder_with_a_quote_is_refused(tmp_path, monkeypatch):
    """Red when the path is put between quotes as it is."""
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(tmp_path / "it's"))
    code, out = run_check(tmp_path, FIXTURE)
    assert code == 1 and "sudo" not in out and not (tmp_path / "it's").exists()


# ----------------------------------------------------------------------------------------------- the install line
def test_the_second_line_installs_only_what_root_copied_and_hashed(tmp_path):
    """Red when the hash is taken from the source: the raced case then installs the changed text."""
    source = tmp_path / "Application Support" / "copy.toml"
    folder = tmp_path / "Root Folder"
    source.parent.mkdir()
    folder.mkdir()
    source.write_bytes(b"checked\n")
    target = folder / pol.POLICY_PATH.name
    words = shlex.split(policycmd.install_lines(source, hashlib.sha256(b"checked\n").hexdigest())[1])
    script = words[3].replace("/usr/sbin/chown root:wheel", ":")  # this user cannot give a file to root

    def run(text: str) -> subprocess.CompletedProcess:
        command = ["/bin/sh", "-c", text, words[4], words[5], str(folder), words[7]]
        return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, encoding="utf-8", timeout=30)

    done = run(script)
    assert (done.returncode, done.stdout.strip()) == (0, "installed")
    assert target.read_bytes() == b"checked\n" and stat.S_IMODE(target.stat().st_mode) == 0o644
    assert list(folder.iterdir()) == [target]

    assert script.count("/bin/cp") == 1
    raced = 'swap() { echo changed > "$1"; /bin/cp "$1" "$2"; }; ' + script.replace("/bin/cp", "swap")
    for text in (raced, script):  # changed between the copy and the check, then changed before the line is run
        done = run(text)
        assert (done.returncode, done.stdout.strip()) == (1, "not installed")
        assert target.read_bytes() == b"checked\n" and list(folder.iterdir()) == [target]


# ---------------------------------------------------------------------------------------------------------- doctor
def installed(text: str = FIXTURE) -> str:
    return pol.record_gateway(text, mac(), "ab" * 16)


def run_doctor(fs, today: date = TODAY) -> tuple[int, str]:
    out = io.StringIO()
    return policycmd.doctor(today=today, out=out, fs=fs), out.getvalue()


def test_doctor_warns_near_the_end_and_without_a_phone_command():
    """Red when a warning fails the command, or is not printed."""
    code, out = run_doctor(FakeFs(installed()), today=date(2027, 3, 1) - timedelta(days=2))
    assert code == 0, out
    assert "installed policy: ok\n" in out and "Apps: 1 app\n" in out
    assert "days left: warning: 2 days left" in out and f"phone command: warning: {policycmd._NO_COMMAND}" in out


def test_doctor_refuses_an_absent_file_and_never_reads_the_draft():
    """Red when doctor reads the copy in the state folder."""

    class Absent(FakeFs):
        def lstat(self, path):
            raise FileNotFoundError

    (config.state_dir() / policycmd.COPY_NAME).write_text(installed())
    fs = Absent(installed())
    code, out = run_doctor(fs)
    assert code == 1 and "refused (absent)" in out and fs.read == [] and "Runs until" not in out


def test_doctor_names_rows_passed_on_another_build():
    """Red when the running build is not compared, or an unknown build counts as the same."""
    rows = "".join(f'"{row}" = {{ date = 2027-01-10, build = 5004 }}\n' for row in WIRELESS_ROWS)
    text = edit('"W-H1" = { date = 2027-01-10, build = 5004 }\n', rows, edit("wireless_off = false", "wireless_off = true"))
    fs = FakeFs(installed(text))
    assert "proof rows on n1: not checked" in run_doctor(fs)[1]
    store = LedgerStore(config.console_state_dir("n1"))
    store.add_running(BuildRow(5005, "a" * 64, "b" * 64, "full", 1.0))
    code, out = run_doctor(fs)
    assert code == 0 and "proof rows on n1: warning: W-H1, W-H2, W-H6, W-H6b passed on another build than 5005" in out


def test_the_cli_reaches_both_commands(monkeypatch):
    """Red when the parser or the branch is missing."""
    seen = []
    monkeypatch.setattr(policycmd, "check", lambda path, **kwargs: seen.append(path) or 3)
    monkeypatch.setattr(policycmd, "doctor", lambda **kwargs: 4)
    assert cli.main(["policy", "check", "draft.toml"]) == 3 and seen == [Path("draft.toml")]
    assert cli.main(["policy", "doctor"]) == 4
