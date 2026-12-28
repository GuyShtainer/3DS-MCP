"""Install and delete by the policy, with nobody at the guard window (brief UN-U2a-1; UNATTENDED-PLAN 6.1 rows C1, C2, C3, C7).

Each test names the change that must turn it red. Every id is made up; "nothing sent" is read from a spy on the link's
install and delete calls. The rig is the small one of ``tests/link/test_m7_2.py`` with a keeper's status and a policy.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.cia import make_cia, sd_title
from tests.fakes.elfgen import elf
from tests.fakes.screens import make_screen_rig
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link._shared import KEY as FAKE_KEY
from tests.link.test_m6c import open_link
from tests.link.test_routing import CAPS_ALL, anyio_backend, det  # noqa: F401 - fixtures
from tests.link.waitclock import WaitClock
from tests.test_c10_scan import git_ok, make_repo
from tests.test_unattended_policy import FIXTURE, TODAY
from threeds_mcp.config import state_dir
from threeds_mcp.install import scan
from threeds_mcp.install.confirm import InstallConfirms
from threeds_mcp.install.link_install import LinkTitles
from threeds_mcp.install.link_tools import TitleManifest, build_link_title_tools
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import CAP_ARM
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.standing.log import StandingLog
from threeds_mcp.testapp import TEST_APP_TITLE_ID, own_checkout
from threeds_mcp.unattended import installs
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio

TID = sd_title(1)
OTHER = sd_title(5)
APPS = {"app1": TID, "app2": OTHER}
TID_TEXT = f"{TID:016X}"
OWNED = f"{TID_TEXT}:2:5000:o"
FOREIGN = f"{TID_TEXT}:2:5000"
NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)


def policy_of(*, scan_ok: tuple[str, ...] = (), title_ids: tuple[str, ...] = (TID_TEXT,), app: str = "app1") -> pol.Policy:
    """The example policy of UN-U0a, with one app of ours in place of its app."""
    base = pol.parse_policy(FIXTURE, today=TODAY, draft=True)
    return replace(base, titles={app: pol.Title(title_ids, "", scan_ok)})


def open_switches() -> SimpleNamespace:
    """The gate's own switches, all passing: they are tests/test_unattended_switches.py's, not these rows'."""

    async def first_setup(*args):
        return None

    return SimpleNamespace(check=lambda *args: None, check_switch=lambda *args: None, first_setup=first_setup)


class Rig:
    """The title tools through the real gate against ``fakeconsole --titles``, under a keeper's status."""

    def __init__(self, fake, directory: Path, work: Path, *options: str, unattended: bool = True, load=None,
                 no_policy: bool = False, log_path: Path | None = None) -> None:  # fmt: skip
        self.fake = fake("--titles", "--delete-setting", "2", *options)
        caps = CAPS_ALL & ~(1 << CAP_ARM)
        table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
        table.refresh()
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port)
        self.links: list[link.Link] = []

        def factory(t):
            lk = link.Link(t, clock=WaitClock(5.0), io_timeout=10.0)
            self.links.append(lk)
            return lk

        runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=factory)
        self.work = work
        self.repo = work / "repo"
        self.repo.mkdir()
        self.policy = policy_of()
        self.log = log_path or directory / "unattended-installs.log"
        self.confirms = InstallConfirms(directory)
        judge = installs.InstallPolicy(load or (lambda: self.policy), StandingLog(self.log), git=git_ok, clock=lambda: NOW)
        self.rig = make_screen_rig(directory, extra_specs=build_link_title_tools(
            runner, SimpleNamespace(), confirms=self.confirms, policy=None if no_policy else judge,
            manifest_of=lambda app: TitleManifest(app, APPS[app], "title_list", f"digest-{app}", 0, str(self.repo))))
        if unattended:
            self.rig.harness.gate.switches = open_switches()
            guard = self.rig.guard
            guard.mode, guard.lease_s, guard.refused, guard.parks = "unattended", None, {"n1": ""}, {}

    def build(self, *, name: str = "a.cia", tid: int = TID, image: bytes | None = None, cia: bytes | None = None) -> str:
        """A committed, recorded build: the .cia, its ELF and the build record in the repo."""
        data = cia if cia is not None else make_cia(tid, pad=1000)
        make_repo(self.repo, image=image, sha=hashlib.sha256(data).hexdigest())
        path = self.work / name
        path.write_bytes(data)
        return str(path)

    async def install(self, path: str, app: str = "app1", **kw) -> str:
        return await self.rig.text("n3ds_title_install", path=path, app=app, **kw)

    async def delete(self, tid: int = TID) -> str:
        return await self.rig.text("n3ds_title_delete", title_id=f"{tid:016X}")

    def lines(self) -> list[dict]:
        if not self.log.is_file():
            return []
        return [json.loads(row) for row in self.log.read_text().splitlines()]

    def installed(self, tid: int = TID):
        return LinkTitles(open_link(self.fake)).list().value.find(tid)


@pytest.fixture
def sent(monkeypatch):
    """Every install and delete the link was asked for, with the log's line count at that moment."""
    calls: list[tuple[str, int]] = []
    logs: list[Path] = []

    def spy(name):
        real = getattr(LinkTitles, name)

        def call(self, *args, **kw):
            count = sum(len(path.read_text().splitlines()) for path in logs if path.is_file())
            calls.append((name, count))
            return real(self, *args, **kw)

        monkeypatch.setattr(LinkTitles, name, call)

    spy("install")
    spy("delete")
    return SimpleNamespace(calls=calls, logs=logs)


@pytest.fixture
def make(fake, isolated_env, tmp_path, sent):
    def build(*options, **kw) -> Rig:
        rig = Rig(fake, state_dir(), tmp_path, *options, **kw)
        sent.logs.append(rig.log)
        return rig

    return build


def refused(text: str, reason: str) -> bool:
    return text.startswith(f"REFUSED {reason}")


# ---- C1: installs with no question, the line first ------------------------------------------------------------------------------
async def test_c1_a_listed_app_installs_with_no_question_and_the_line_is_written_first(make, sent):
    """Red when the line is written after the send, or a yes is recorded."""
    t = make()
    t.policy = policy_of(scan_ok=("service am:u",))
    path = t.build(image=elf(services=("am:u",)))
    text = await t.install(path)
    assert text.startswith("OK"), text
    assert sent.calls == [("install", 1)]  # the line was there when the install was asked for
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
    assert t.lines() == [{"class": "install_own", "digest12": digest, "grant": "policy", "slot": "n1", "time": "2027-01-15T12:00:00Z",
                          "tool": "n3ds_title_install", "verdict": "auto-yes"}]  # fmt: skip
    assert t.rig.guard.confirms == [] and not t.confirms.has("link", "digest-app1", TID)
    assert t.installed().owned


async def test_c1b_a_log_that_cannot_be_written_sends_nothing(make, sent, tmp_path):
    """Red when the write's error is swallowed."""
    (tmp_path / "a-folder").mkdir()
    t = make(log_path=tmp_path / "a-folder")
    text = await t.install(t.build())
    assert refused(text, "needs_human") and "install log could not be written" in text, text
    assert sent.calls == [] and t.installed() is None


@pytest.mark.parametrize("mode", ["own", "any"])
async def test_c1c_an_update_of_our_own_copy_replaces_it(make, sent, mode):
    """Red when an owned copy is read as foreign."""
    t = make("--title", OWNED)
    text = await t.install(t.build(), replace=mode)
    assert text.startswith("OK") and '"replaced": true' in text and "delete any" not in text, text
    assert [name for name, _ in sent.calls] == ["install"] and t.rig.guard.confirms == []


async def test_c1d_replace_never_still_refuses_an_installed_title(make, sent):
    """Red when the keeper's path ignores ``replace``."""
    t = make("--title", OWNED)
    text = await t.install(t.build(), replace="never")
    assert refused(text, "title_exists") and sent.calls == [] and t.lines() == [], text


# ---- C2, C3, the policy itself ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["own", "any"])
async def test_c2_a_foreign_title_needs_a_person_to_adopt_it(make, sent, mode):
    """Red when either value falls through to the question, or ``own`` keeps answering not_owned."""
    t = make("--title", FOREIGN)
    text = await t.install(t.build(), replace=mode)
    assert refused(text, "needs_adopt") and "delete the old copy once at the console" in text, text
    assert sent.calls == [] and t.rig.guard.confirms == [] and t.lines() == []


@pytest.mark.parametrize("what", ["another title id", "an app not listed"])
async def test_c3_what_the_policy_does_not_list_is_refused_before_the_link(make, sent, what):
    """Red when only the name is checked."""
    t = make()
    t.policy = policy_of(title_ids=(f"{OTHER:016X}",)) if what == "another title id" else policy_of(app="app2")
    text = await t.install(t.build())
    assert refused(text, "needs_human") and TID_TEXT not in text, text
    assert ("title id is not in the policy's list" in text) is (what == "another title id")
    assert t.links == [] and sent.calls == []


async def test_pol_a_policy_that_does_not_load_refuses(make, sent):
    """Red when the error passes as "listed"."""

    def load():
        raise pol.PolicyError("expired", "expires: that day has passed")

    t = make(load=load)
    text = await t.install(t.build())
    assert refused(text, "policy_refused") and "expired: expires" in text, text
    assert t.links == [] and sent.calls == []


@pytest.mark.parametrize("tool", ["install", "delete"])
async def test_pol_a_server_with_no_install_policy_refuses(make, sent, tool):
    """Red when a missing policy object lets the call go on."""
    t = make("--title", OWNED, no_policy=True)
    text = await (t.install(t.build()) if tool == "install" else t.delete())
    assert refused(text, "policy_refused"), text
    assert t.links == [] and sent.calls == []


# ---- C7: the scan -----------------------------------------------------------------------------------------------------------
def nothing_went(t: Rig, sent) -> bool:
    return t.links == [] and sent.calls == [] and t.lines() == []


async def test_c7a_a_build_with_no_record_is_untracked(make, sent):
    """Red when the scan is skipped."""
    t = make()
    path = t.build()
    (t.repo / "build-record.json").unlink()
    text = await t.install(path)
    assert refused(text, "c10_untracked") and "build-record.json" in text and nothing_went(t, sent), text


async def test_c7b_a_find_the_policy_does_not_name_is_refused_with_the_line_to_paste(make, sent):
    """Red when the finds are only counted."""
    t = make()
    t.policy = policy_of(scan_ok=("service cfg:s",))
    text = await t.install(t.build(image=elf(services=("cfg:s", "am:u"))))
    assert refused(text, "c10_scan_hit") and "for this app: service am:u." in text, text
    assert 'scan_ok = [\\"service am:u\\", \\"service cfg:s\\"]' in text or 'scan_ok = ["service am:u", "service cfg:s"]' in text, text
    assert "cannot be allowed" not in text and nothing_went(t, sent)


async def test_c7n_a_nand_find_cannot_be_named(make, sent):
    """Red when a kind that no list can hold is looked up in the list."""
    image = elf(words=(0x1234567D,))
    find = next(f"{h.kind} {h.name}" for h in scan.scan_elf(image) if h.kind == "nand")
    t = make()
    t.policy = policy_of(scan_ok=(find,))  # built by hand: parse_policy refuses it
    text = await t.install(t.build(image=image))
    assert refused(text, "c10_scan_hit") and "cannot be allowed; a person installs it at the guard window" in text, text
    assert "scan_ok = [" not in text and nothing_went(t, sent)


async def test_c7c_the_cias_own_service_list_is_read_whatever_the_file_is_called(make, sent):
    """Red when ``scan_cia_services`` is left to ``vet`` (which reads it only for a name ending in .cia)."""
    cia = bytearray(make_cia(TID))
    exheader = cia.index(b"NCCH") - 0x100 + 0x200
    cia[exheader + 0x250 : exheader + 0x258] = b"am:u".ljust(8, b"\0")
    t = make()
    text = await t.install(t.build(name="a.bin", cia=bytes(cia)))
    assert refused(text, "c10_scan_hit") and "service am:u" in text and nothing_went(t, sent), text


async def test_c7d_a_save_id_find_is_never_opened_by_a_list(make, sent):
    """Red when the list is looked at first."""
    image = elf(words=(0x08750180,))
    finds = tuple(f"{h.kind} {h.name}" for h in scan.scan_elf(image))
    t = make()
    t.policy = policy_of(scan_ok=finds)
    text = await t.install(t.build(image=image))
    assert finds and refused(text, "c10_secure_value") and nothing_went(t, sent), text


async def test_c7e_a_file_that_changed_between_the_two_reads_is_untracked(make, sent, monkeypatch):
    """Red when the comparison goes."""
    real = scan.vet
    monkeypatch.setattr(scan, "vet", lambda *a, **kw: replace(real(*a, **kw), data=b"another build"))
    t = make()
    text = await t.install(t.build())
    assert refused(text, "c10_untracked") and "changed while it was checked" in text and nothing_went(t, sent), text


async def test_c7f_an_elf_that_is_not_the_recorded_one_is_untracked(make, sent):
    """Red when ``elf_sha256`` is not compared."""
    t = make()
    path = t.build()
    record = json.loads((t.repo / "build-record.json").read_text())
    (t.repo / "build-record.json").write_text(json.dumps(record | {"elf_sha256": "0" * 64}))
    text = await t.install(path)
    assert refused(text, "c10_untracked") and "not the recorded build" in text and nothing_went(t, sent), text


async def test_c7g_a_relative_repo_line_is_under_the_config_folder(isolated_env, tmp_path, monkeypatch):
    """Red when a relative line is read against the working folder."""
    seen = []
    monkeypatch.setattr(scan, "vet", lambda binary, repo, **kw: seen.append(repo) or (_ for _ in ()).throw(scan.Untracked("x")))
    judge = installs.InstallPolicy(policy_of, StandingLog(tmp_path / "log"))
    with pytest.raises(installs.InstallRefused):
        judge.check_scan(policy_of().titles["app1"], "app1", tmp_path / "a.cia", b"", "projects/app1")
    with pytest.raises(installs.InstallRefused) as none:
        judge.check_scan(policy_of().titles["app1"], "app1", tmp_path / "a.cia", b"", "")
    from threeds_mcp import config

    assert seen == [config.config_dir() / "projects/app1"] and "no repo line" in none.value.text


# ---- the slot when the list is cut, delete, the question, the window ----------------------------------------------------------
FULL = ("--title-fill", "600", "--am-scan-cap", "512")


@pytest.mark.parametrize("tool", ["install", "delete"])
async def test_list_a_title_missing_from_a_cut_list_needs_a_person(make, sent, monkeypatch, tool):
    """Red when "not in the list" is read as "absent" (or a delete asks)."""
    far = sd_title(0x900)  # past the filler titles' ids
    monkeypatch.setitem(APPS, "app1", far)
    t = make(*FULL)
    t.policy = policy_of(title_ids=(f"{far:016X}",))
    text = await (t.install(t.build(tid=far)) if tool == "install" else t.delete(far))
    assert refused(text, "needs_human") and "can be incomplete" in text, text
    assert sent.calls == [] and t.rig.guard.confirms == [] and t.lines() == []


async def test_del_an_owned_title_is_deleted_after_its_line(make, sent):
    """Red when the line is written after the send, or not at all."""
    t = make("--title", OWNED)
    text = await t.delete()
    assert text.startswith("OK") and sent.calls == [("delete", 1)] and t.rig.guard.confirms == [], text
    digest = hashlib.sha256(TID_TEXT.encode()).hexdigest()[:12]
    assert [(row["class"], row["digest12"], row["tool"], row["slot"]) for row in t.lines()] == [
        ("delete_own", digest, "n3ds_title_delete", "n1")]  # fmt: skip


async def test_del_a_delete_whose_line_cannot_be_written_sends_nothing(make, sent, tmp_path):
    """Red when the write's error is swallowed."""
    (tmp_path / "a-folder").mkdir()
    t = make("--title", OWNED, log_path=tmp_path / "a-folder")
    text = await t.delete()
    assert refused(text, "needs_human") and sent.calls == [] and t.installed() is not None, text


async def test_del_a_foreign_title_is_not_deleted_and_nobody_is_asked(make, sent):
    """Red when the foreign one asks."""
    t = make("--title", FOREIGN)
    text = await t.delete()
    assert refused(text, "needs_adopt") and sent.calls == [] and t.rig.guard.confirms == [] and t.lines() == [], text


async def test_ask_a_keeper_that_took_over_mid_call_is_nobody_at_the_window(make, sent):
    """Red when the keeper's answer is read as a person's no."""
    t = make("--title", FOREIGN, unattended=False)

    async def keeper(question, tool):
        return ConfirmResult(False, "unattended")

    t.rig.guard.confirm = keeper
    text = await t.delete()
    assert refused(text, "needs_human") and "nobody is at the guard window" in text and sent.calls == [], text


@pytest.mark.parametrize(("reason", "expected", "said"), [
    ("[Errno 61] Connection refused", "needs_confirm", "the guard did not answer"),
    ("no", "answered_no", "the human did not say yes"),
    ("key n", "answered_no", "the human did not say yes"),
])  # fmt: skip
async def test_ask_a_guard_that_is_gone_is_not_a_persons_no(make, sent, reason, expected, said):
    """Red when every no is read as a person's: the model would be told that the human refused."""
    t = make("--title", FOREIGN, unattended=False)

    async def answer(question, tool):
        return ConfirmResult(False, reason)

    t.rig.guard.confirm = answer
    for _ in range(2):
        text = await t.delete()
        assert refused(text, expected) and said in text, text
    assert sent.calls == []


async def test_win_with_a_window_the_question_and_its_words_are_as_before(make, sent):
    """Red when the mode is not read: ``load`` must never be called."""

    def load():
        raise AssertionError("a window's install never reads the policy")

    t = make(unattended=False, load=load)
    text = await t.install(t.build())
    assert text.startswith("OK"), text
    [(question, tool)] = t.rig.guard.confirms
    assert tool == "n3ds_title_install" and question.startswith(f"Install app1 ({TID_TEXT}) through the link?")
    assert question.endswith("Install? y/N") and t.confirms.has("link", "digest-app1", TID) and t.lines() == []


# ---- the real check: the switch board and the delete setting read over the link -----------------------------------------------
@pytest.fixture
def real_check(make, monkeypatch):
    """A rig whose gate asks a real ``SwitchBoard``, which reads the delete setting through the real reader."""
    module = sys.modules[__name__]
    runners: list[LinkRunner] = []
    reads: list[str | None] = []  # one entry per STATUS asked for by the reader
    inside: list[bool] = []
    real_tools, real_setting, real_status = build_link_title_tools, ArmLink.delete_setting, link.LinkClient.status_info

    def tools(runner, *args, **kw):
        runners.append(runner)
        return real_tools(runner, *args, **kw)

    def status_info(client, *args, **kw):
        got = real_status(client, *args, **kw)
        if inside:
            reads.append(got.delete_setting)
        return got

    async def delete_setting(arm, session):
        inside.append(True)
        try:
            return await real_setting(arm, session)
        finally:
            inside.clear()

    monkeypatch.setattr(module, "build_link_title_tools", tools)
    monkeypatch.setattr(module, "CAP_ARM", 60)  # the rig leaves ARM out of the capabilities; the reader needs it
    monkeypatch.setattr(link.LinkClient, "status_info", status_info)
    monkeypatch.setattr(ArmLink, "delete_setting", delete_setting)

    def build(*options) -> Rig:
        t = make("--arm", *options)
        gate = t.rig.harness.gate
        gate.switches = SwitchBoard(lambda: t.policy, {"app1": TID_TEXT}.get)
        gate.arm_link = ArmLink(runners[-1])
        return t

    return SimpleNamespace(build=build, reads=reads)


async def test_c1r_the_real_check_reads_the_setting_once_and_installs(real_check, sent):
    """Red when the reader answers without asking the console."""
    t = real_check.build("--delete-setting", "1")
    text = await t.install(t.build())
    assert text.startswith("OK"), text
    assert real_check.reads == ["own"] and sent.calls == [("install", 1)]


@pytest.mark.parametrize("tool", ["install", "delete"])
@pytest.mark.parametrize("setting", ["0", "1", "2", "unreadable"])
async def test_first_setup_only_the_delete_setting_own_lets_an_install_or_a_delete_go_on(real_check, sent, monkeypatch, tool, setting):
    """Red when another value counts as own, or a setting that cannot be read lets the call go on."""
    held = () if tool == "install" else ("--title", OWNED)
    t = real_check.build("--delete-setting", "1" if setting == "unreadable" else setting, *held)
    if setting == "unreadable":

        async def nothing(session):
            return None

        monkeypatch.setattr(t.rig.harness.gate.arm_link, "delete_setting", nothing)
    text = await (t.install(t.build()) if tool == "install" else t.delete())
    if setting == "1":
        assert text.startswith("OK") and [name for name, _ in sent.calls] == [tool], text
    else:
        assert refused(text, "first_setup_missing") and "delete setting" in text, text
        assert sent.calls == [] and t.lines() == []
        assert (t.installed() is None) == (tool == "install")


# ---- the wiring -------------------------------------------------------------------------------------------------------------
def test_wiring_hands_in_the_policy_the_log_and_the_repo_line(isolated_env, monkeypatch):
    """Red when the server is built without them: every keeper install would then be refused."""
    from tests.test_wiring_app import wire, write_calibration
    from threeds_mcp.server import wiring

    got = {}
    real = wiring.build_link_title_tools
    monkeypatch.setattr(wiring, "build_link_title_tools", lambda *a, **kw: got.update(kw) or real(*a, **kw))
    write_calibration("")
    wire()
    got["policy"].write_line("install_own", "ab" * 32, "n3ds_title_install", "n1")
    assert (state_dir() / "unattended-installs.log").is_file()
    manifest = SimpleNamespace(title_id=TID_TEXT, install_proof="title_list", save_size=0, repo="/made/up")
    manifests = SimpleNamespace(get=lambda app: manifest, widening_digest=lambda app: "d")
    assert wiring._title_manifest(manifests, "app1").repo == "/made/up"  # noqa: SLF001


def test_wiring_gives_the_test_app_without_a_repo_line_the_checkout():
    """UN-FC2 R2. Red when the wiring passes ``manifest.repo``: every keeper install of the test app is then refused."""
    from threeds_mcp.server import wiring

    manifest = SimpleNamespace(title_id=TEST_APP_TITLE_ID, install_proof="title_list", save_size=0, repo="")
    manifests = SimpleNamespace(get=lambda app: manifest, widening_digest=lambda app: "d")
    assert wiring._title_manifest(manifests, "app1").repo == str(own_checkout())  # noqa: SLF001
