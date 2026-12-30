"""AU4d: ``autoupdate.run_flow`` against the console's own module code (``fakeconsole_au``: the trial switch on, no launch), one run
per option of the fake. The Mac side is real (a real ``link.Link`` over loopback, the real ledger, the real guards); only the console
is the fake. Throwaway keys, loopback only, a scaled clock."""

from __future__ import annotations

import hashlib
import io
import json
import time
from collections import Counter

import pytest

from tests.link._shared import KEY
from tests.rosalina.test_cxi import CAP
from tests.rosalina.test_install import pinned_cap  # noqa: F401 - autouse
from tests.rosalina.test_update import staged_build
from threeds_mcp import config
from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.fsops import FsOps, settle_by_stat
from threeds_mcp.rosalina import autoupdate, install, updatecmds
from threeds_mcp.rosalina.ledger import BuildRow, LedgerStore
from threeds_mcp.link.frames import TrialResult, TrialState
from threeds_mcp.server import latchfiles

FAKE_KEY_HEX = "1122334455667788" + "0" * 48  # the fake's own frozen key (host Makefile: MCP_FROZEN_KEY_A and _B), then zeros to 64 digits
# Real time on purpose: the fake is a process of its own whose trial timer runs on real time (times SPEED), so the Mac's clock must run on
# the same time line. A ``WaitClock`` counts only the client's waits and would drift from it, faster on a quiet Mac and slower on a busy one.
pytestmark = pytest.mark.real_time

SPEED = 100  # the fake's clock and the Mac's clock run 100 times faster than real time
OLD_BUILD, NEW_BUILD = 5, 6
FAKE_OPTIONS = ("--max-conns", "20", "--idle-s", "3", "--titles", "--arm")  # --titles: only with it does the fake show its permissions byte (3); --arm: else ARM is UNSUPPORTED


class Recorder:
    """The neutral step of the link: counts the disarms the run sends."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return 3


class Au:
    """One run of the update flow against one fake console."""

    def __init__(self, fake_au, tmp_path, *options: str, speed: int = SPEED, key: str = FAKE_KEY_HEX, build_key: str | None = None) -> None:
        self.fake = fake_au("--build", str(OLD_BUILD), "--fake-clock", str(speed), *FAKE_OPTIONS, *options)
        self.neutral = Recorder()
        self.target = link.LinkTarget("127.0.0.1", KEY, self.fake.port)
        self.lk = link.Link(self.target, clock=link.Clock(float(speed)), io_timeout=10.0, neutral_step=self.neutral)
        self.store = LedgerStore(config.console_state_dir())
        self.sent: Counter[str] = Counter()  # frames the Mac sent that change the console, counted on the Mac side (the fake keeps no frame log)
        self.said: list[str] = []
        self.asked: list[tuple[int, int]] = []
        self.build = self._build(tmp_path / "build", build_key or key)
        self._seed_ledger(key)

    @staticmethod
    def _build(directory, key: str) -> install.Build:
        directory.mkdir(parents=True, exist_ok=True)
        data = staged_build(number=NEW_BUILD)
        (directory / "rosalina-debug-auto-pack.cxi").write_bytes(data)
        manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": CAP, "build_number": NEW_BUILD,
                    "debug_switches": ["MCP_AUTO_UPDATE"], "pack": "x", "debug_set": "auto", "host_tests": "ran", "link_tests": "ran",
                    "source_commit": "abc123", "tree_clean": "yes", "frozen_missing": [], "frozen_key": key}
        (directory / "MANIFEST-debug-auto-pack.json").write_text(json.dumps(manifest), encoding="utf-8")
        return install.load_build(directory, False, "auto-pack")

    def _seed_ledger(self, key: str) -> None:
        """The ledger's ``running`` row from the fake's own first STATUS: its four sha bytes, then zeros."""
        status = FsOps(self.lk).status().value
        self.first_sha4 = status.running_sha4
        self.store.add_running(BuildRow(OLD_BUILD, self.first_sha4.hex() + "0" * 56, key, "auto-pack", 1.0))

    def wait_uptime(self, seconds: int = 130) -> None:
        """The guard wants 130 s of uptime; at this speed that is about 1.3 s of real time."""
        fs = FsOps(self.lk)
        end = time.monotonic() + 30.0
        while time.monotonic() < end:
            got = fs.status()
            if got.kind is ResultKind.OK and got.value.uptime_s >= seconds:
                return
            time.sleep(0.2)
        pytest.fail("the fake's uptime never reached the guard's minimum")

    def run(self, *, sitting: bool = False, no_commit: bool = False) -> autoupdate.Outcome:
        def confirm(old, new):
            self.asked.append((old.build, new.build))
            return True

        return autoupdate.run_flow(self.lk, self.build, self.store, sitting=sitting, no_commit=no_commit, confirm=confirm,
                                   say=self.said.append, now=time.time)

    def latch(self):
        return latchfiles.read_latch(config.console_state_dir())

    def close(self) -> None:
        self.lk.close()


@pytest.fixture
def au(fake_au, tmp_path, monkeypatch):
    made: list[Au] = []

    def make(*options: str, **kw) -> Au:
        item = Au(fake_au, tmp_path, *options, **kw)
        made.append(item)
        return item

    real_send, real_stage, real_reboot = FsOps._trial_send, FsOps.self_update, link.Link.reboot

    def count_send(self, name, *args, **kw):
        for item in made:
            if item.lk is self.link:
                item.sent[name] += 1
        return real_send(self, name, *args, **kw)

    def count_stage(self, *args, **kw):
        for item in made:
            if item.lk is self.link:
                item.sent["SELF_UPDATE"] += 1
        return real_stage(self, *args, **kw)

    def count_reboot(self, *args, **kw):
        for item in made:
            if item.lk is self:
                item.sent["REBOOT"] += 1
        return real_reboot(self, *args, **kw)

    monkeypatch.setattr(FsOps, "_trial_send", count_send)
    monkeypatch.setattr(FsOps, "self_update", count_stage)
    monkeypatch.setattr(link.Link, "reboot", count_reboot)
    yield make
    for item in made:
        item.close()


def new_link(a: Au) -> link.Link:
    """A fresh connection: what a person or the next run sees after the update."""
    return link.Link(a.target, clock=link.Clock(float(SPEED)), io_timeout=10.0, neutral_step=Recorder())


def read_after(a: Au):
    """HELLO build and one STATUS on a connection of its own."""
    with new_link(a) as lk:
        hello = lk.client().hello
        status = FsOps(lk).status().value
    return hello, status


def test_d1_a_good_run_ends_with_the_new_build_one_apply_one_commit_and_a_ledger_row(au):
    a = au()
    a.wait_uptime()
    out = a.run()
    assert (out.kind, out.code) == (ResultKind.OK, "updated"), out
    hello, status = read_after(a)
    assert hello.build == NEW_BUILD and status.build == NEW_BUILD
    assert status.running_sha4 == bytes.fromhex(a.build.sha256[:8]) and status.trial_state == TrialState.NONE
    ledger = a.store.read()
    assert ledger.open is None and ledger.running.build == NEW_BUILD and a.latch() is None
    assert (a.sent["UPDATE_APPLY"], a.sent["UPDATE_COMMIT"], a.sent["SELF_UPDATE"]) == (1, 1, 1), a.sent
    assert a.asked == [(OLD_BUILD, NEW_BUILD)] and a.neutral.calls >= 1  # a title of None is no refusal: an auto build never shows it


def test_d2_a_failed_check_goes_back_by_the_timer_and_is_settled_by_a_real_stat_answer(au):
    a = au("--trial-health-fail")
    a.wait_uptime()
    out = a.run()
    assert (out.kind, out.code) == (ResultKind.FAILED, "rolled_back"), out
    assert "3-minute timer" in out.text and a.sent["UPDATE_COMMIT"] == 0
    hello, status = read_after(a)
    assert hello.build == OLD_BUILD and status.running_sha4 == a.first_sha4 and status.trial_result == TrialResult.ROLLED_BACK_TIMER
    assert a.store.read().open is None
    with new_link(a) as lk:  # settle_by_stat, answered by the module's own stat queue and not by a stub
        settled = settle_by_stat(lk)
    assert settled is not None and settled.running_sha4 == a.first_sha4 and settled.build == OLD_BUILD


def test_d3_silence_after_the_restart_is_unknown_keeps_the_record_open_and_latches(au):
    a = au("--trial-silence")
    a.wait_uptime()
    out = a.run()
    assert out.kind is ResultKind.UNKNOWN, out
    assert a.store.read().open is not None and a.latch() is not None
    assert "127.0.0.1" not in out.text and str(a.fake.port) not in out.text


@pytest.mark.parametrize(("how", "kind", "code"), [("applied", ResultKind.OK, "updated"), ("lost", ResultKind.FAILED, "not_applied")])
def test_d4_a_lost_apply_reply_is_settled_by_reading_and_the_apply_is_sent_once(au, how, kind, code):
    a = au("--drop-apply-reply", how)
    a.wait_uptime()
    out = a.run()
    assert (out.kind, out.code) == (kind, code), out
    assert a.sent["UPDATE_APPLY"] == 1


@pytest.mark.parametrize(("how", "commits"), [("applied", 1), ("lost", 2)])
def test_d5_a_lost_commit_reply_ends_ok_and_the_commit_is_sent_at_most_twice(au, how, commits):
    a = au("--drop-commit-reply", how)
    a.wait_uptime()
    out = a.run()
    assert (out.kind, out.code) == (ResultKind.OK, "updated"), out
    assert a.sent["UPDATE_COMMIT"] == commits
    assert read_after(a)[1].build == NEW_BUILD


def test_d6_an_app_the_mac_cannot_see_is_refused_by_the_module_and_no_restart_is_sent(au):
    a = au("--running-title", "000400000F3DE7E0")  # a made-up id (tools/r14_fake_ids.txt)
    a.wait_uptime()
    assert FsOps(a.lk).status().value.running_title is None  # the auto build shows no title: the guard cannot see the app
    out = a.run()
    assert (out.kind, out.code) == (ResultKind.FAILED, "running_title"), out
    assert a.sent["SELF_UPDATE"] == 1 and a.sent["REBOOT"] == 0 and a.store.read().open is None
    assert read_after(a)[1].trial_state == TrialState.NONE


def test_d7_a_trial_stuck_at_start_refuses_the_run_before_anything_is_sent_and_settle_says_so(au):
    a = au("--trial-stuck")
    a.wait_uptime()
    out = a.run()
    assert (out.kind, out.code) == (ResultKind.REFUSED, "trial_open"), out
    assert a.sent["SELF_UPDATE"] == 0 and a.sent["UPDATE_APPLY"] == 0
    shown, err = io.StringIO(), io.StringIO()
    code = updatecmds.run_settle(shown, err, target=a.target, is_tty=True, link_factory=lambda t: new_link(a), now=time.time)
    assert code == 0 and "STUCK" in shown.getvalue(), (shown.getvalue(), err.getvalue())


def test_d8_a_wrong_key_is_refused_by_the_module_and_the_old_module_keeps_running(au):
    a = au(key="aabbccddeeff0011" + "0" * 48)
    a.wait_uptime()
    out = a.run()
    assert (out.kind, out.code) == (ResultKind.FAILED, "trial") and "old module runs" in out.text, out  # the module's TRIAL 5, key_mismatch
    assert a.sent["UPDATE_APPLY"] == 1 and a.sent["REBOOT"] == 0
    hello, status = read_after(a)
    assert hello.build == OLD_BUILD and status.running_sha4 == a.first_sha4 and a.store.read().open is None
