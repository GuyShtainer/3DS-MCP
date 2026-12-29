"""Full control, part B (FULL-CONTROL-ABC; GUI-SITTING-PLAN 1.1 to 1.5 and 8, rows B1 to B6). Every id is made up."""

from __future__ import annotations

import hashlib
import stat
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import elf
from tests.test_unattended_installs import TID, make, policy_of, refused, sent  # noqa: F401 - fixtures
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.test_c10_scan import make_repo
from tests.test_unattended_policy import FIXTURE, TODAY, edit, installed_text
from threeds_mcp.unattended import policy as pol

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
