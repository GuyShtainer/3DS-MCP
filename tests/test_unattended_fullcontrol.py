"""Full control, part B (FULL-CONTROL-ABC; GUI-SITTING-PLAN 1.1 to 1.5 and 8, rows B1 to B6). Every id is made up."""

from __future__ import annotations

import hashlib
import json
import stat
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import elf
from tests.fakes.guard import FakeGuard
from tests.test_unattended_installs import TID, make, policy_of, refused, sent  # noqa: F401 - fixtures
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.test_c10_scan import make_repo
from tests.test_unattended_policy import FIXTURE, TODAY, edit, installed_text
from threeds_mcp.install import daily_save, link_launch
from threeds_mcp.link import client as link
from threeds_mcp.link.frames import FsEntry
from threeds_mcp.manifests import ManifestRegistry
from threeds_mcp.manifests.accept import ACCEPTED_FILE
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.standing.log import StandingLog
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio

STOP_ROWS = ("STOP-KILL", "STOP-WIFI", "STOP-FRONT")


def with_full(text: str = FIXTURE, rows=STOP_ROWS) -> str:
    """``text`` with full control on and these proof rows added (the fixture's proofs are for console n1)."""
    lines = "".join(f'"{row}" = {{ date = 2027-01-10, build = 5004 }}\n' for row in rows)
    return "full_control = true\n" + edit("[proofs.rows]", "[proofs.rows]", text) + lines


# ---- B1: proofs and console ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("left_out", STOP_ROWS)
def test_b1_full_control_without_every_stop_row_is_refused(left_out):
    with pytest.raises(pol.PolicyError) as caught:
        pol.parse_policy(with_full(rows=[r for r in STOP_ROWS if r != left_out]), today=TODAY, draft=True)
    assert caught.value.code == "proof_missing" and left_out in str(caught.value)


def test_b1_full_control_counts_only_for_the_proven_console():
    policy = pol.parse_policy(with_full(), today=TODAY, draft=True)
    assert pol.allows(policy, "n1", "full_control") and not pol.allows(policy, "o1", "full_control")
    plain = pol.parse_policy(FIXTURE, today=TODAY, draft=True)
    assert not plain.full_control and not pol.allows(plain, "n1", "full_control")
    title = plain.titles["fake-app"]
    assert not title.install_uncommitted and not title.chats_may_save  # off when absent
    lines = pol.describe(policy)
    assert "Full control: yes" in lines and "Full control: yes" not in pol.describe(plain)


# ---- B2: the off file is one-way -------------------------------------------------------------------------------------------------
class Fs:
    """The installed file and its folders safe; ``off`` is the off file's stat, None for a missing one."""

    def __init__(self, text: str, off) -> None:
        self.text, self.off, self.looked = text, off, []

    def lstat(self, path):
        self.looked.append(path)
        if path == pol.OFF_PATH:
            if self.off is None:
                raise FileNotFoundError(str(path))
            return self.off
        kind = stat.S_IFREG | 0o644 if path == pol.POLICY_PATH else stat.S_IFDIR | 0o755
        return SimpleNamespace(st_uid=0, st_mode=kind)

    def read_bytes(self, path):
        return self.text.encode()


def off_file(*, uid=0, mode=stat.S_IFREG | 0o666, flags=stat.SF_APPEND, size=0):
    return SimpleNamespace(st_uid=uid, st_mode=mode, st_flags=flags, st_size=size)


@pytest.mark.parametrize("off", [None, off_file(size=1), off_file(flags=0), off_file(uid=501),
                                 off_file(mode=stat.S_IFLNK | 0o755), off_file(mode=stat.S_IFDIR | 0o755)],
                         ids=["missing", "a-line", "no-flag", "not-roots", "link", "folder"])
def test_b2_only_an_empty_flagged_root_file_keeps_full_control(off):
    fs = Fs(with_full(installed_text()), off)
    with pytest.raises(pol.PolicyError) as caught:
        pol.load_installed(today=TODAY, fs=fs)
    assert caught.value.code == "full_control_off"


def test_b2_the_good_off_file_loads_and_plain_rules_never_look():
    text = with_full(installed_text())
    policy, data = pol.load_installed_with_bytes(today=TODAY, fs=Fs(text, off_file()))
    assert policy.full_control and data == text.encode()
    plain = Fs(installed_text(), None)
    assert not pol.load_installed(today=TODAY, fs=plain).full_control and pol.OFF_PATH not in plain.looked


# ---- B4: install by rule ---------------------------------------------------------------------------------------------------------
def full_policy(*, uncommitted: bool = False, console: str = "n1") -> pol.Policy:
    base = policy_of()
    rows = {row: pol.ProofRow(TODAY, 5004) for row in STOP_ROWS}
    titles = {"app1": replace(base.titles["app1"], install_uncommitted=uncommitted)}
    return replace(base, titles=titles, full_control=True, proofs=pol.Proofs((console,), rows))


def dirty_build(t, **kw) -> str:
    path = t.build(**kw)
    record = t.repo / "build-record.json"
    record.write_text(record.read_text().replace('"dirty": false', '"dirty": true'))
    return path


async def test_b4_an_uncommitted_build_with_an_unnamed_find_installs_and_is_logged(make, sent):
    t = make()
    t.policy = full_policy(uncommitted=True)
    path = dirty_build(t, image=elf(services=("am:u",)))
    text = await t.install(path)
    assert text.startswith("OK"), text
    digest = hashlib.sha256(open(path, "rb").read()).hexdigest()[:12]
    assert [(line["class"], line["grant"], line["digest12"]) for line in t.lines()] == [
        ("uncommitted", "full_control", digest), ("scan_finds", "full_control", digest), ("install_own", "policy", digest)]


@pytest.mark.parametrize(("policy", "reason"), [
    (full_policy(), "c10_untracked"),  # no install_uncommitted line
    (full_policy(uncommitted=True, console="o1"), "c10_untracked"),  # no proof for this console
    (replace(full_policy(uncommitted=True), full_control=False), "c10_untracked"),
], ids=["line-absent", "other-console", "no-full-control"])
async def test_b4_an_uncommitted_build_is_refused_without_both(make, sent, policy, reason):
    t = make()
    t.policy = policy
    text = await t.install(dirty_build(t))
    assert refused(text, reason), text
    assert sent.calls == [] and t.installed(TID) is None


async def test_b4_the_line_opens_no_other_check(make, sent):
    t = make()
    t.policy = full_policy(uncommitted=True)
    path = dirty_build(t)
    (t.repo / "build-record.json").unlink()
    assert refused(await t.install(path), "c10_untracked")
    assert sent.calls == []


@pytest.mark.parametrize(("image", "reason"), [
    (elf(words=(0x08750180,)), "c10_secure_value"),
], ids=["secure-value"])
async def test_b4_secure_value_stays_refused(make, sent, image, reason):
    t = make()
    t.policy = full_policy(uncommitted=True)
    text = await t.install(t.build(image=image))
    assert refused(text, reason), text
    assert sent.calls == []


async def test_b4_a_nand_find_stays_refused(make, sent, monkeypatch):
    from threeds_mcp.install import scan

    real = scan.scan_elf
    monkeypatch.setattr(scan, "scan_elf", lambda data: [*real(data), scan.Hit("nand", "made-up", ".text", 1)])
    t = make()
    t.policy = full_policy(uncommitted=True)
    text = await t.install(t.build())
    assert refused(text, "c10_scan_hit") and "cannot be allowed" in text, text
    assert sent.calls == []


# ---- B5: the person tools, and a chat's writes in a save folder -------------------------------------------------------------------
def board(policy: pol.Policy, tmp_path) -> SwitchBoard:
    return SwitchBoard(lambda: policy, lambda app: f"{TID:016X}", log_of=lambda console: StandingLog(tmp_path / "answers.log"))


@pytest.mark.parametrize("tool", ["n3ds_app_front", "n3ds_reboot"])
def test_b5_front_and_reboot_open_only_with_full_control(tmp_path, tool):
    assert board(full_policy(), tmp_path).check("n1", tool, {}) is None
    line = json.loads((tmp_path / "answers.log").read_text())
    assert (line["grant"], line["tool"], line["slot"]) == ("full_control", tool, "n1")
    for policy, console in ((policy_of(), "n1"), (full_policy(), "o1")):
        assert board(policy, tmp_path).check(console, tool, {}).reason is Reason.NEEDS_HUMAN


@pytest.mark.parametrize("tool", ["n3ds_kit_save", "n3ds_reset_to", "n3ds_3dsx_run", "n3ds_clock_set", "n3ds_power_off"])
def test_b5_the_other_person_tools_stay(tmp_path, tool):
    assert board(full_policy(), tmp_path).check("n1", tool, {}).reason is Reason.NEEDS_HUMAN


def test_t7_the_update_tool_needs_its_own_line_of_the_rules(tmp_path):
    """Red when full control alone, a yes, or a latch mode other than recover opens ``n3ds_module_update``."""
    allowed = replace(full_policy(), module_update="auto")
    allowed = replace(allowed, latch=replace(allowed.latch, mode="recover"))
    assert board(allowed, tmp_path).check("n1", "n3ds_module_update", {}) is None
    for policy, console in ((full_policy(), "n1"), (allowed, "o1"), (replace(allowed, full_control=False), "n1"),
                            (replace(allowed, latch=replace(allowed.latch, mode="human")), "n1")):
        got = board(policy, tmp_path).check(console, "n3ds_module_update", {}, asked=True)
        assert got.reason is Reason.MODULE_UPDATE_OFF, (console, got)

    def expired() -> pol.Policy:
        raise pol.PolicyError("expired", "the rules ran out")

    gone = SwitchBoard(expired, lambda app: f"{TID:016X}", log_of=lambda console: StandingLog(tmp_path / "answers.log"))
    assert gone.check("n1", "n3ds_module_update", {}).reason is Reason.MODULE_UPDATE_OFF


def test_b5_an_answer_that_cannot_be_logged_is_refused(tmp_path):
    (tmp_path / "answers.log").mkdir()
    assert board(full_policy(), tmp_path).check("n1", "n3ds_reboot", {}).reason is Reason.NEEDS_HUMAN


def saving_policy(chats_may_save: bool) -> pol.Policy:
    base = full_policy()
    title = replace(base.titles["app1"], save_folder="sdmc:/3ds/app1/save", chats_may_save=chats_may_save)
    return replace(base, titles={"app1": title})


WRITES = [("n3ds_put", {"path": "sdmc:/3ds/APP1/save/main.sav"}), ("n3ds_mkdir", {"path": "sdmc:/3ds/app1/save/x/"}),
          ("n3ds_tree_put", {"path": "sdmc:/3ds/app1/save"}), ("n3ds_rm", {"path": "sdmc:/3ds/app1", "recursive": True}),
          ("n3ds_rename", {"source": "sdmc:/3ds/other", "target": "sdmc:/3ds/app1/save/main.sav"}),
          ("n3ds_rename", {"source": "sdmc:/3ds", "target": "sdmc:/old"})]


@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_b5_a_chat_writes_in_a_save_folder_only_with_its_line(tmp_path, tool, args):
    assert board(saving_policy(False), tmp_path).check("n1", tool, args).reason is Reason.NEEDS_HUMAN
    assert board(saving_policy(True), tmp_path).check("n1", tool, args) is None


def test_b5_reads_and_writes_elsewhere_are_not_held(tmp_path):
    held = board(saving_policy(False), tmp_path)
    assert held.check("n1", "n3ds_get", {"path": "sdmc:/3ds/app1/save/main.sav"}) is None
    assert held.check("n1", "n3ds_put", {"path": "sdmc:/3ds/app1/save2"}) is None


# ---- B3: a manifest accepted by rule ---------------------------------------------------------------------------------------------
MANIFEST = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
writable = ["sdmc:/3ds/myapp/"]
logs = ["sdmc:/3ds/myapp/log.txt"]
symbols = ["g_frame"]
[symbol.g_frame]
address = "0x00121000"
size = 4
"""


def keeper_policy(*, app: str = "myapp", title_id: str = "000400000F3DE701", full: bool = True) -> pol.Policy:
    base = full_policy()
    return replace(base, titles={app: pol.Title((title_id,), "", ())}, full_control=full)


async def accept(tmp_path, policy: pol.Policy, text: str = MANIFEST):
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "myapp.toml").write_text(text)
    registry = ManifestRegistry(tmp_path / "state", load_policy=lambda: policy)
    guard = FakeGuard()

    async def nobody(question, tool):
        return ConfirmResult(False, "unattended")

    guard.confirm = nobody
    return registry, await registry.accept("myapp", guard)


async def test_b3_a_listed_app_under_full_control_is_accepted_and_marked(tmp_path):
    registry, outcome = await accept(tmp_path, keeper_policy())
    assert outcome.accepted and registry.names() == ["myapp"], outcome.reason
    record = json.loads((tmp_path / "state" / ACCEPTED_FILE).read_text())["manifests"]["myapp"]
    assert record["by"] == "full control"
    line = json.loads((tmp_path / "state" / "unattended-installs.log").read_text())
    assert (line["class"], line["grant"]) == ("manifest_accept", "full_control")


@pytest.mark.parametrize(("policy", "text"), [
    (keeper_policy(title_id="000400000F3DE702"), MANIFEST),
    (keeper_policy(app="other"), MANIFEST),
    (keeper_policy(), MANIFEST.replace('writable = ["sdmc:/3ds/myapp/"]', 'writable = ["sdmc:/3ds-mcp/myapp/"]')),
    (keeper_policy(full=False), MANIFEST),
], ids=["other-id", "other-name", "path-outside", "no-full-control"])
async def test_b3_everything_else_waits_for_a_person(tmp_path, policy, text):
    registry, outcome = await accept(tmp_path, policy, text)
    assert not outcome.accepted and outcome.needs_human and registry.names() == [], outcome.reason
    assert not (tmp_path / "state" / ACCEPTED_FILE).exists()


# ---- B6: the save copy before the day's first open -------------------------------------------------------------------------------
class Card:
    """A link whose card holds one save folder with a file and a sub-folder. ``broken`` names a path that cannot be read."""

    def __init__(self, broken: str = "") -> None:
        self.broken, self.lists, self.clock = broken, 0, SimpleNamespace(now=lambda: 0.0)


class CardOps:
    FILES = {"sdmc:/3ds/app1/save/main.sav": b"save-bytes", "sdmc:/3ds/app1/save/sub/b.bin": b"more"}

    def __init__(self, lk: Card) -> None:
        self.lk = lk

    def list(self, path, budget_s=None, max_entries=None):
        self.lk.lists += 1
        entries = {"sdmc:/3ds/app1/save": [FsEntry("main.sav", 10, False, 0), FsEntry("sub", 0, True, 0)],
                   "sdmc:/3ds/app1/save/sub": [FsEntry("b.bin", 4, False, 0)]}.get(path)  # fmt: skip
        if entries is None or path == self.lk.broken:
            return link.Settled(link.ResultKind.FAILED, "not_found", "test")
        return link.Settled(link.ResultKind.OK, "ok", "test", value=entries)

    def get(self, path, cap, budget_s=None):
        if path == self.lk.broken:
            return link.Settled(link.ResultKind.FAILED, "io", "test")
        return link.Settled(link.ResultKind.OK, "ok", "test", value=self.FILES[path])


class Session:
    def __init__(self, unattended: bool = True) -> None:
        self.unattended = unattended

    async def is_unattended(self) -> bool:
        return self.unattended

    @asynccontextmanager
    async def extra_time(self, limit_s):
        yield


@pytest.fixture
def card(monkeypatch):
    monkeypatch.setattr(daily_save, "FsOps", CardOps)
    return Card


def opener(lk: Card):
    async def one(session, tool, bit, call, effect):
        assert effect is None  # nothing on the console changes
        return call(lk, 30.0)

    return one


async def open_app(tmp_path, lk, *, policy=None, day: int = 15, session=None) -> None:
    await daily_save.copy_before_open(session or Session(), f"{TID:016X}", opener(lk), out_root=tmp_path,
                                      load=lambda: policy or saving_policy(False), today=lambda: date(2027, 1, day))  # fmt: skip


async def test_b6_one_whole_copy_a_day_and_the_last_seven_kept(tmp_path, card):
    lk = card()
    await open_app(tmp_path, lk)
    day = tmp_path / "n1" / "app1" / "2027-01-15"
    assert (day / "main.sav").read_bytes() == b"save-bytes" and (day / "sub" / "b.bin").read_bytes() == b"more"
    reads = lk.lists
    await open_app(tmp_path, lk)
    assert lk.lists == reads  # the same day: nothing is read again
    for later in range(16, 23):
        await open_app(tmp_path, lk, day=later)
    assert sorted(p.name for p in day.parent.iterdir()) == [f"2027-01-{d}" for d in range(15, 23)]  # and the oldest


def test_b6_no_empty_or_unchanged_copy_pushes_a_good_one_out(tmp_path):
    """Red when seven later days that hold nothing, or the same again, delete the last good save."""
    def made(day: int, data: bytes) -> str:
        folder = tmp_path / f"2027-01-{day:02d}"
        folder.mkdir()
        if data:
            (folder / "main.sav").write_bytes(data)
        return folder.name

    good = [made(1, b"first"), made(2, b"second"), made(3, b"third")]
    for day in range(4, 14):
        made(day, b"third")  # unchanged
    for day in range(14, 24):
        made(day, b"")  # gone from the card
    daily_save._prune(tmp_path, tmp_path / "2027-01-23")  # noqa: SLF001
    left = sorted(p.name for p in tmp_path.iterdir())
    assert set(good) <= set(left) and left[-7:] == [f"2027-01-{d}" for d in range(17, 24)] and len(left) == 10, left
    ahead = [made(day, b"d%d" % day) for day in range(24, 32)]  # dates the Mac's clock left ahead
    daily_save._prune(tmp_path, tmp_path / good[1])  # noqa: SLF001 - today's copy, older by name
    left = sorted(p.name for p in tmp_path.iterdir())
    assert good[0] in left and good[1] in left and ahead[-1] in left, left


@pytest.mark.parametrize("broken", ["sdmc:/3ds/app1/save", "sdmc:/3ds/app1/save/sub/b.bin"], ids=["no-folder", "a-file"])
async def test_b6_a_copy_that_fails_refuses_the_open_and_leaves_nothing(tmp_path, card, broken):
    with pytest.raises(Refused) as caught:
        await open_app(tmp_path, card(broken))
    assert caught.value.reason is Reason.POLICY_REFUSED
    assert list((tmp_path / "n1" / "app1").iterdir()) == []


async def test_b6_without_full_control_or_attended_nothing_is_read(tmp_path, card):
    lk = card()
    await open_app(tmp_path, lk, policy=policy_of())
    await open_app(tmp_path, lk, session=Session(unattended=False))
    assert lk.lists == 0 and list(tmp_path.iterdir()) == []


async def test_b6_a_chat_that_may_save_needs_a_named_folder(tmp_path, card):
    base = saving_policy(True)
    policy = replace(base, titles={"app1": replace(base.titles["app1"], save_folder="")})
    with pytest.raises(Refused):
        await open_app(tmp_path, card(), policy=policy)


async def test_b6_the_launch_hook_takes_the_copy_before_the_launch_frame(monkeypatch):
    order: list[str] = []

    async def copy(session, title_id_hex, one):
        order.append("copy")
        raise Refused(Reason.POLICY_REFUSED, "no copy")

    monkeypatch.setattr(link_launch, "copy_before_open", copy)

    class Runner:
        async def decide(self, *args, **kw):
            order.append("link")

    with pytest.raises(Refused):
        await link_launch.build_link_hooks(Runner()).launch_app(Session(), f"{TID:016X}", False)
    assert order == ["copy"]
