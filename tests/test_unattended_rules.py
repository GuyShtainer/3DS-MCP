"""``PolicyRules``: the rules that stand in for the person at the guard window (brief UN-U1a-1).

Each test names the change that must turn it red. Every id, path and address is made up; addresses are built at run time.
"""

import os
from dataclasses import replace
from datetime import date, timedelta

import pytest

from threeds_mcp.config import ConfigError, state_dir
from threeds_mcp.script import Step
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended import positions as switches
from threeds_mcp.unattended.park import write_park
from threeds_mcp.unattended.rules import Peer, PolicyRules
from tests.test_guard_engine import FakeClock
from tests.test_unattended_policy import TODAY, edit

HOSTS = {"n1": "192.0.2.1", "o3": "192.0.2.3"}
SALT = "00" * 16
ROUTER = ":".join(["02", "00", "00", "00", "00", "01"])
OTHER_ROUTER = ":".join(["02", "00", "00", "00", "00", "02"])
UID = os.getuid()


def raiser(exc):
    def fail(*args):
        raise exc

    return fail


class World:
    """A real ``PolicyRules`` over sources a test can change; the router is already read."""

    def __init__(self, tmp_path):
        self.project = tmp_path / "projects" / "proj"
        self.project.mkdir(parents=True)
        text = edit('projects = ["/tmp/fake-project"]', f'projects = ["{self.project}"]')
        text = edit('gateway_salt = ""', f'gateway_salt = "{SALT}"', text)
        text = edit('gateway_hash = ""', f'gateway_hash = "{pol.gateway_hash(SALT, ROUTER)}"', text)
        self.policy = pol.parse_policy(text, today=TODAY)
        self.consoles = dict(HOSTS)
        self.combos = {"n1": "L+DOWN+SELECT", "o3": "X+Y"}
        self.router = ROUTER
        self.reads: list[str] = []
        self.clock = FakeClock()
        self.tmp = tmp_path
        self.rules = PolicyRules(load=lambda: self.policy, consoles=lambda: self.consoles, folder=self.folder,
                                 read_mac=self.read_mac, combo=lambda ident: self.combos[ident], sleep_clock=self.clock,
                                 uid=UID)  # fmt: skip
        self.rules.refresh_gateway()
        self.reads.clear()

    def folder(self, console_id):
        return self.tmp / "state" / console_id

    def read_mac(self, host):
        self.reads.append(host)
        return self.router

    def judge(self, console_id="n1", host=None, **kwargs):
        return self.rules.judge(console_id, host or HOSTS[console_id], **kwargs)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_a_console_with_nothing_wrong_is_served_and_may_get_input(world):
    """Red when a rule refuses a good console."""
    assert world.judge() == "" and world.judge(play=True) == ""


def test_judge_expired_policy(world):
    """Red when a PolicyError of load is not passed on."""
    world.rules._load = raiser(pol.PolicyError("expired", "expires: that day has passed"))
    assert world.judge().startswith("expired: ")


def test_judge_not_covered(world):
    """Red when ``covers`` is not asked."""
    world.policy = replace(world.policy, consoles=("o3",))
    assert world.judge("n1").startswith("not_covered: ")
    assert world.judge("o3") == ""


def test_judge_console_changed(world):
    """Red when the host is not compared with the one consoles() gives now."""
    refusal = world.judge(host="192.0.2.9")
    assert refusal.startswith("console_changed: ") and "192.0.2" not in refusal


def test_judge_public_host(world):
    """Red when ``check_console_host`` is not asked."""
    public = ".".join(["8"] * 4)
    world.consoles["n1"] = public
    world.rules.refresh_gateway()
    assert world.judge(host=public).startswith("not_private: ")


def test_judge_another_router(world):
    """Red when ``check_gateway`` is not asked."""
    world.router = OTHER_ROUTER
    world.rules.refresh_gateway()
    assert world.judge().startswith("not_home_network: ")


def test_judge_parked(world):
    """Red when the park is not read."""
    record = write_park(world.folder("n1"), "app_open")
    assert world.judge() == f"parked: app_open: {record.hand_step}"


def test_judge_input_switched_off_only_refuses_a_play(world):
    """Red when ``allows`` is not asked for a play, or is asked without one."""
    world.policy = replace(world.policy, tools={**world.policy.tools, "input": False})
    assert world.judge(play=True).startswith("switched_off: ")
    assert world.judge() == ""


def test_an_inner_error_is_a_refusal_and_never_raises(world):
    """Red when a method lets an error out, or answers "" for one."""
    world.rules._load = world.rules._consoles = world.rules._combo = raiser(RuntimeError("secret value"))
    peer = Peer(1, UID, str(world.project))
    answers = [world.judge(), world.rules.admit(peer, "3ds-mcp serve"), world.rules.check_script("n1", [Step(("A",), 100)]),
               world.rules.console_status("n1", HOSTS["n1"])["refused"]]  # fmt: skip
    assert answers == ["rules_error: RuntimeError"] * 4
    assert world.rules.policy_status() == {"code": "rules_error", "days_left": None, "warn": False}
    world.rules.refresh_gateway()  # no consoles: nothing kept, nothing raised
    assert world.rules._gateways == {}


def test_the_router_is_never_read_by_judge_and_the_kept_one_ages(tmp_path):
    """Red when the age is not read, or when judge reads the router itself."""
    world = World(tmp_path)
    world.rules._gateways = {}
    assert world.judge().startswith("gateway_unreadable: ")
    world.rules.refresh_gateway()
    world.reads.clear()
    world.clock.advance(91)  # the Mac slept
    assert world.judge().startswith("gateway_unreadable: ")
    assert world.reads == []
    world.rules.refresh_gateway()
    assert world.judge() == ""
    assert sorted(world.reads) == sorted(HOSTS.values())


def test_a_failed_router_read_forgets_the_kept_address(world):
    """Red when a failed read keeps the old address."""
    world.rules._read_mac = raiser(pol.PolicyError("gateway_unreadable", "cannot read the home router"))
    world.rules.refresh_gateway()
    assert world.judge().startswith("gateway_unreadable: ")


def test_admit_another_name(world):
    """Red when the name is not read."""
    refusal = world.rules.admit(Peer(1, UID, str(world.project)), "3ds-mcp other")
    assert refusal.startswith("wrong_name: ")


@pytest.mark.parametrize("uid", [UID + 1, None])
def test_admit_another_user(world, uid):
    """Red when the uid is not compared."""
    assert world.rules.admit(Peer(1, uid, str(world.project)), "3ds-mcp serve").startswith("wrong_user: ")
    assert world.rules.admit(None, "3ds-mcp serve").startswith("wrong_user: ")


def test_admit_a_sibling_folder_with_the_same_prefix(world):
    """Red when the folders are compared with ``startswith`` on the text."""
    sibling = world.project.parent / "proj-evil"
    sibling.mkdir()
    for cwd in (str(sibling), str(world.project.parent), None, "projects/proj"):
        assert world.rules.admit(Peer(1, UID, cwd), "3ds-mcp serve").startswith("wrong_folder: "), cwd


def test_admit_the_project_folder_and_one_inside_it_by_real_path(world):
    """Red when a folder inside is refused, or a link is not resolved."""
    inside = world.project / "a" / "b"
    inside.mkdir(parents=True)
    link = world.tmp / "link"
    link.symlink_to(inside)
    for cwd in (world.project, inside, link):
        assert world.rules.admit(Peer(1, UID, str(cwd)), "3ds-mcp serve") == ""


def test_the_combo_wall_reads_each_consoles_own_combo_and_the_default(world):
    """Red when the configured combo, the default one or the circle-pad reading goes."""
    default = [Step(("L", "DOWN", "SELECT"), 100)]
    pad = [Step((), 100), Step(("L", "SELECT"), 100, cpad=(0.0, -1.0))]
    own = [Step(("X", "Y"), 100)]
    assert world.rules.check_script("o3", default).startswith("menu_combo: step 0")
    assert world.rules.check_script("n1", pad).startswith("menu_combo: step 1")
    assert world.rules.check_script("o3", own).startswith("menu_combo: ")
    assert world.rules.check_script("n1", own) == ""


def test_an_unreadable_console_config_refuses_every_script(world):
    """Red when a config error lets a script through."""
    world.rules._combo = raiser(ConfigError("no file"))
    assert world.rules.check_script("n1", [Step(("A",), 100)]).startswith("menu_combo: ")


def test_console_and_policy_status(world):
    """Red when a key of the two status answers changes."""
    assert world.rules.console_status("n1", HOSTS["n1"]) == {
        "refused": "", "park": {"parked": False, "reason": None, "since": None, "hand_step": None, "notify_failed": False}}
    world.policy = replace(world.policy, expires=date.today() + timedelta(days=2))
    assert world.rules.policy_status() == {"code": "", "days_left": 2, "warn": True}
    write_park(world.folder("n1"), "boot_paused")
    status = world.rules.console_status("n1", HOSTS["n1"])
    assert status["refused"].startswith("parked: boot_paused") and status["park"]["reason"] == "boot_paused"
    world.rules._load = raiser(pol.PolicyError("absent", "the policy file: is not there"))
    assert world.rules.policy_status() == {"code": "absent", "days_left": None, "warn": False}




def test_k19_reachable_looks_at_neither_the_park_nor_the_input_switch(world):
    """Red when the split moved a check: a parked console with input switched off can still be reached."""
    record = write_park(world.folder("n1"), "app_open")
    world.policy = replace(world.policy, tools={**world.policy.tools, "input": False})
    assert world.rules.reachable("n1", HOSTS["n1"]) == ""
    assert world.judge(play=True) == f"parked: app_open: {record.hand_step}"


# ------------------------------------------------------------------------------------------ the guard app's switches
def _under_full_control(world):
    world.policy = replace(world.policy, full_control=True)


def test_no_switch_file_refuses_a_play_only_under_full_control(world):
    """Red when full control runs before Guy has set the switches, or when rules without it start to need them."""
    assert world.judge(play=True) == ""
    _under_full_control(world)
    assert world.judge(play=True) == "switches_unset: The guard app's switches are not set yet."
    assert world.judge() == ""


def test_a_broken_switch_file_refuses_a_play(world):
    """Red when a file that cannot be read is taken as the start values."""
    switches.save(switches.Positions())
    (state_dir() / switches.POSITIONS_FILE).write_text("{")
    assert world.judge(play=True) == "switches_unset: The guard app's switches cannot be read."
    assert world.judge() == "" and world.rules.switches_refusal("n1") != ""


def test_press_off_refuses_a_play_and_nothing_else(world):
    """Red when the app's "Press buttons and touch" at Off does not reach the keeper."""
    _under_full_control(world)
    switches.save(switches.Positions(levels={"press": switches.ASK}))
    assert world.judge(play=True) == ""
    switches.save(switches.Positions(levels={"press": switches.OFF}))
    said = 'switched_off: the guard app\'s switch "Press buttons and touch" is off'
    assert world.judge(play=True) == said == world.rules.switches_refusal("n1")
    assert world.judge() == ""


def test_a_play_is_refused_only_when_the_time_is_over_by_the_grace(world):
    """Red when a call that started in time is cut off at once, or plays for ever after the end."""
    end = 1_800_000_000.0
    switches.save(switches.Positions(levels={"press": switches.ON}, until=int(end)))
    world.rules._wall = lambda: end + switches.GRACE_S - 1
    assert world.judge(play=True) == "" == world.rules.switches_refusal("n1")
    world.rules._wall = lambda: end + switches.GRACE_S
    assert world.judge(play=True).startswith("time_over: The time ended at ")
    assert world.judge() == "" == world.rules.switches_refusal("n1")
