"""The owner always hears once that a console needs him, and nothing waits for ever for a folder lock (brief UN-FA2;
UN-REVIEW-A F2, F3, F4, F6 and two gaps of F10).

Each test names the change that must turn it red. The policy, the router, the consoles, the sleep clock and every command
that would send a message are fakes: no test starts a program that reaches a phone or shows a banner.
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.unattended import keeper as keeper_module
from threeds_mcp.unattended import notify, windowlock
from threeds_mcp.unattended import positions as switches
from threeds_mcp.unattended.keeper import Keeper
from threeds_mcp.unattended.park import clear_park, read_park, save_park, write_park
from threeds_mcp.unattended.policy import PolicyError
from tests.conftest import UdpReceiver
from tests.test_guard_server import wait_until
from tests.test_unattended_keeper import Harness
from tests.test_unattended_rules import HOSTS

PHONE = "/fake/phone"
GONE = "the policy file cannot be used any more"


class Sends:
    """A fake ``run``: ``phone_fails`` phone calls fail first; ``banner_ok`` decides the banner's."""

    def __init__(self):
        self.phone: list[str] = []  # the text of each phone command that was run
        self.phone_programs: list[str] = []
        self.banners: list[str] = []
        self.phone_fails = 0
        self.banner_ok = True
        self.during = lambda: None

    def __call__(self, argv, **kwargs):
        if argv[0] == notify.OSASCRIPT:
            self.banners.append(argv[-1])
            return SimpleNamespace(returncode=0 if self.banner_ok else 1)
        self.phone_programs.append(argv[0])
        self.phone.append(argv[-1])
        self.during()
        if self.phone_fails:
            self.phone_fails -= 1
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)


class Told(Harness):
    """The keeper's harness with a fake ``run`` under the real message code, and a policy that names a phone command."""

    def __init__(self, tmp_path, capsys, monkeypatch):
        super().__init__(tmp_path, capsys)
        self.sends = Sends()
        self.world.policy = replace(self.world.policy, notify_command=(PHONE,))
        self.parts.notify = partial(notify.notify_once, run=self.sends)
        monkeypatch.setattr(keeper_module, "retry_notice", partial(notify.retry_notice, run=self.sends))
        monkeypatch.setattr(keeper_module, "send_message", partial(notify.send_message, run=self.sends))
        self.broken: PolicyError | None = None

        def load():
            if self.broken is not None:
                raise self.broken
            return self.world.policy

        self.parts.load = load
        self.keeper: Keeper | None = None

    def build(self):
        """A keeper that is built and not served: its looks are called here, so nothing depends on timing."""
        self.keeper = Keeper(guard_socket_path(), self.parts)
        assert self.keeper.build()
        return self.keeper

    def look(self, seconds=2):
        """Move the sleep clock, let the keeper look at the latches, and wait for its message."""
        self.world.clock.advance(seconds)
        self.keeper.look_at_latches()
        for thread in self.keeper._telling.values():
            thread.join(10)

    def latch(self, ident):
        folder = self.world.folder(ident)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "latch.json").write_text(json.dumps({"reason": "made up"}), encoding="utf-8")

    def park(self, ident):
        return read_park(self.world.folder(ident))

    def close(self):
        if self.keeper is not None:
            self.keeper.close()
        super().close()


@pytest.fixture
def told(isolated_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    made = Told(tmp_path, capsys, monkeypatch)
    yield made
    made.close()
    text = made.log()
    assert not any(host in text for host in HOSTS.values()), text
    assert "/" not in text and str(os.getpid()) not in text, text


# ---- the folder lock (F4) ------------------------------------------------------------

CHILD = """
import os, socket, sys, time
from pathlib import Path
from threeds_mcp.config import guard_socket_path
from threeds_mcp.unattended.keeper import KeeperParts, run_keeper
from threeds_mcp.unattended.rules import Peer
from tests.test_unattended_rules import HOSTS, UID, World

world = World(Path(sys.argv[1]))
ports = {HOSTS["n1"]: int(sys.argv[2]), HOSTS["o3"]: int(sys.argv[3])}

def sender(host):
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    return (lambda packet: udp.sendto(packet, ("127.0.0.1", ports[host]))), udp

sys.exit(run_keeper(guard_socket_path(), KeeperParts(
    load=lambda: world.policy, consoles=lambda: world.consoles, folder=world.folder, read_mac=world.read_mac,
    combo=lambda ident: world.combos[ident], sender=sender, sleep_clock=time.monotonic,
    peer_of=lambda conn: Peer(os.getpid(), UID, str(world.project)), start_awake=lambda: None,
    notify=lambda *args: None)))
"""


def test_a_held_folder_lock_does_not_stop_a_stop(isolated_env, tmp_path):
    """Red when ``park_lock`` waits for ever."""
    receivers = [UdpReceiver(), UdpReceiver()]
    base = tmp_path / "child"
    base.mkdir()
    folder = base / "state" / "n1"
    folder.mkdir(parents=True)
    errors = tmp_path / "keeper.log"
    held = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    child = None
    try:
        fcntl.flock(held, fcntl.LOCK_EX)  # this process is the second one
        with open(errors, "w", encoding="utf-8") as out:
            child = subprocess.Popen(
                [sys.executable, "-c", CHILD, str(base), str(receivers[0].port), str(receivers[1].port)],
                stderr=out, env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
            )  # fmt: skip
        assert wait_until(lambda: "serving" in errors.read_text(encoding="utf-8"), 60), errors.read_text(encoding="utf-8")
        (folder / "latch.json").write_text(json.dumps({"reason": "made up"}), encoding="utf-8")
        time.sleep(3)  # a look at the latches falls in here
        for receiver in receivers:
            receiver.drain(0.05)
            receiver.packets.clear()
        child.send_signal(signal.SIGTERM)
        # Up to PARK_LOCK_WAIT_S for the lock and about 1 s for the close; the rest is room for a busy machine.
        assert child.wait(20) == 0, errors.read_text(encoding="utf-8")
        for receiver in receivers:
            assert receiver.drain(0.5)[-1] == NEUTRAL_PACKET
        assert "the park of n1 could not be written" in errors.read_text(encoding="utf-8")
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(10)
        os.close(held)
        for receiver in receivers:
            receiver.sock.close()


# ---- a failed phone message (F2) -----------------------------------------------------


def test_a_failed_message_is_sent_again_until_it_is_delivered_once(told):
    """Red when there is no retry, a wait is wrong, the banner is shown again, or a delivery is not remembered."""
    told.sends.phone_fails = 2
    told.build()
    told.latch("n1")
    told.look()  # parks and sends: fails
    assert len(told.sends.phone) == 1 and told.park("n1").notify_failed
    told.look()  # sees the failure, sends nothing yet
    told.look(27)
    assert len(told.sends.phone) == 1
    told.look(3)  # 30 s: fails again
    assert len(told.sends.phone) == 2
    told.look(115)
    assert len(told.sends.phone) == 2
    told.look(5)  # 2 min later: delivered
    assert len(told.sends.phone) == 3 and not told.park("n1").notify_failed
    for seconds in (600, 3600, 3600):
        told.look(seconds)
    assert len(told.sends.phone) == 3 and len(told.sends.banners) == 1


def test_a_delivery_that_cannot_be_recorded_is_still_not_repeated(told, monkeypatch):
    """Red when only the file says that a retry was delivered."""
    told.sends.phone_fails = 1
    told.build()
    told.latch("n1")
    told.look()

    def full_disk(directory, record):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(notify, "save_park", full_disk)
    told.look()
    for seconds in (30, 120, 600, 3600):
        told.look(seconds)
    assert len(told.sends.phone) == 2 and told.park("n1").notify_failed


def test_a_cleared_park_is_not_told_again_or_written_back(told):
    """Red when the retry does not look at the park first."""
    told.sends.phone_fails = 5
    told.build()
    told.latch("n1")
    told.look()
    told.look()
    clear_park(told.world.folder("n1"))
    told.look(30)
    assert len(told.sends.phone) == 1 and told.park("n1") is None


def test_retry_notice_looks_before_and_after_the_send(tmp_path):
    """Red when it sends for a park that needs nothing, or writes a park back that went away during the send."""
    sends = Sends()
    write_park(tmp_path, "app_open")
    assert notify.retry_notice(tmp_path, "n1", [PHONE], run=sends) is False  # not told yet: notify_once's work
    save_park(tmp_path, replace(read_park(tmp_path), notified=True, notify_failed=True))
    sends.during = lambda: (tmp_path / "parked.json").unlink()
    assert notify.retry_notice(tmp_path, "n1", [PHONE], run=sends) is True
    assert read_park(tmp_path) is None and len(sends.phone) == 1 and sends.banners == []
    assert notify.retry_notice(tmp_path, "n1", [PHONE], run=sends) is False and len(sends.phone) == 1


def test_a_failed_banner_beside_a_delivered_message_is_not_retried(told):
    """Red when a failed banner counts as ``notify_failed``."""
    told.sends.banner_ok = False
    told.build()
    told.latch("n1")
    told.look()
    for seconds in (2, 30, 120):
        told.look(seconds)
    assert len(told.sends.phone) == 1 and len(told.sends.banners) == 1
    assert told.park("n1").notified and not told.park("n1").notify_failed


# ---- an unusable policy (F3) ---------------------------------------------------------


def test_an_unusable_policy_is_told_once_and_the_latch_message_still_goes(told):
    """Red when ``_tell`` needs a good policy, ``look_at_policy`` is not called by the main loop, or it tells twice."""
    told.start()
    told.broken = PolicyError("expired", "expires: that day has passed")
    told.latch("n1")
    told.world.clock.advance(60)
    assert wait_until(lambda: len(told.sends.phone) == 2 and len(told.sends.banners) == 2)
    for _ in range(3):
        told.world.clock.advance(60)
        time.sleep(0.4)
    assert told.end() == 0
    assert told.sends.phone_programs == [PHONE, PHONE]
    gone = [text for text in told.sends.phone if GONE in text]
    assert gone == [
        "3ds-mcp: the policy file cannot be used any more (expired), so nothing plays. In Terminal, run: "
        "3ds-mcp policy doctor"
    ]
    assert sum("console n1 parked (latched_wait)" in text for text in told.sends.phone) == 1


def policy_look(told, seconds=60):
    told.world.clock.advance(seconds)
    told.keeper.look_at_policy()
    if told.keeper._policy_telling is not None:
        told.keeper._policy_telling.join(10)


def test_the_policy_message_comes_again_only_after_a_good_policy(told):
    """Red when the message comes at each look, or never again."""
    told.build()
    bad = PolicyError("disabled", "enabled is false")
    for broken, expected in [(None, 0), (bad, 1), (bad, 1), (None, 1), (bad, 2), (bad, 2)]:
        told.broken = broken
        policy_look(told)
        assert len(told.sends.phone) == expected
    assert len(told.sends.banners) == 2


def test_a_failed_policy_message_is_sent_again_and_a_good_policy_ends_that(told):
    """Red when it is not retried, the banner is shown at each try, or a retry goes on after the policy is good."""
    told.sends.phone_fails = 2
    told.build()
    told.broken = PolicyError("absent", "the policy file: is not there")
    policy_look(told)
    policy_look(told, 29)
    assert len(told.sends.phone) == 1
    policy_look(told, 1)  # 30 s: fails again
    assert len(told.sends.phone) == 2
    told.broken = None
    policy_look(told, 120)
    policy_look(told, 600)
    assert len(told.sends.phone) == 2 and len(told.sends.banners) == 1


def test_the_real_tell_runs_the_policys_phone_command(told):
    """Red when ``_tell`` passes an empty command (F10, third gap)."""
    keeper = told.build()
    write_park(told.world.folder("n1"), "console_silent")
    told.world.policy = replace(told.world.policy, notify_command=("/fake/other-phone",))
    keeper._tell(told.world.folder("n1"), "n1")
    assert told.sends.phone_programs == ["/fake/other-phone"]


# ---- an older park (F6) --------------------------------------------------------------


@pytest.mark.parametrize("order", ["older_first", "replaced_later"])
def test_another_park_does_not_lose_the_latch_message(told, order):
    """Red when a latched console counts as parked while another park stands."""
    told.build()
    folder = told.world.folder("n1")
    if order == "older_first":
        write_park(folder, "console_silent")
        told.look()
        told.latch("n1")
        told.look()
        assert told.park("n1").reason == "console_silent"
    else:
        told.latch("n1")
        told.look()
        write_park(folder, "console_silent")  # replaces the latch park
        told.look()
    before = len(told.sends.phone)
    clear_park(folder)
    told.look()
    told.look()
    assert told.park("n1").reason == "latched_wait"
    assert len(told.sends.phone) == before + 1 and "(latched_wait)" in told.sends.phone[-1]


# ---- the window lock (F10, fourth gap) -----------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of mode 000")
def test_a_lock_file_that_cannot_be_opened_counts_as_held(tmp_path):
    """Red when ``held`` answers False for a lock file it cannot open."""
    path = tmp_path / "window.lock"
    path.touch(mode=0o000)
    assert windowlock.held(path) is True


# ---- a second latch after a message whose mark was lost -----------------------------


def test_a_second_latch_is_told_though_the_first_ones_mark_was_lost(tmp_path, monkeypatch):
    """Red when the key of a sent and unmarked notice has no ``since``."""
    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    folder, sends = tmp_path / "n1", Sends()
    write_park(folder, "latched_wait", clock=lambda: 1000.0)

    def full_disk(directory, record):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(notify, "save_park", full_disk)
        assert notify.notify_once(folder, "n1", [PHONE], run=sends)
    clear_park(folder)
    write_park(folder, "latched_wait", clock=lambda: 2000.0)
    assert notify.notify_once(folder, "n1", [PHONE], run=sends) and len(sends.phone) == 2


# ---- a question of a chat ---------------------------------------------------------
def test_one_message_for_questions_until_the_app_was_opened_and_none_at_night(told):
    """Red when every question sends a message, when none is sent after the owner looked, when one is sent in the quiet
    hours, or when what the chat wrote goes to the phone."""
    keeper, seen = told.build(), state_dir() / switches.ASKS_DIR / switches.SEEN_FILE
    now = datetime.now()

    def hours(start, end):
        span = replace(told.world.policy.quiet_hours, start=(now + timedelta(hours=start)).time(),
                       end=(now + timedelta(hours=end)).time())  # fmt: skip
        told.world.policy = replace(told.world.policy, quiet_hours=span)

    def ask(call):
        assert switches.file_ask("c1", time.time(), "n1", "n3ds_press", ["press"], call, "a chat's words") == "asked"

    def look():
        told.world.clock.advance(keeper_module.ASK_LOOK_S)
        keeper.look_at_asks()
        if keeper._ask_telling is not None:
            keeper._ask_telling.join(10)
        return told.sends.phone

    hours(-1, 1)
    ask("one")
    assert look() == []  # the quiet hours
    hours(2, 3)
    assert look() == [keeper_module.ASK_TEXT]
    ask("two")
    assert look() == [keeper_module.ASK_TEXT]
    time.sleep(0.02)
    seen.touch()
    assert look() == [keeper_module.ASK_TEXT]  # nothing filed since the owner looked
    time.sleep(0.02)
    ask("three")
    assert look() == [keeper_module.ASK_TEXT] * 2
