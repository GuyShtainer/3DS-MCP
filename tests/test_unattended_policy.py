"""The unattended policy file (brief UN-U0a; UNATTENDED-PLAN 6.1 rows P1 to P7 and P9).

Each test names the change that must turn it red. Every id, path and address here is made up; addresses are built at
run time so no address-shaped text is in the file.
"""

import ast
import stat
import subprocess
import sys
import time as time_module
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.unattended import policy as pol

TODAY = date(2027, 1, 15)
TITLE_ID = "000400000F3DE7E0"
FIXTURE = """\
enabled = true
expires = 2027-03-01
consoles = "every-paired"            # or a list: ["n1", "o3"]
projects = ["/tmp/fake-project"]
notify_command = []                  # or ["/abs/program", "arg"]
[titles."fake-app"]
title_ids = ["000400000F3DE7E0"]
save_folder = "sdmc:/3ds/fake-app"   # "" for none
scan_ok = ["service cfg:s", "service ptm:sysm"]   # what the safety scan may find in this app; [] = nothing
[tools]                              # ten switches, all bool
input = true
screens = true
files_own = true
install_own = true
sound = true
stereo = true
debugger_own = false
wireless_off = false
room_mic = false
stimuli = false
[quiet_hours]
start = "23:00"
end = "08:00"
[network]
private_only = true
gateway_salt = ""                    # filled by record_gateway: 32 hex
gateway_hash = ""                    # 64 hex
[latch]
mode = "recover"                     # or "human"
max_recoveries_per_day = 6
reboot_open_app = false
[proofs]
consoles = ["n1"]                    # may be empty
[proofs.rows]                        # may be empty; row id = the date it passed and the module build it passed on
"W-H1" = { date = 2027-01-10, build = 5004 }
"""
WIRELESS_ROWS = ("W-H1", "W-H2", "W-H6", "W-H6b")


def edit(old: str, new: str, text: str = FIXTURE) -> str:
    """``text`` with one piece replaced; fails when the piece is not there once."""
    assert text.count(old) == 1, old
    return text.replace(old, new)


def parse(text: str = FIXTURE, today: date = TODAY) -> pol.Policy:
    return pol.parse_policy(text, today=today, draft=True)


def refused(call, *args, **kwargs) -> pol.PolicyError:
    with pytest.raises(pol.PolicyError) as caught:
        call(*args, **kwargs)
    return caught.value


def with_wireless(rows=WIRELESS_ROWS, switch: str = "true") -> str:
    """The fixture with ``wireless_off`` set and these rows, all passed on build 5004."""
    lines = "".join(f'"{row}" = {{ date = 2027-01-10, build = 5004 }}\n' for row in rows)
    text = edit('"W-H1" = { date = 2027-01-10, build = 5004 }\n', lines)
    return edit("wireless_off = false", f"wireless_off = {switch}", text)


# --- P2: strict keys
@pytest.mark.parametrize(("text", "code"), [
    (edit('projects = ["/tmp/fake-project"]\n', ""), "missing_key"),
    (edit("stimuli = false\n", "stimuli = false\nextra = false\n"), "unknown_key"),
    (edit("enabled = true", 'enabled = "yes"'), "bad_value"),
], ids=["missing", "unknown", "wrong-type"])
def test_p2_strict_keys(text, code):
    """Red when a missing key defaults."""
    assert refused(parse, text).code == code


def test_the_fixture_loads_and_ids_are_stored_upper_case():
    """No red proof: the plain load."""
    policy = parse(edit(TITLE_ID, TITLE_ID.lower()))
    assert policy.titles["fake-app"].title_ids == (TITLE_ID,)
    assert refused(pol.parse_policy, FIXTURE, today=TODAY).code == "bad_value"  # empty router lines need draft
    assert refused(parse, edit("enabled = true", "enabled = false")).code == "disabled"


# --- P6 and the build row
def test_p6_a_switch_without_every_row_is_refused_by_name():
    """Red when the table of required rows is skipped."""
    error = refused(parse, with_wireless(WIRELESS_ROWS[:3]))
    assert error.code == "proof_missing" and "W-H6b" in str(error)


def test_p6_the_rows_count_only_for_the_listed_consoles():
    """Red when the table of required rows is skipped."""
    policy = parse(with_wireless())
    assert pol.allows(policy, "n1", "wireless_off") and not pol.allows(policy, "o3", "wireless_off")
    assert pol.allows(policy, "o3", "input") and not pol.allows(policy, "n1", "debugger_own")


@pytest.mark.parametrize("text", [
    edit('"W-H1" =', '"W-H9" ='),
    edit("build = 5004", "build = 0"),
], ids=["unknown-row", "build-zero"])
def test_p6_bad_rows(text):
    """Red when the build is not read."""
    assert refused(parse, text).code == "bad_value"


def test_build_an_older_proof_informs_and_never_refuses():
    """Red when ``allows`` compares the build, or rows of a switched-off switch are listed."""
    policy = parse(with_wireless())
    for running, listed in ((5004, []), (5010, list(WIRELESS_ROWS))):
        assert pol.allows(policy, "n1", "wireless_off")
        assert pol.proofs_on_other_build(policy, running) == listed
    assert pol.proofs_on_other_build(parse(with_wireless(switch="false")), 5010) == []


# --- P9: scan finds
@pytest.mark.parametrize(("finds", "code"), [
    (None, None),
    ("[]", None),
    ('["nand x"]', "bad_value"),
    ('["secure_value x"]', "bad_value"),
], ids=["fixture", "empty", "nand", "secure_value"])
def test_p9_only_service_and_system_call_finds_can_be_allowed(finds, code):
    """Red when the form check of ``scan_ok`` goes."""
    text = FIXTURE if finds is None else edit('["service cfg:s", "service ptm:sysm"]', finds)
    if code is None:
        parse(text)
    else:
        assert refused(parse, text).code == code


# --- latch mode
def test_latch_recover_loads_now(monkeypatch):
    """Red when the constant starts False."""
    assert parse().latch.mode == "recover"
    assert refused(parse, edit('mode = "recover"', 'mode = "auto"')).code == "bad_value"
    monkeypatch.setattr(pol, "RECOVER_ALLOWED", False)
    assert refused(parse).code == "recover_not_signed"


# --- P7: consoles
def test_p7_every_paired_covers_a_console_added_later():
    """Red when the ids are stored at load."""
    policy = parse()
    assert pol.covers(policy, "n1", ("n1",)) and not pol.covers(policy, "o3", ("n1",))
    assert pol.covers(policy, "o3", ("n1", "o3"))
    listed = parse(edit('consoles = "every-paired"', 'consoles = ["n1"]'))
    assert pol.covers(listed, "n1", ("n1", "o3")) and not pol.covers(listed, "o3", ("n1", "o3"))
    assert not pol.covers(listed, "n1", ("o3",)) and not pol.covers(policy, "x9", ("n1", "o3"))


# --- the installed file: a fake owner and mode for the file and each folder above it
SALT = "ab" * 16


def mac(last: str = "01") -> str:
    return ":".join(["02", "1b", "00", "0c", "0d", last])


def installed_text(text: str = FIXTURE) -> str:
    """``text`` with the two router lines filled, as an installed file has them."""
    digest = pol.gateway_hash(SALT, mac())
    return edit('gateway_salt = ""', f'gateway_salt = "{SALT}"',
                edit('gateway_hash = ""', f'gateway_hash = "{digest}"', text))


class FakeFs:
    """Every path is root's and safe unless ``changes`` gives it another (uid, mode)."""

    def __init__(self, text: str, changes: dict | None = None) -> None:
        self.text, self.changes, self.read = text, changes or {}, []

    def lstat(self, path):
        default = (0, stat.S_IFREG | 0o644) if path == pol.POLICY_PATH else (0, stat.S_IFDIR | 0o755)
        uid, mode = self.changes.get(path, default)
        return SimpleNamespace(st_uid=uid, st_mode=mode)

    def read_bytes(self, path):
        self.read.append(path)
        return self.text.encode()


class Written(FakeFs):
    """The policy file as last written ``ahead_s`` seconds after now: the clock is that far behind it."""

    def __init__(self, ahead_s):
        super().__init__(installed_text())
        self.ahead_s = ahead_s

    def lstat(self, path):
        found = super().lstat(path)
        found.st_mtime = time_module.time() + self.ahead_s
        return found


MIDDLE = pol.POLICY_PATH.parents[1]
UNSAFE = {
    "owner": ({pol.POLICY_PATH: (501, stat.S_IFREG | 0o644)}, "not_root_owned"),
    "file-mode": ({pol.POLICY_PATH: (0, stat.S_IFREG | 0o664)}, "writable"),
    "folder-mode": ({MIDDLE: (0, stat.S_IFDIR | 0o777)}, "folder_writable"),
    "symlink": ({pol.POLICY_PATH: (0, stat.S_IFLNK | 0o755)}, "symlink"),
}


def test_a_safe_installed_file_loads_and_an_absent_one_is_refused():
    """No red proof: the plain load."""
    fs = FakeFs(installed_text())
    assert pol.load_installed(today=TODAY, fs=fs).consoles == "every-paired" and fs.read == [pol.POLICY_PATH]

    class Absent(FakeFs):
        def lstat(self, path):
            raise FileNotFoundError

    assert refused(pol.load_installed, today=TODAY, fs=Absent("")).code == "absent"


@pytest.mark.parametrize(("changes", "code"), UNSAFE.values(), ids=UNSAFE.keys())
def test_p1_a_file_that_is_not_roots_alone_is_refused(changes, code):
    """Red when the owner check goes, or the walk over the folders goes."""
    fs = FakeFs(installed_text(), changes)
    assert refused(pol.load_installed, today=TODAY, fs=fs).code == code and fs.read == []


# --- P3: expiry and term
def test_p3_the_whole_last_day_counts():
    """Red when ``<`` becomes ``<=``."""
    last = parse(today=date(2027, 3, 1))
    assert pol.days_left(last, date(2027, 3, 1)) == 0
    assert refused(parse, today=date(2027, 3, 2)).code == "expired"
    assert pol.warns(last, date(2027, 2, 26)) and not pol.warns(last, date(2027, 2, 25))


@pytest.mark.parametrize("call", ["draft", "installed"])
def test_p3_the_term_limit_holds_for_the_draft_and_the_installed_file(call):
    """Red when ``load_installed`` skips the term."""

    def load(ahead: int):
        text = edit("expires = 2027-03-01", f"expires = {TODAY + timedelta(days=ahead)}")
        if call == "draft":
            return pol.check_draft(text, today=TODAY)
        return pol.load_installed(today=TODAY, fs=FakeFs(installed_text(text)))

    load(90)
    assert refused(load, 91).code == "term_too_long"


# --- P5: the path cannot be moved
def test_p5_no_variable_moves_the_path(monkeypatch, tmp_path):
    """Red when a variable is read."""
    other = tmp_path / "unattended.toml"
    other.write_text(installed_text(), encoding="utf-8")
    for name in ("HOME", "XDG_CONFIG_HOME", "THREEDS_MCP_POLICY", "THREEDS_MCP_CONFIG_DIR"):
        monkeypatch.setenv(name, str(other))
    fs = FakeFs(installed_text())
    pol.load_installed(today=TODAY, fs=fs)
    assert fs.read == [pol.POLICY_PATH]
    tree = ast.parse(Path(pol.__file__).read_text(encoding="utf-8"))
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert not names & {"environ", "environb", "getenv", "argv", "expanduser", "expandvars", "home"}


# --- the gateway and the console's host
def address(last: int, first: int = 10) -> str:
    return ".".join(str(part) for part in (first, 0, 0, last))


def test_p4_only_the_recorded_router_is_home():
    """Red when the compare goes."""
    text = pol.record_gateway(FIXTURE, mac(), SALT)
    policy = pol.parse_policy(text, today=TODAY)
    short = ":".join(["2", "1B", "0", "c", "d", "1"])
    assert mac() not in text and short not in text
    pol.check_gateway(policy, mac())
    pol.check_gateway(policy, short)
    assert refused(pol.check_gateway, policy, mac("02")).code == "not_home_network"


def test_record_gateway_needs_both_empty_lines():
    """No red proof."""
    text = edit('gateway_hash = ""', "", FIXTURE)
    assert refused(pol.record_gateway, text, mac(), SALT).code == "missing_key"


def test_host_private_only():
    """Red when the check becomes "parses as an address"."""
    pol.check_console_host(address(23))
    for host in (".".join(["8"] * 4), address(1, first=127), "console.example"):
        assert refused(pol.check_console_host, host).code == "not_private"


def fake_run(arp_line: str, calls: list):
    """``route`` and ``arp`` with made-up text: the console is on en7, the default route on a tunnel."""

    def run(argv, **options):
        calls.append(argv)
        assert options["timeout"] == 5 and options["stderr"] == subprocess.DEVNULL
        if argv[0] == "/usr/sbin/arp":
            out = arp_line
        elif argv[-1] != "default":
            out = f"   route to: {argv[-1]}\n  interface: en7\n"
        elif "-ifscope" in argv:
            out = f"   route to: default\n    gateway: {address(1)}\n  interface: en7\n"
        else:
            out = "   route to: default\n  interface: utun3\n"
        return subprocess.CompletedProcess(argv, 0, out)

    return run


def test_run_the_router_is_read_on_the_consoles_interface():
    """Red when ``route -n get default`` is asked."""
    calls: list = []
    line = f"? ({address(1)}) at {mac()} on en7 ifscope [ethernet]\n"
    assert pol.read_gateway_mac(address(23), run=fake_run(line, calls)) == mac()
    assert calls[1] == ["/sbin/route", "-n", "get", "-ifscope", "en7", "default"]


def test_run_an_incomplete_entry_is_unreadable():
    """Red when a failed parse is ``not_home_network``."""
    line = f"? ({address(1)}) at (incomplete) on en7 ifscope [ethernet]\n"
    error = refused(pol.read_gateway_mac, address(23), run=fake_run(line, []))
    assert error.code == "gateway_unreadable" and "is a VPN on?" in str(error)


def record_run(shown: str):
    """``route`` as above; ``scutil`` lists a tunnel's and the Wi-Fi's record and shows ``shown`` for the second."""
    keys = [f"State:/Network/Service/{letter * 8}-0000-0000-0000-000000000000/IPv4" for letter in "AB"]
    route = fake_run("", [])

    def run(argv, **options):
        if argv[0] != "/usr/sbin/scutil":
            return route(argv, **options)
        words = options["input"]
        out = "\n".join(keys) if words.startswith("list ") else shown if keys[1] in words else "  InterfaceName : utun7\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out)

    return run


def test_run_the_network_record_names_the_router():
    """Red when the record of another interface or another router address counts, or a missing one is not unreadable."""
    good = f"  ARPResolvedHardwareAddress : {mac()}\n  ARPResolvedIPAddress : {address(1)}\n  InterfaceName : en7\n"
    assert pol.read_gateway_record(address(23), run=record_run(good)) == mac()
    for bad in (good.replace("en7", "en8"), good.replace(address(1), address(2)), good.replace(mac(), "none")):
        assert refused(pol.read_gateway_record, address(23), run=record_run(bad)).code == "gateway_unreadable"


# --- quiet hours, the text shown, the import
def test_hours_wrap_midnight():
    """Red when the end minute counts."""
    policy = parse()
    seen = [pol.in_quiet_hours(policy, datetime(2027, 1, 15, hour, minute))
            for hour, minute in ((22, 59), (23, 0), (7, 59), (8, 0))]
    assert seen == [False, True, True, False]


PRIVATE = (TITLE_ID, "fake-app", "3ds/fake-app", "fake-project", "/tmp/", "/Library", address(23), mac())


CODES = {"absent", "unreadable", "symlink", "not_root_owned", "writable", "folder_writable", "missing_key", "unknown_key",
         "bad_value", "disabled", "expired", "term_too_long", "recover_not_signed", "proof_missing", "not_private",
         "not_home_network", "gateway_unreadable", "full_control_off", "clock_behind"}


def test_text_nothing_private_is_said(monkeypatch):
    """Red when a value is printed."""
    bad_texts = [
        edit('projects = ["/tmp/fake-project"]', 'projects = ["fake-project"]'),
        edit(TITLE_ID, TITLE_ID + "00"),
        edit('"sdmc:/3ds/fake-app"', '"sdmc:/3ds/fake-app/.."'),
        edit('"service cfg:s"', '"nand fake-app"'),
        edit('consoles = "every-paired"', f'consoles = ["{address(23)}"]'),
        edit('gateway_hash = ""', f'gateway_hash = "{mac()}"'),
        edit('"W-H1" =', '"fake-app" ='),
        edit('title_ids = ["000400000F3DE7E0"]\n', ""),
        edit('scan_ok =', '"fake-app" = 1\nscan_ok ='),
        edit("enabled = true", '"fake-app" = 1\nenabled = true'),
        edit("enabled = true", "enabled = false"),
        with_wireless(WIRELESS_ROWS[:1]),
        f"{address(23)} is not TOML",
    ]
    errors = [refused(parse, text) for text in bad_texts]
    long_term = edit("expires = 2027-03-01", "expires = 2028-03-01")
    errors += [refused(parse, today=date(2027, 4, 1)), refused(pol.check_draft, long_term, today=TODAY)]

    class Broken(FakeFs):
        def lstat(self, path):
            raise FileNotFoundError(str(path))

    class Unread(FakeFs):
        def read_bytes(self, path):
            raise OSError(str(path))

    errors += [refused(pol.load_installed, today=TODAY, fs=fs) for fs in (Broken(""), Unread(""))]
    errors += [refused(pol.load_installed, today=TODAY, fs=FakeFs(installed_text(), changes))
               for changes, _ in UNSAFE.values()]
    errors += [refused(pol.check_console_host, "fake-app"), refused(pol.gateway_hash, SALT, address(23)),
               refused(pol.check_gateway, pol.parse_policy(installed_text(), today=TODAY), mac("02")),
               refused(pol.record_gateway, installed_text(), mac(), SALT)]
    errors.append(refused(pol.load_installed, today=TODAY, fs=Written(3600)))
    errors.append(refused(pol._check_off_file, Broken("")))  # noqa: SLF001
    monkeypatch.setattr(pol, "RECOVER_ALLOWED", False)
    errors.append(refused(parse))
    monkeypatch.undo()
    assert {error.code for error in errors} == CODES
    said = [str(error) for error in errors] + pol.describe(parse())
    for line in said:
        for value in PRIVATE:
            assert value.lower() not in line.lower(), line
    assert all(error.__cause__ is None and (error.__context__ is None or error.__suppress_context__) for error in errors)
    assert "Consoles: every paired console" in said and "Apps: 1 app" in said and "Wi-Fi off: no" in said
    assert "Scan finds allowed: 2 (service cfg:s, service ptm:sysm)" in said


NEVER = 'never_keys = ["up+SELECT + B", "DOWN+X+Y"]\n'


def with_never(line: str = NEVER) -> str:
    return edit("scan_ok =", line + "scan_ok =", FIXTURE)


def test_never_keys_are_read_and_printed():
    """Red when the key is not read, or the printout leaves the combinations out."""
    assert [title.never_keys for title in parse().titles.values()] == [()]
    assert [title.never_keys for title in parse(with_never()).titles.values()] == [("UP+SELECT+B", "DOWN+X+Y")]
    assert "Key combinations never sent: 0" in pol.describe(parse())
    assert "Key combinations never sent: 2 (DOWN+X+Y, UP+SELECT+B)" in pol.describe(parse(with_never()))


@pytest.mark.parametrize(("value", "said"), [
    ('["UP+SELEKT"]', "'SELEKT' is not a button name"),
    ('[""]', "empty or malformed"),
    ('["UP++B"]', "empty or malformed"),
    ('"UP+B"', "must be a list of texts"),
], ids=["unknown name", "empty", "empty part", "not a list"])
def test_never_keys_that_cannot_be_meant_refuse_the_file(value, said):
    """Red when a combination that would never match is taken."""
    error = refused(parse, with_never(f"never_keys = {value}\n"))
    assert error.code == "bad_value" and str(error).startswith("titles.<app>.never_keys: ") and said in str(error)


def test_import_is_light():
    """Red when the module imports ``threeds_mcp.consoles``."""
    code = ("import sys, threeds_mcp.unattended.policy\n"
            "heavy = [n for n in sys.modules if n.split('.')[0] == 'mcp'"
            " or n.startswith(('threeds_mcp.server', 'threeds_mcp.consoles'))]\n"
            "print(heavy)")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], check=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, encoding="utf-8", timeout=60)
    assert done.stdout.strip() == "[]"


def test_a_clock_behind_the_signed_file_refuses_it():
    """Red when a clock set back stretches the rules' last day: the file was written later than "now" says (m9)."""

    assert refused(pol.load_installed, today=TODAY, fs=Written(3600)).code == "clock_behind"
    assert pol.load_installed(today=TODAY, fs=Written(540))


def test_two_apps_that_differ_only_in_capitals_are_refused():
    """Red when such rules pass: the second app would get no save copy of its own and still be opened (m14)."""
    block = FIXTURE[FIXTURE.index('[titles."fake-app"]'):]
    block = block[:block.index("\n[", 1) + 1]
    second = block.replace('"fake-app"', '"Fake-App"')
    error = refused(parse, edit(block, block + second))
    assert error.code == "bad_value" and str(error) == (
        "titles: two apps have names that differ only in capitals, so they would share one folder on the Mac: rename one")


# --- T7: the line that lets a chat update Rosalina-MCP
def test_t7_a_signed_file_without_the_update_line_loads_and_does_not_allow_it():
    """The files signed before the line existed. Red when the line becomes required, or a missing one means "auto"."""
    loaded = pol.load_installed(today=TODAY, fs=FakeFs(installed_text()))
    assert loaded.module_update == "off"
    full = replace(loaded, full_control=True, proofs=replace(loaded.proofs, consoles=("n1",)))
    assert not pol.module_update_allowed(full, "n1")
    assert "update Rosalina-MCP" not in "\n".join(pol.describe(full))


def test_t7_the_update_line_needs_full_control_and_recover():
    """Red when one of the three conditions goes, or another word than "off" and "auto" is taken."""
    line = lambda word: edit("enabled = true\n", f'enabled = true\nmodule_update = "{word}"\n')  # noqa: E731
    auto = parse(line("auto"))
    assert auto.module_update == "auto" and parse(line("off")).module_update == "off"
    full = replace(auto, full_control=True, proofs=replace(auto.proofs, consoles=("n1",)))
    assert pol.module_update_allowed(full, "n1")
    assert not pol.module_update_allowed(auto, "n1") and not pol.module_update_allowed(full, "o1")
    assert not pol.module_update_allowed(replace(full, latch=replace(full.latch, mode="human")), "n1")
    assert not pol.module_update_allowed(replace(full, module_update="off"), "n1")
    assert not pol.module_update_allowed(None, "n1")
    assert "A chat may update Rosalina-MCP under full control: yes" in pol.describe(full)
    for bad in ('"on"', "true"):
        text = edit("enabled = true\n", f"enabled = true\nmodule_update = {bad}\n")
        got = refused(parse, text)
        assert got.code == "bad_value" and "module_update" in str(got), got
