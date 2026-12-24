"""UN-U2a-2 (mcp-354): with nobody at the guard window a folder is granted only when it is the ``save_folder`` of an app in the
unattended policy; with a window nothing changes; each console has its own grant log. Fake console and fake guard: no hardware."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace

import pytest

from tests.fakes.guard import FakeGuard
from tests.link import test_m6b
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the link tests
from tests.link.test_m6b import WORDS, anyio_backend, rig_for  # noqa: F401 - fixtures
from tests.test_unattended_policy import FIXTURE, TITLE_ID, TODAY
from tests.test_unattended_questions import KeeperGuard, switch_to
from tests.test_unattended_switches import FakeArm
from threeds_mcp.config import ConsoleConfig, config_dir, console_config_dir, using_console, write_console_config
from threeds_mcp.files import grants
from threeds_mcp.link.client import ResultKind, Settled
from threeds_mcp.server import wiring as wiring_module
from threeds_mcp.server.results import ResultClass
from threeds_mcp.unattended.policy import Policy, PolicyError, parse_policy
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio

LISTED = "/3ds/fake-app"  # the save_folder of the fixture's one app
LISTED_OTHER_CASE = "sdmc:/3DS/Fake-App/"


def example_policy() -> Policy:
    return parse_policy(FIXTURE, today=TODAY, draft=True)


@pytest.fixture
def rig_with(rig_for, monkeypatch):  # noqa: F811
    """The M6b rig, its grant tools built with this ``load``, its guard in ``mode``."""

    def make(load=example_policy, mode: str = "unattended"):
        monkeypatch.setattr(test_m6b, "build_grant_tools", partial(grants.build_grant_tools, load=load))
        rig = rig_for()
        switch_to(rig.rig.guard, mode)
        rig.rig.harness.gate.switches = SwitchBoard(example_policy, {"fake-app": TITLE_ID}.get)  # the real server's switch table
        rig.rig.harness.gate.arm_link = FakeArm()
        return rig

    return make


def grant(rig, *folders: str):
    return rig.text("n3ds_grant_folder", folders=list(folders), user_words=WORDS)


async def test_c8a_the_policys_folder_is_granted_and_the_log_holds_the_fixed_words(rig_with):
    rig = rig_with()
    text = await grant(rig, LISTED_OTHER_CASE)
    assert text.startswith("OK") and "granted by the policy" in text, text
    assert [folder.lower() for folder in rig.view.folders] == [LISTED], rig.view.folders
    assert [line["user_words"] for line in rig.log_lines()] == ["granted by the policy (save_folder of a listed app)"]


async def test_c8b_one_folder_the_policy_does_not_list_refuses_the_whole_call(rig_with):
    rig = rig_with()
    text = await grant(rig, LISTED, "/3ds/second")
    assert text.startswith("REFUSED needs_human") and "/3ds/second is not the save folder" in text, text
    assert rig.links == [] and rig.log_lines() == []


@pytest.mark.parametrize("folder", [f"{LISTED}/sub", "/3ds"], ids=["below", "above"])
async def test_c8c_a_folder_below_or_above_a_listed_one_is_another_folder(rig_with, folder):
    rig = rig_with()
    text = await grant(rig, folder)
    assert text.startswith("REFUSED needs_human") and f"{folder} is not the save folder" in text, text
    assert rig.links == []


async def test_pol_an_unusable_policy_is_policy_refused(rig_with):
    def expired() -> Policy:
        raise PolicyError("expired", "expires: that day has passed")

    rig = rig_with(expired)
    text = await grant(rig, LISTED)
    assert text.startswith("REFUSED policy_refused") and "expired: expires" in text, text
    assert rig.links == [] and rig.log_lines() == []


async def test_win_with_a_window_the_policy_is_not_read_and_the_users_words_are_logged(rig_with):
    read: list[int] = []

    def load() -> Policy:
        read.append(1)
        return example_policy()

    rig = rig_with(load, "window")
    text = await grant(rig, "/stuff")  # not in the policy: at a window any grantable folder goes
    assert text.startswith("OK") and "policy" not in text, text
    assert read == [] and [line["user_words"] for line in rig.log_lines()] == [WORDS]


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


@pytest.mark.parametrize("guard, words", [(FakeGuard, WORDS), (KeeperGuard, grants.POLICY_WORDS)], ids=["window", "unattended"])
async def test_log_the_built_server_writes_each_consoles_own_grant_log(isolated_env, monkeypatch, guard, words):
    with using_console("o3"):
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    monkeypatch.setattr(wiring_module, "load_installed", lambda *, today: example_policy())  # never the Mac's installed file
    monkeypatch.setattr(grants, "grant_many", lambda lk, folders, budget_s: (
        Settled(ResultKind.OK, "ok", "console_reply+grant_list", value=folders), [{"folder": f, "result": "OK", "code": "ok"} for f in folders]))
    wiring = wiring_module.build_wiring(neutral=no_neutral, console_id="o3")

    async def decide(*args, **kwargs):
        return None

    async def run(session, tool, title, call, *, render_with, **kwargs):
        return render_with(call(None, 60.0))  # the link is left out: only the tool and its log are under test

    monkeypatch.setattr(wiring.runner, "decide", decide)
    monkeypatch.setattr(wiring.runner, "run", run)
    spec = next(s for s in wiring.specs if s.name == "n3ds_grant_folder")
    session = SimpleNamespace(console=SimpleNamespace(guard=guard()))
    result = await spec.fn(session, folders=[f"sdmc:{LISTED}"], user_words=WORDS)
    assert result.cls is ResultClass.OK, result.text
    log = console_config_dir("o3") / grants.LOG_NAME
    assert log.exists() and words in log.read_text(), "the line is not in o3's log"
    assert not (config_dir() / grants.LOG_NAME).exists(), "n1's log holds a line of o3"
