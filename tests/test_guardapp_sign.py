"""Signing the rules from the app (GUI-SITTING-PLAN section 8, A1 to A3 and the off file).

Every path, id and address is made up. No password window and no root: the root text runs under the real ``osascript``
without administrator rights, on a temporary folder, with ``chown`` taken out and the user's append-only flag in place of
root's.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import subprocess
import tomllib
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import elf
from tests.test_c10_scan import git_ok
from tests.test_unattended_policy import FIXTURE, TODAY, FakeFs, edit
from tests.test_unattended_policycmd import app_repo, mac, registry, two_consoles  # noqa: F401 (a fixture)
from threeds_mcp import config
from threeds_mcp.guardapp import fulltext, sign
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended import policycmd

needs_mac = pytest.mark.skipif(not os.path.exists(sign.OSASCRIPT), reason="macOS only")


def draft_with_keys(text: str = FIXTURE) -> str:
    """The shared example as the app takes it: a forbidden combination, no proof row."""
    text = re.sub(r'^"[A-Z][A-Z0-9-]*" = \{ date = .*\n', "", text, flags=re.MULTILINE)
    return text if "never_keys" in text else edit("save_folder", 'never_keys = ["L+R+START"]\nsave_folder', text)


def checked_from(tmp_path: Path, text: str, apps=None) -> sign.Checked:
    draft = tmp_path / "draft.toml"
    draft.write_text(text)
    return sign.check(draft, today=TODAY, reader=lambda host: mac(), git=git_ok,
                      registry=apps if apps is not None else registry(my_app=app_repo(tmp_path / f"repo{len(list(tmp_path.iterdir()))}", elf())))


def app_name() -> str:
    return next(iter(tomllib.loads(FIXTURE)["titles"]))


@pytest.fixture
def good(tmp_path) -> sign.Checked:
    repo = app_repo(tmp_path / "repo", elf())
    name = app_name().replace("-", "_")
    checked = checked_from(tmp_path, draft_with_keys(), registry(**{name: repo}))
    assert checked.ok, checked.lines
    return checked


@needs_mac
def test_the_signing_card_shows_the_module_update_line_only_when_the_draft_holds_it(tmp_path):
    """Red when a key that lets a chat update the module can be signed without the card saying so."""
    said = "A chat may update Rosalina-MCP under full control: yes"
    for head, shown in (('module_update = "auto"\n', True), ("", False)):
        repo = app_repo(tmp_path / f"r{shown}", elf())
        checked = checked_from(tmp_path, head + draft_with_keys(), registry(**{app_name().replace("-", "_"): repo}))
        assert checked.ok and (said in checked.lines) is shown, checked.lines
        full = sign.full(checked, ROWS, pol.MAX_TERM_DAYS, today=TODAY)
        assert full.ok and (said in fulltext.on_lines(checked, full, today=TODAY)) is shown, full.lines


@pytest.fixture
def rules(tmp_path, monkeypatch) -> Path:
    """The folder of the rules, moved into the test's own; this user stands for root."""
    folder = tmp_path / "Root Folder" / "3ds-mcp"
    monkeypatch.setattr(pol, "POLICY_PATH", folder / "unattended.toml")
    monkeypatch.setattr(pol, "OFF_PATH", folder / pol.OFF_PATH.name)
    monkeypatch.setattr(sign, "OFF_OWNER", os.getuid())
    monkeypatch.setattr(sign, "OFF_FLAG", getattr(stat, "UF_APPEND", 0))
    yield folder
    if pol.OFF_PATH.exists():
        os.chflags(folder / pol.OFF_PATH.name, 0)


def as_this_user(script: str) -> str:
    assert " with administrator privileges" in script
    return (script.replace(" with administrator privileges", "").replace("/usr/sbin/chown root:wheel", ":")
            .replace("-o root -g wheel ", "").replace("sappnd", "uappnd"))  # fmt: skip


def real_osascript(seen: list[list[str]]):
    def run(argv: list[str]) -> tuple[int, str, str]:
        seen.append(argv)
        script = argv[2]
        done = subprocess.run([argv[0], argv[1], as_this_user(script), *argv[3:]], stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", timeout=60)  # fmt: skip
        return done.returncode, done.stdout, done.stderr

    return run


class Fs(FakeFs):
    """The real bytes of the installed file, with an owner and mode that pass."""

    def __init__(self) -> None:
        super().__init__("")

    def read_bytes(self, path):
        return Path(path).read_bytes()


# ------------------------------------------------------------------------------------------------- A1 installed = shown
@needs_mac
def test_a1_the_root_text_installs_the_checked_bytes_and_nothing_else(tmp_path, rules, good):
    """Red when the draft is read again, or a byte or a path of it becomes part of the command."""
    nasty = edit('projects = ["', 'projects = ["/tmp/it\'s $(touch never) `id` \\"q", "', draft_with_keys())
    repo = app_repo(tmp_path / "nasty-repo", elf())
    checked = checked_from(tmp_path, nasty, registry(**{app_name().replace("-", "_"): repo}))
    assert checked.ok, checked.lines
    (tmp_path / "draft.toml").write_text("changed after the check")
    seen: list[list[str]] = []
    done = sign.install(checked, run=real_osascript(seen), fs=Fs(), today=TODAY)
    assert (done.ok, done.code) == (True, "installed"), done
    assert done.text == sign.INSTALLED
    target = rules / "unattended.toml"
    assert target.read_bytes() == checked.data and stat.S_IMODE(target.stat().st_mode) == 0o644
    assert sorted(path.name for path in rules.iterdir()) == sorted([pol.OFF_PATH.name, "unattended.toml"])
    assert (pol.OFF_PATH).stat().st_size == 0 and sign.flag_holds(pol.OFF_PATH)

    again = sign.install(good, run=real_osascript(seen), fs=Fs(), today=TODAY)  # over an off file with its flag
    assert again.ok and target.read_bytes() == good.data
    assert seen[0][2] == seen[1][2]  # the script is constant; only the two arguments differ
    assert [len(argv) for argv in seen] == [6, 6] and "projects" not in seen[0][2]


@needs_mac
def test_a1_a_wrong_hash_changes_nothing(rules, good):
    """Red when the hash is not compared with root's own copy, or a temporary file stays."""
    rules.mkdir(parents=True)
    (rules / "unattended.toml").write_bytes(b"old\n")
    seen: list[list[str]] = []
    run = real_osascript(seen)

    def one_digit_off(argv):
        return run([*argv[:4], ("0" if argv[4][0] != "0" else "1") + argv[4][1:], argv[5]])

    done = sign.install(good, run=one_digit_off, fs=Fs(), today=TODAY)
    assert (done.ok, done.code, done.text) == (False, "root_failed", sign.ROOT_FAILED)
    assert (rules / "unattended.toml").read_bytes() == b"old\n" and [p.name for p in rules.iterdir()] == ["unattended.toml"]


def test_a1_checked_bytes_that_no_longer_match_are_not_handed_on(good):
    """Red when the hash is not compared before the password window."""
    changed = sign.Checked(True, good.lines, good.data + b"#", good.sha256)
    done = sign.install(changed, run=lambda argv: pytest.fail("ran"), fs=Fs(), today=TODAY)
    assert done.code == "refused"


# ------------------------------------------------------------------------------------------------------- A2 bad drafts
ROWS_LINE = 'rows]\nSTOP-KILL = { date = 2026-01-01, build = 1 }'


@pytest.mark.parametrize("change, word", [
    (lambda t: t.replace('never_keys = ["L+R+START"]\n', ""), "never_keys"),
    (lambda t: t + "# a \u202e mark\n", "text-direction"),
    (lambda t: edit('projects = ["', 'projects = ["/tmp/\\u202e", "', t), "text-direction"),
    (lambda t: "full_control = true\n" + t, "full_control"),
    (lambda t: edit("[proofs.rows]", '[proofs.rows]\n"W-H1" = { date = 2027-01-10, build = 5004 }', t), "proof row"),
])
def test_a2_a_bad_draft_gets_no_sign_button(tmp_path, change, word):
    """Red when the draft is signable."""
    base = draft_with_keys()
    text = change(base)
    assert text != base
    checked = checked_from(tmp_path, text, registry(**{app_name().replace("-", "_"): app_repo(tmp_path / "r", elf())}))
    assert not checked.ok and checked.data == b"" and checked.sha256 == ""
    assert word in "\n".join(checked.lines)


def test_a2_no_accepted_manifest_and_a_failed_check(tmp_path):
    """Red when an app nobody accepted can be signed, or a failed check keeps bytes."""
    checked = checked_from(tmp_path, draft_with_keys(), registry())
    assert not checked.ok and "no listed app has an accepted manifest" in checked.lines[0]
    checked = checked_from(tmp_path, draft_with_keys(edit("enabled = true", "enabled = false")), registry())
    assert not checked.ok and checked.data == b"" and checked.lines[0].startswith("refused (disabled)")


def test_a2_the_card_shows_the_whole_file_and_its_hash(good):
    """Red when a line of the file is left out of the card."""
    assert set(good.data.decode().split("\n")) <= set(good.lines)
    assert good.lines[-1] == f"SHA-256: {hashlib.sha256(good.data).hexdigest()}"
    assert not (config.state_dir() / policycmd.COPY_NAME).exists()


# ------------------------------------------------------------------------------------------- A3 the ends of the window
@pytest.mark.parametrize("answer, code, text", [
    ((1, "", "execution error: User canceled. (-128)"), "cancelled", sign.NOTHING_CHANGED),
    ((1, "", "execution error: The administrator user name or password was incorrect. (-60007)"), "password",
     sign.BAD_PASSWORD),
    ((1, "", "execution error: not installed (1)"), "root_failed", sign.ROOT_FAILED),
])
def test_a3_each_end_of_the_password_window_has_its_text(good, answer, code, text):
    """Red when two ends share a text, or a failure reads as installed."""
    done = sign.install(good, run=lambda argv: answer, fs=Fs(), today=TODAY)
    assert (done.ok, done.code, done.text) == (False, code, text)


def test_a3_said_installed_but_other_bytes(rules, good):
    """Red when the file is not read back."""
    rules.mkdir(parents=True)
    (rules / "unattended.toml").write_bytes(b"other\n")
    done = sign.install(good, run=lambda argv: (0, "installed\n", ""), fs=Fs(), today=TODAY)
    assert (done.ok, done.code) == (False, "mismatch")


def test_a3_closing_ends_the_child_and_starts_no_other():
    """Red when the process outlives ``close``."""
    window = sign.PasswordWindow()
    import threading

    ended: list[tuple[int, str, str]] = []
    worker = threading.Thread(target=lambda: ended.append(window(["/bin/sleep", "60"])))
    worker.start()
    for _ in range(500):
        if window.open:
            break
        worker.join(0.01)
    assert window.open
    window.close()
    worker.join(10)
    assert not worker.is_alive() and ended[0][0] != 0 and not window.open
    assert window(["/bin/echo", "never"])[1] == ""


def test_m6_end_ends_the_child_and_a_later_window_still_opens():
    """Red when Off cannot end a running password window, or cannot open its own after it."""
    window = sign.PasswordWindow()
    import threading

    window.arm()
    ticket = window.ticket
    worker = threading.Thread(target=window, args=(["/bin/sleep", "60"],))
    worker.start()
    for _ in range(500):
        if window.open:
            break
        worker.join(0.01)
    window.end()
    worker.join(10)
    assert not worker.is_alive() and not ticket.exists()
    assert window(["/bin/echo", "yes"])[1] == "yes\n"


@needs_mac
def test_m6_a_password_typed_after_off_installs_nothing(rules, good):
    """Red when the root step of a withdrawn click still installs, or an Off during it leaves the new off file empty."""
    window = sign.PasswordWindow()
    window.arm()
    real = real_osascript([])

    def late(argv):
        window.end()
        return real(argv)

    late.ticket = window.ticket
    done = sign.install(good, run=late, fs=Fs(), today=TODAY)
    assert not done.ok and not (rules / "unattended.toml").exists()

    window.arm()

    def during(argv):
        script = argv[2].replace("new=$(", "/bin/rm $3; new=$(")  # Off lands after the check of the ticket
        return real([*argv[:2], script, *argv[3:]])

    during.ticket = window.ticket
    sign.install(good, run=during, fs=Fs(), today=TODAY)
    assert pol.OFF_PATH.read_bytes() == b"off\n"


# ---------------------------------------------------------------------------------------------------------- the off file
@needs_mac
def test_off_adds_a_line_with_no_password_and_nothing_empties_it(rules, good):
    """Red when off needs the window while the flag holds, or a plain opening can empty the file."""
    assert sign.install(good, run=real_osascript([]), fs=Fs(), today=TODAY).ok
    path = pol.OFF_PATH
    done = sign.off(run=lambda argv: pytest.fail("asked for the password"))
    assert (done.ok, done.code) == (True, "off") and path.read_bytes() == b"off\n"
    with pytest.raises(PermissionError):
        path.open("w")
    with pytest.raises(PermissionError):
        path.unlink()
    assert sign.off().code == "already_off"


@needs_mac
def test_a_flag_that_lets_the_file_be_emptied_does_not_hold(rules, monkeypatch):
    """Red when the probe trusts the flag without trying a plain opening."""
    rules.mkdir(parents=True)
    path = pol.OFF_PATH
    path.write_bytes(b"")
    os.chflags(path, stat.UF_NODUMP)  # a flag that stops nothing stands for one that does not hold
    monkeypatch.setattr(sign, "OFF_FLAG", stat.UF_NODUMP)
    assert not sign.flag_holds(path)


@needs_mac
def test_off_asks_for_the_password_when_the_flag_does_not_hold(rules, good):
    """Red when a file that can be emptied is taken as one-way."""
    rules.mkdir(parents=True)
    path = pol.OFF_PATH
    path.write_bytes(b"")  # no flag
    assert not sign.flag_holds(path)
    seen: list[list[str]] = []
    done = sign.off(run=real_osascript(seen))
    assert (done.ok, done.code) == (True, "off") and len(seen) == 1 and path.read_bytes() == b"off\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    path.write_bytes(b"")
    done = sign.off(run=lambda argv: (1, "", "(-128)"))
    assert (done.ok, done.code, path.stat().st_size) == (False, "cancelled", 0)


@needs_mac
def test_the_card_says_off_will_ask_when_the_flag_did_not_take(rules, good, monkeypatch):
    """Red when the missing flag is not told."""
    monkeypatch.setattr(sign, "OFF_FLAG", 0)
    done = sign.install(good, run=real_osascript([]), fs=Fs(), today=TODAY)
    assert done.ok and sign.OFF_WILL_ASK in done.text


def test_off_with_no_off_file_is_already_off(rules):
    assert sign.off(run=lambda argv: pytest.fail("ran")).code == "already_off"


# ---------------------------------------------------------------------------------------------------------- full control
ROWS = {name: {"date": TODAY, "build": 7} for name in ("STOP-KILL", "STOP-WIFI", "STOP-FRONT")}


def test_full_writes_the_lines_of_full_control_and_keeps_every_other_field(good, monkeypatch):
    """Red when a field of the draft changes, or a line of full control is left out."""
    judged: list[str] = []
    monkeypatch.setattr(pol, "parse_policy", lambda text, today: judged.append(text))  # part B teaches it the key
    out = sign.full(good, ROWS, 90, today=TODAY)
    assert out.ok and out.sha256 == hashlib.sha256(out.data).hexdigest() and judged == [out.data.decode()]
    before, after = tomllib.loads(good.data.decode()), tomllib.loads(out.data.decode())
    assert after.pop("full_control") is True and after.pop("expires") == TODAY + timedelta(days=90)
    assert after.pop("latch") == {"mode": "recover", "max_recoveries_per_day": 6, "reboot_open_app": False}
    assert after.pop("proofs") == {"consoles": ["n1", "n2", "o1"], "rows": ROWS}
    kept = ("expires", "latch", "proofs", "tools", "titles")  # tools and titles are widened: the test below
    assert after.pop("tools").keys() == before["tools"].keys() and after.pop("titles").keys() == before["titles"].keys()
    assert after == {key: value for key, value in before.items() if key not in kept}
    with_fourth = sign.full(good, {**ROWS, "SN-B9": {"date": TODAY, "build": 7}}, 90, today=TODAY)
    assert tomllib.loads(with_fourth.data.decode())["latch"]["reboot_open_app"] is True


@pytest.mark.parametrize("fourth", [False, True])
def test_full_writes_the_widest_values_the_switches_can_be_moved_to(good, fourth):
    """Red when a tool switch or an app line stays as the draft has it, or one that needs test rows is on without them."""
    rows = {**ROWS, "SN-B9": {"date": TODAY, "build": 7}} if fourth else ROWS
    out = sign.full(good, rows, 90, today=TODAY)
    assert out.ok
    policy = pol.parse_policy(out.data.decode(), today=TODAY)  # it loads
    before = tomllib.loads(good.data.decode())
    assert not all(before["tools"].values())  # the draft alone does not have them all
    assert {key for key, on in policy.tools.items() if not on} == {"debugger_own", "wireless_off"}
    assert all(title.install_uncommitted for title in policy.titles.values())
    assert [title.chats_may_save for title in policy.titles.values()] == [bool(t.save_folder) for t in policy.titles.values()]
    assert any(title.chats_may_save for title in policy.titles.values())
    assert policy.latch.reboot_open_app is fourth
    for name, title in tomllib.loads(out.data.decode())["titles"].items():
        assert all(title[key] == value for key, value in before["titles"][name].items() if key in ("title_ids", "save_folder"))


def test_full_turns_a_switch_with_rows_on_when_all_its_rows_passed(good):
    """Red when the debugger or Wi-Fi off stays off with every row there."""
    names = [*ROWS, *pol.REQUIRED_ROWS["debugger_own"], *pol.REQUIRED_ROWS["wireless_off"]]
    out = sign.full(good, {name: {"date": TODAY, "build": 7} for name in names}, 90, today=TODAY)
    policy = pol.parse_policy(out.data.decode(), today=TODAY)
    assert policy.tools["debugger_own"] and policy.tools["wireless_off"]


def test_full_refuses_more_than_90_days_and_a_draft_that_was_not_accepted(good):
    """Red when either gives bytes."""
    assert not sign.full(good, ROWS, 91, today=TODAY).ok
    assert not sign.full(sign.Checked(False, ("no",)), ROWS, 30, today=TODAY).ok


# ----------------------------------------------------------------------------------------------- one off file (ruling 8)
class LoaderFs(Fs):
    """The loader's view of the root step's files: this user's append-only flag stands for root's."""

    def lstat(self, path):
        if path != pol.OFF_PATH:
            return super().lstat(path)
        info = os.lstat(path)
        return SimpleNamespace(st_uid=0, st_mode=info.st_mode, st_size=info.st_size,
                               st_flags=stat.SF_APPEND if info.st_flags & sign.OFF_FLAG else 0)


@needs_mac
def test_on_and_off_through_the_root_step_are_what_the_loader_reads(rules, good):
    """Red when the root step and the loader name different off files."""
    checked = sign.full(good, ROWS, 90, today=TODAY)
    assert sign.install(checked, run=real_osascript([]), fs=LoaderFs(), today=TODAY).code == "installed"
    assert pol.load_installed(today=TODAY, fs=LoaderFs()).full_control
    assert sign.off().code == "off"
    with pytest.raises(pol.PolicyError) as caught:
        pol.load_installed(today=TODAY, fs=LoaderFs())
    assert caught.value.code == "full_control_off"
    assert sign.install(checked, run=real_osascript([]), fs=LoaderFs(), today=TODAY).code == "installed"
    assert pol.load_installed(today=TODAY, fs=LoaderFs()).full_control
