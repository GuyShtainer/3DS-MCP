"""``3ds-mcp doctor`` (KIT-PLAN 2.K16): each check ok and not ok on fakes, the CLI parse and exit code, and the rule that
nothing the doctor calls can write, arm or launch (the fakes raise on any call outside the read set)."""

from __future__ import annotations

import dataclasses
import struct

import pytest

from tests.link.scripted import status_payload
from threeds_mcp import cli, doctor
from threeds_mcp.doctor import (
    FIX, NOT_CHECKED, OK, ConsoleFacts, Facts, ProjectFacts, ReadFail, run_checks,
)
from threeds_mcp.install.scan import Untracked
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_ARM, CAP_GRANTS, CAP_TITLE_LIST
from threeds_mcp.server.fixlines import FIX_LINES
from threeds_mcp.server.results import Reason

KIT_ID = 0x0004000000123400  # a made-up id (tools/r14_fake_ids.txt)
HOST_ID = 0x000400000F3DE701  # a made-up id (tools/r14_fake_ids.txt)
ALL_CAPS = (1 << CAP_ARM) | (1 << CAP_GRANTS) | (1 << CAP_TITLE_LIST)


def status(**tail: int) -> frames.Status:
    tail = {"input_arm": 0, "debugger_arm": 0, **tail}
    return frames.decode_status(status_payload(tail=tail))


def hello(caps: int = ALL_CAPS, flags: int = 1) -> link.HelloR:
    return link.HelloR(3, 1, 13, 4, b"\0\0\0\0", flags, caps, bytes(16))


def entry(title_id: int) -> frames.TitleEntry:
    return frames.TitleEntry(title_id, 0, 1, "TEST", False)


def console(**changes: object) -> ConsoleFacts:
    base = ConsoleFacts(True, True, None, hello(), status(), ("/data/mine",), None, (entry(KIT_ID), entry(HOST_ID)), None)
    return dataclasses.replace(base, **changes)


def project(**changes: str) -> ProjectFacts:
    base = ProjectFacts("app", record_build_id="b1", elf_build_id="b1")
    return dataclasses.replace(base, **changes)


def good(**changes: object) -> Facts:
    base = Facts(console(), (project(),), 2, (HOST_ID,), KIT_ID, 1, (), False, "open")
    return dataclasses.replace(base, **changes)


def result(check, facts: Facts):
    return check(facts)


# ---------------------------------------------------------------------------------------------------------- the checks
def test_pairing_ok_and_not():
    assert doctor.check_pairing(good()).status == OK
    assert doctor.check_pairing(good(console=console(key_stored=False))).status == FIX
    assert doctor.check_pairing(good(console=console(failure=ReadFail("bad_key"), hello=None, status=None))).status == FIX
    assert doctor.check_pairing(good(console=console(host_known=False))).status == FIX


def test_link_ok_and_not():
    assert doctor.check_link(good()).status == OK
    down = console(failure=ReadFail("unreachable"), hello=None, status=None)
    assert doctor.check_link(good(console=down)).status == FIX
    inert = console(failure=ReadFail("inert"), hello=None, status=None)
    assert "inert" in doctor.check_link(good(console=inert)).text
    assert doctor.check_link(good(console=console(key_stored=False))).status == NOT_CHECKED


def test_input_and_debugger_ok_and_not():
    assert doctor.check_input_debugger(good()).status == OK
    no_arm = console(hello=hello(caps=ALL_CAPS & ~(1 << CAP_ARM)))
    assert doctor.check_input_debugger(good(console=no_arm)).status == FIX
    low = console(status=frames.decode_status(status_payload(tail={"input_arm": 0, "debugger_arm": 0}, free_system=1, floor=9)))
    assert doctor.check_input_debugger(good(console=low)).status == FIX
    unread = console(status=frames.decode_status(status_payload()))
    assert doctor.check_input_debugger(good(console=unread)).status == NOT_CHECKED
    assert doctor.check_input_debugger(good(console=console(hello=None, status=None))).status == NOT_CHECKED


def test_grants_ok_and_not():
    out = doctor.check_grants(good())
    assert out.status == OK and "1 folder granted" in out.text
    unread = console(grants=None, grants_failure=ReadFail("link_lost"))
    assert doctor.check_grants(good(console=unread)).status == FIX
    assert doctor.check_grants(good(console=console(hello=hello(caps=0)))).status == FIX


def test_elf_build_ids_ok_and_not():
    assert doctor.check_elf_build_ids(good()).status == OK
    assert doctor.check_elf_build_ids(good(projects=(project(elf_build_id="b2"),))).status == FIX
    assert doctor.check_elf_build_ids(good(projects=(project(record_error="no record"),))).status == FIX
    assert doctor.check_elf_build_ids(good(projects=(project(elf_error="unreadable"),))).status == FIX
    assert doctor.check_elf_build_ids(good(projects=())).status == NOT_CHECKED


def test_the_elf_fix_line_is_the_reasons_own():
    line = FIX_LINES[Reason.ELF_MISMATCH][0]
    assert doctor.check_elf_build_ids(good(projects=(project(elf_build_id="b2"),))).text.endswith(line)


def test_helper_abi_is_not_checked_and_says_why():
    out = doctor.check_helper_abi(good())
    assert out.status == NOT_CHECKED and "running app" in out.text


def test_helper_abi_is_read_from_the_boot_block_as_of_the_last_boot():
    block = "build_id=b1\nmcpprobe_abi=1.3\nmcpprobe_nonce=0000abcd\n\n"
    out = doctor.check_helper_abi(good(console=console(boot_blocks=(("myapp", block),))))
    assert out.status == OK and "as of the last boot" in out.text and "myapp 1.3" in out.text
    unread = doctor.check_helper_abi(good(console=console(boot_blocks=(("myapp", None),))))
    assert unread.status == NOT_CHECKED and "myapp unread" in unread.text
    assert doctor.check_helper_abi(good(console=console(hello=None, status=None))).status == NOT_CHECKED


def test_read_console_reads_the_probe_boot_files_over_the_link(monkeypatch):
    from threeds_mcp.link import fsops

    asked: list[str] = []

    def fake_get(self, path, cap, budget_s=None):
        asked.append(path)
        return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=b"mcpprobe_abi=1.2\n\n")

    monkeypatch.setattr(fsops.FsOps, "get", fake_get)
    facts = doctor.read_console(TARGET, link_factory=FakeLink, key_stored=True, host_known=True, probe_folders=(("PROCNAME", "myapp"),))
    assert asked == ["/3ds-mcp/probe/PROCNAME/boot.txt"] and facts.boot_blocks == (("myapp", "mcpprobe_abi=1.2\n\n"),)
    assert doctor.check_helper_abi(dataclasses.replace(good(), console=facts)).text == "as of the last boot: myapp 1.2"  # the manifest name, not the process folder


def test_the_concrete_fixes_win_over_the_generic_fix_lines():
    """M4: pairing and link say the command, not 'the pairing step, by hand ... then ask again'."""
    unpaired = doctor.check_pairing(good(console=console(key_stored=False))).text
    assert "3ds-mcp pair <console-ip> <code>" in unpaired and unpaired.endswith("(link_not_paired)") and "ask again" not in unpaired
    bad = doctor.check_pairing(good(console=console(failure=ReadFail("bad_key"), hello=None, status=None))).text
    assert "3ds-mcp pair <console-ip> <code> --replace" in bad and "(link_bad_key)" in bad
    inert = doctor.check_link(good(console=console(failure=ReadFail("inert"), hello=None, status=None))).text
    assert "3ds-mcp rosalina check" in inert and "switched off" not in inert and "(link_inert)" in inert
    no_arm = doctor.check_input_debugger(good(console=console(hello=hello(caps=ALL_CAPS & ~(1 << CAP_ARM))))).text
    assert "3ds-mcp rosalina update" in no_arm and "(link_unsupported)" in no_arm


def test_a_busy_console_is_a_running_server_not_a_dead_console_and_exits_zero():
    busy = console(failure=ReadFail("busy"), hello=None, status=None)
    link_line = doctor.check_link(good(console=busy))
    assert link_line.status == NOT_CHECKED
    assert "server running" in link_line.text and "stop the server, then run the doctor" in link_line.text and "through it" not in link_line.text
    assert "not reachable" not in link_line.text
    assert doctor.check_pairing(good(console=busy)).status == NOT_CHECKED
    assert doctor.exit_code(run_checks(good(console=busy))) == 0


def test_not_wired_hbldr_and_an_unset_kit_do_not_exit_one():
    host = doctor.check_host_title(good(host_title_ids=()))
    assert host.status == NOT_CHECKED and "not_built" in host.text
    kit = doctor.check_kit_app(good(kit_manifest=False, reviewed_count=0))
    assert kit.status == OK and "kit not set up" in kit.text
    assert doctor.exit_code(run_checks(good(host_title_ids=(), kit_manifest=False, reviewed_count=0))) == 0
    assert doctor.check_kit_app(good(reviewed_count=0)).status == FIX  # a set-up kit with no reviewed build still is one


def test_the_doctor_help_says_exit_zero_is_not_ready():
    help_text = " ".join(cli._build_parser().format_help().split())  # noqa: SLF001
    assert "exit 0 does not mean ready" in help_text and "takes no machine lock" in help_text


def test_the_kit_absent_fix_line_names_the_page_a_developer_can_open():
    line = FIX_LINES[Reason.KIT_ABSENT][0]
    assert "docs/user/kit/hand-setup.md" in line and "K16" not in line


def test_kit_app_installed_reviewed_and_not():
    assert doctor.check_kit_app(good()).status == NOT_CHECKED  # installed + reviewed; hash and protect list unreadable
    assert "protect list" in doctor.check_kit_app(good()).text
    absent = console(titles=(entry(HOST_ID),))
    out = doctor.check_kit_app(good(console=absent))
    assert out.status == FIX and out.text.endswith(FIX_LINES[Reason.KIT_ABSENT][0])
    unreviewed = doctor.check_kit_app(good(reviewed_count=0))
    assert unreviewed.status == FIX and unreviewed.text.endswith(FIX_LINES[Reason.KIT_HASH_UNREVIEWED][0])
    assert doctor.check_kit_app(good(review_faults=("x: review file missing",))).status == FIX
    assert doctor.check_kit_app(good(console=console(titles=None))).status == NOT_CHECKED


def test_kit_allow_and_kit_switches_are_not_checked():
    assert doctor.check_kit_allow(good()).status == NOT_CHECKED
    assert doctor.check_kit_switches(good()).status == NOT_CHECKED


def test_c10_scan_ok_and_not():
    assert doctor.check_c10_scan(good()).status == OK
    out = doctor.check_c10_scan(good(projects=(project(tracked_error="no branch holds the commit"),)))
    assert out.status == FIX and out.text.endswith(FIX_LINES[Reason.C10_UNTRACKED][0])
    assert doctor.check_c10_scan(good(projects=(project(record_error="no record"),))).status == FIX
    assert doctor.check_c10_scan(good(projects=())).status == NOT_CHECKED


def test_catch_default_reports_the_value():
    assert "off" in doctor.check_catch_default(good(catch_default=False)).text
    assert doctor.check_catch_default(good(catch_default=True)).text == "on"


def test_netloader_open_closed_and_no_host():
    assert doctor.check_netloader(good(netloader="open")).status == OK
    closed = doctor.check_netloader(good(netloader="closed"))
    assert closed.status == NOT_CHECKED and "not open" in closed.text
    assert doctor.check_netloader(good(netloader="no_host")).status == NOT_CHECKED


def test_host_title_ok_and_not():
    assert doctor.check_host_title(good()).status == OK
    assert doctor.check_host_title(good(host_title_ids=())).status == NOT_CHECKED  # route hbldr is not wired
    assert doctor.check_host_title(good(console=console(titles=(entry(KIT_ID),)))).status == FIX
    assert doctor.check_host_title(good(console=console(titles=None))).status == NOT_CHECKED


def test_every_check_runs_and_only_fix_lines_fail_the_run():
    results = run_checks(good())
    assert len(results) == len(doctor.CHECKS) == 13
    assert doctor.exit_code(results) == 0
    assert doctor.exit_code(run_checks(good(console=console(key_stored=False)))) == 1


def test_no_paired_console_says_so_per_check_and_does_not_hang():
    facts = Facts(ConsoleFacts(), (), 0, (), KIT_ID, 0, (), False, "no_host")
    results = run_checks(facts)
    by_name = {r.name: r for r in results}
    assert by_name["pairing"].status == FIX and by_name["link"].status == NOT_CHECKED
    assert by_name["grants"].status == NOT_CHECKED


# ------------------------------------------------------------------------------------------- the read half, on a fake link
class FakeClient:
    READ = {"status_info", "call_s", "hello"}

    def __init__(self, owner: "FakeLink") -> None:
        self.owner = owner
        self.hello = hello()

    def status_info(self) -> frames.Status:
        self.owner.calls.append("status_info")
        return status()

    def call_s(self, frame_type: int, payload: bytes, **_kw: object) -> bytes:
        self.owner.calls.append(f"call_s:{frame_type:#x}")
        if frame_type == frames.T_GRANT_LIST:
            return bytes([1]) + frames.encode_path("/data/mine")
        assert frame_type == frames.T_TITLE_LIST, f"the doctor sent frame {frame_type:#x}"
        row = struct.pack("<QHQ", KIT_ID, 0, 1) + b"TEST".ljust(16, b"\0") + b"\0"
        return row + b"\0"

    def __getattr__(self, name: str):
        raise AssertionError(f"the doctor called client.{name}, which can write, arm or launch")


class FakeLink:
    def __init__(self, _target: object) -> None:
        self.calls: list[str] = []
        self.clock = link.SYSTEM_CLOCK
        self.limit: float | None = None
        FakeLink.last = self

    def __enter__(self) -> "FakeLink":
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def set_limit(self, end: float | None) -> None:
        self.limit = end

    def read_only(self, role: int, call):
        return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=call(FakeClient(self)))

    def __getattr__(self, name: str):
        raise AssertionError(f"the doctor called link.{name}, which can write, arm or launch")


TARGET = link.LinkTarget("127.0.0.1", bytes(32))


def test_read_console_reads_only_status_grants_and_titles():
    facts = doctor.read_console(TARGET, link_factory=FakeLink, key_stored=True, host_known=True)
    assert facts.session and facts.grants == ("/data/mine",) and facts.titles is not None
    assert facts.titles[0].title_id == KIT_ID
    assert FakeLink.last.calls == ["status_info", "call_s:0x1c", "call_s:0x40"]
    assert FakeLink.last.limit is not None  # every wait of the session is bounded


def test_read_console_without_a_target_opens_nothing():
    facts = doctor.read_console(None, link_factory=FakeLink)
    assert facts.status is None and facts.failure is None


def test_read_console_reports_a_failed_connect():
    class Down(FakeLink):
        def read_only(self, role, call):
            return link.Settled(link.ResultKind.FAILED, "unreachable", "nothing_sent", "cannot connect")

    facts = doctor.read_console(TARGET, link_factory=Down, key_stored=True, host_known=True)
    assert facts.failure is not None and facts.failure.code == "unreachable" and not facts.session


def test_no_doctor_path_calls_a_write_arm_or_launch_method():
    """The fakes raise on any link or client call outside STATUS, GRANT_LIST and TITLE_LIST; the whole check run passes."""
    facts = dataclasses.replace(good(), console=doctor.read_console(TARGET, link_factory=FakeLink, key_stored=True, host_known=True))
    assert all(r.status in (OK, FIX, NOT_CHECKED) for r in run_checks(facts))
    assert set(FakeLink.last.calls) <= {"status_info", "call_s:0x1c", "call_s:0x40"}


def test_tcp_open_sends_nothing_and_reports_a_closed_port():
    assert doctor.tcp_open("127.0.0.1", 1, timeout_s=0.5) is False


def test_read_project_names_a_missing_record(tmp_path):
    assert "build-record.json" in doctor.read_project("app", tmp_path).record_error


def test_read_project_reports_a_dirty_record(tmp_path, monkeypatch):
    from threeds_mcp.install import scan

    record = scan.BuildRecord("a" * 40, True, "b1", "0" * 64, "app.elf")
    monkeypatch.setattr(scan, "load_record", lambda _repo: record)
    out = doctor.read_project("app", tmp_path)
    assert "dirty" in out.tracked_error and out.record_build_id == "b1"


def test_read_project_matches_the_elf_id(tmp_path, monkeypatch):
    from threeds_mcp.install import scan

    record = scan.BuildRecord("a" * 40, False, "b1", "0" * 64, "app.elf")
    monkeypatch.setattr(scan, "load_record", lambda _repo: record)
    monkeypatch.setattr(scan, "check_tracked", lambda *_a, **_k: None)
    monkeypatch.setattr(scan, "record_elf", lambda *_a: b"elf")
    monkeypatch.setattr(scan, "elf_build_id", lambda _elf: "b1")
    out = doctor.read_project("app", tmp_path)
    assert out.elf_build_id == out.record_build_id == "b1" and not out.tracked_error

    def gone(*_a):
        raise Untracked("cannot be read")

    monkeypatch.setattr(scan, "record_elf", gone)
    assert doctor.read_project("app", tmp_path).elf_error == "cannot be read"


# ------------------------------------------------------------------------------------------------------------------- CLI
def test_the_cli_parses_doctor():
    assert cli._build_parser().parse_args(["doctor"]).command == "doctor"


def test_the_cli_prints_a_line_per_check_and_exits_by_the_fixes(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "gather", lambda _host=None: good())
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 13 and out[0] == "pairing: ok"
    monkeypatch.setattr(doctor, "gather", lambda _host=None: good(console=console(key_stored=False)))
    assert cli.main(["doctor"]) == 1


def test_the_cli_passes_the_host_override_to_gather(monkeypatch):
    seen: list[str | None] = []
    monkeypatch.setattr(doctor, "gather", lambda host=None: seen.append(host) or good())
    cli.main(["--host", "127.0.0.1", "doctor"])
    assert seen == ["127.0.0.1"]


def test_gather_without_config_does_not_hang(monkeypatch, tmp_path):
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    facts = doctor.gather()
    assert facts.console.failure is None and not facts.console.session
    assert facts.netloader == "no_host"
    assert doctor.check_pairing(facts).status == FIX


@pytest.mark.parametrize("check", doctor.CHECKS)
def test_each_check_returns_a_named_result(check):
    out = check(good())
    assert out.name and out.status in (OK, FIX, NOT_CHECKED) and out.line().startswith(out.name)


def test_n2_a_kit_manifest_with_a_wrong_process_name_is_named_with_the_value_to_set():
    """K16-FIXN2: a process_name whose key is not `3ds-mcp` never matches the listed kit; the line names the value to set."""
    line = doctor.check_kit_app(good(kit_process_name="MYKITAPP"))
    assert line.status == FIX and 'process_name = "3DS-MCP"' in line.text and "MYKITAPP" in line.text
    for right in ("3DS-MCP", "3DS-MCP kit", "3ds-mcp "):  # the menu name cuts to the same key
        assert doctor.check_kit_app(good(kit_process_name=right)).status == NOT_CHECKED
