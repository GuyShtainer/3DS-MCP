"""The server's side of the keeper: words, status, no lease (brief UN-U1b-1; UNATTENDED-PLAN 6.1 rows G1, G2).

Each test names the change that must turn it red. Every id is made up.
"""

from __future__ import annotations

import json
import os
import time
import types
from pathlib import Path

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.guard import FakeGuard
from tests.server_helpers import CALIBRATED, Harness, build, console_specs
from tests.test_recipe_runner import FakeParent, make
from tests.test_unattended_engine import LiveKeeper
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.server import machinelock
from threeds_mcp.server.app import assemble
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.machinelock import LOCK_FILE, MachineLock
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

HAND_STEP = "close the app on the console"
PARK = {"parked": True, "reason": "app_open", "since": "2026-01-01T00:00:00Z", "hand_step": HAND_STEP, "notify_failed": False}
FREE = {"parked": False, "reason": None, "since": None, "hand_step": None, "notify_failed": False}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def keeper_guard(**kwargs) -> FakeGuard:
    """A keeper that serves ``n1``: no minutes, nothing refused, nothing parked."""
    values = {"mode": "unattended", "lease_s": None, "refused": {"n1": ""}, "parks": {"n1": dict(FREE)}} | kwargs
    return FakeGuard(**values)


def harness(guard: FakeGuard, *, console_id: str = "n1", directory: Path | None = None) -> Harness:
    where = directory or state_dir()
    rig = make_rig(loaded(where, CALIBRATED), fence_allow_all=True)
    rig.console.guard = rig.guard = guard
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=console_specs(),
                              directory=where, console_id=console_id)  # fmt: skip
    return Harness(rig, registry, gate, registry.build_mcp())


# ---- G1, G1b, G2: refusals -----------------------------------------------------


@pytest.mark.parametrize(
    ("latch", "refused", "parks", "reason", "text"),
    [
        ("lost a play", {"n1": "parked: app_open: x"}, {"n1": PARK}, "latch_set", "look at the console, then unlock in the guard app, or open 3ds-mcp guard and press c"),
        (None, {"n1": "parked: app_open: x"}, {"n1": PARK}, "parked", f"app_open: {HAND_STEP}"),
        (None, {"n1": "expired: expires: that day has passed"}, {"n1": FREE}, "policy_refused", "expired: expires"),
        (None, {}, {}, "policy_refused", "policy_unreadable"),
    ],
    ids=["latched and parked", "parked", "expired", "no entry"],
)
async def test_g1_a_keepers_refusal_is_a_named_reason_and_nothing_is_played(latch, refused, parks, reason, text):
    """Red when the check of that row goes; for the last, when a console with no entry reads as free."""
    guard = keeper_guard(refused=refused, parks=parks)
    guard.latch_reason = latch
    h = harness(guard)
    reply = await h.text("n3ds_t_press")
    assert reply.startswith("REFUSED") or "LATCH SET" in reply
    assert reason in reply and text in reply and guard.plays == []
    assert "press b" not in reply.lower()


async def test_g1b_stop_and_neutral_still_work_on_a_parked_console():
    """Red when a SAFETY tool is checked."""
    h = harness(keeper_guard(refused={"n1": "parked: app_open: x"}, parks={"n1": PARK}))
    for tool in ("n3ds_stop", "n3ds_neutral"):
        assert (await h.text(tool)).startswith("OK")


async def test_g2_one_parked_console_does_not_stop_the_other(tmp_path):
    """Red when the parks are read without the console's id."""
    guard = keeper_guard(refused={"n1": "parked: app_open: x", "o3": ""}, parks={"n1": PARK, "o3": FREE})
    for name in ("n1", "o3"):
        (tmp_path / name).mkdir()
    first = harness(guard, directory=tmp_path / "n1")
    second = harness(guard, console_id="o3", directory=tmp_path / "o3")
    assert "parked" in await first.text("n3ds_t_press")
    assert (await second.text("n3ds_t_press")).startswith("OK")
    assert len(guard.plays) == 1


# ---- no lease under a keeper, unchanged under a window --------------------------


async def test_a_keeper_is_asked_for_no_minutes():
    """Red when the lease checks run in keeper mode."""
    guard = keeper_guard()
    h = harness(guard)
    assert (await h.text("n3ds_t_press")).startswith("OK")
    assert len(guard.plays) == 1


class KeeperParent(FakeParent):
    """A parent whose status is a keeper's (``unattended``) or a window's, with no lease number."""

    def __init__(self, unattended: bool) -> None:
        super().__init__()
        self.unattended = unattended

    async def recheck(self, required=None):
        return types.SimpleNamespace(lease_s=None, unattended=self.unattended)


@pytest.mark.parametrize(("unattended", "ran"), [(True, True), (False, False)], ids=["keeper", "window"])
async def test_a_recipe_segment_needs_no_minutes_only_under_a_keeper(unattended, ran):
    """Red when the endless lease goes, or is given to a window too."""
    run, executor, _ = make()
    record = (await run.next(KeeperParent(unattended))).records[0]
    assert (record.reason is not Reason.LEASE_SHORT) is ran
    assert bool(executor.tools) is ran


async def test_a_window_with_no_lease_number_is_refused_as_before():
    """Red when the skip is not tied to the mode."""
    h = build()
    h.rig.guard.lease_s = None
    reply = await h.text("n3ds_t_press")
    assert "lease_none" in reply and h.rig.guard.plays == []


async def test_an_unknown_mode_is_refused(tmp_path):
    """Red when another mode is treated as a window or as a keeper."""
    for name, lease in (("none", None), ("long", 3600.0)):
        guard = FakeGuard(mode="x", lease_s=lease)
        (tmp_path / name).mkdir()
        reply = await harness(guard, directory=tmp_path / name).text("n3ds_t_press")
        assert "policy_refused" in reply and guard.plays == []


# ---- the status ------------------------------------------------------------------


async def test_the_keepers_status_is_read_entry_by_entry():
    """Red when a broken entry reads as free, or a park of None breaks the read."""
    reply = {"ok": True, "protocol": 3, "mode": "unattended", "policy": {"code": "", "days_left": 9, "warn": False},
             "lease_s": None, "ids": {"n1": {"latched": False, "refused": "", "park": FREE},
                                      "o3": {"latched": False, "refused": "rules_error: OSError", "park": None},
                                      "x1": {"latched": False}, "x2": {"latched": False, "refused": "", "park": None}}}  # fmt: skip
    guard = AsyncGuard()

    async def exchange(request, timeout):
        return reply

    guard._exchange = exchange
    status = await guard.status()
    assert status.unattended and status.policy == reply["policy"] and status.lease_s is None
    assert status.refusal_of("n1") == "" and status.refusal_of("o3") == "rules_error: OSError"
    assert sorted(status.parks) == ["n1"]
    for console_id in ("x1", "x2", "never"):
        assert status.refusal_of(console_id).startswith("policy_unreadable: "), console_id
    reply["mode"] = 7
    assert (await guard.status()).mode not in ("window", "unattended")
    del reply["mode"]
    assert (await guard.status()).mode == "window"


async def test_n3ds_status_shows_the_keepers_words_only_under_a_keeper():
    """Red when the mode is not shown, or the keeper's words are shown for a window."""
    keeper = keeper_guard(refused={"n1": "expired: x"}, parks={"n1": PARK}, policy={"code": "expired"})
    text = await harness(keeper).text("n3ds_status")
    guard = json.loads(text[text.index("\n{") :])["guard"]
    assert (guard["mode"], guard["policy"], guard["refused"], guard["park"]) == ("unattended", {"code": "expired"}, "expired: x", PARK)
    text = await build().text("n3ds_status")
    guard = json.loads(text[text.index("\n{") :])["guard"]
    assert guard["mode"] == "window" and not {"policy", "refused", "park"} & set(guard)


# ---- the real socket -------------------------------------------------------------


async def test_a_refused_hello_says_why_and_never_says_press_b(isolated_env, tmp_path):
    """Red when ``last_hello_error`` is lost."""
    with LiveKeeper(tmp_path) as live:
        live.world.rules.admit = lambda peer, name: "wrong_folder: the program was not started inside a project of the policy"
        guard = AsyncGuard(guard_socket_path())
        h = harness(guard)
        h.gate.identity = ServerIdentity(os.getpid(), "3ds-mcp serve", "KQZT")
        reply = await h.text("n3ds_t_press")
        await guard.aclose()
    assert "policy_refused" in reply and "wrong_folder: " in reply and "press b" not in reply.lower()


async def test_an_admitted_server_is_bound_and_a_question_is_a_plain_no(isolated_env, tmp_path):
    """Red when a keeper's hello keeps an old refusal, or its answer to a question reads as anything but no."""
    with LiveKeeper(tmp_path) as live:
        guard = AsyncGuard(guard_socket_path())
        guard.last_hello_error = "old"
        assert await guard.hello(pid=os.getpid(), name="3ds-mcp serve", code="KQZT")
        status = await guard.status()
        answer = await guard.confirm("go?", "n3ds_t_press")
        await guard.aclose()
    assert guard.last_hello_error is None and status.unattended and status.bound and status.lease_s is None
    assert answer == ConfirmResult(False, "unattended")


# ---- the lock text ------------------------------------------------------------------


def _used_ago(seconds: float | None) -> None:
    """Rewrite the held lock file as a holder last used ``seconds`` ago wrote it (None: an older holder, no such field)."""
    path = state_dir() / LOCK_FILE
    record = json.loads(path.read_text())
    del record["last_used_wall"]
    if seconds is not None:
        record["last_used_wall"] = time.time() - seconds
    path.write_text(json.dumps(record))


@pytest.mark.parametrize("ago", [240.0, None], ids=["used 4 minutes ago", "no field"])
async def test_a_held_lock_says_when_it_frees(ago):
    """Red when the minutes are not said, or an old file makes the holder unknown."""
    h = build()
    other = MachineLock(state_dir())
    assert other.acquire() is None
    _used_ago(ago)
    try:
        reply = await h.text("n3ds_t_press")
    finally:
        other.release()
    assert f"held by pid {os.getpid()} in " in reply
    assert ("frees by itself in about 26 min unless a run or a catch keeps it" in reply) is (ago is not None)


def test_the_last_use_is_written_at_most_every_five_seconds(tmp_path, monkeypatch):
    """Red when every ``touch`` writes, or a shorter record leaves the tail of a longer one."""
    now = [100.0]
    lock = MachineLock(tmp_path, lambda: now[0])
    assert lock.acquire() is None
    writes: list[bytes] = []
    real = os.pwrite

    def pwrite(fd, data, offset):
        writes.append(data)
        return real(fd, data, offset)

    monkeypatch.setattr(machinelock.os, "pwrite", pwrite)
    monkeypatch.setattr(machinelock.os, "ftruncate", lambda *args: pytest.fail("truncated between writes"))
    for index in range(100):
        now[0] = 106.0 + index / 100
        lock.touch()
    assert len(writes) == 1
    monkeypatch.setattr(machinelock.time, "time", lambda: 5.0)  # a much shorter number
    now[0] = 120.0
    assert lock.acquire() is None  # a refresh tells the file too
    assert len(writes) == 2 and len(writes[1]) >= len(writes[0])
    assert lock.holder() is not None and MachineLock(tmp_path).holder().last_used_wall == 5.0
    monkeypatch.undo()
    lock.release()
