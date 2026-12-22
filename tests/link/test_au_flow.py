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
