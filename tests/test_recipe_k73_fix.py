"""K7-3 review fix round (S1, S2, N1, N4, N5). Each test names what it fails without."""

from __future__ import annotations

import types

import anyio
import pytest

from tests.recipe_tools_support import FakeSession, ToolRig, patch_runner
from tests.test_recipe_session import Rig
from threeds_mcp.recipes import session
from threeds_mcp.recipes.runner import RunnerRefused
from threeds_mcp.recipes.tools import NEXT_SLACK_S
from threeds_mcp.run.transcript import RunRefused
from threeds_mcp.server import deadlines
from threeds_mcp.server.results import Reason, ResultClass

pytestmark = pytest.mark.anyio


async def test_s1_end_recipe_takes_an_in_flight_override(tmp_path):
    """Fails without S1: ``end_recipe`` has no ``in_flight`` parameter (TypeError), and its own count of 1 is BUSY."""
    rig = Rig(tmp_path)
    runner = rig.start()
    rig.gate.in_flight = 1  # the caller's own counted console call
    with pytest.raises(RunnerRefused) as info:
        await session.end_recipe(rig.services, runner)
    assert info.value.reason is Reason.BUSY
    out = await session.end_recipe(rig.services, runner, in_flight=lambda: 0)
    assert out.verdict and rig.store.ended


def test_s2_a_refused_open_does_not_clear_the_live_runs_ledger(tmp_path):
    """Fails without S2 part 1: ``clear_run`` ran before the store refused the second open (the review's probe)."""
    rig = Rig(tmp_path)
    rig.start()

    def refuse(label, *, owner=""):
        rig.log.append("store.refuse")
        raise RunRefused("run_open", "a run is open")

    rig.store.start = refuse
    with pytest.raises(RunRefused):
        rig.start()
    assert rig.effects.cleared == ["c1"]  # the first open's clear only; the refused one cleared nothing


class WaitingSession(FakeSession):
    def __init__(self, gate: anyio.Event) -> None:
        super().__init__()
        self.gate = gate

    async def recheck(self, lease_required_s=None):
        await self.gate.wait()
        await super().recheck(lease_required_s)


async def test_s2_a_second_start_waiting_in_recheck_is_busy_when_it_wakes(tmp_path, monkeypatch):
    """Fails without S2 part 2: the start that waited in ``recheck`` took the lock and called the store again."""
    rig = ToolRig(tmp_path)
    patch_runner(rig, monkeypatch)
    release, results = anyio.Event(), []
    start = rig.tool("n3ds_recipe_start")

    async def slow():
        results.append(await start(WaitingSession(release), "testapp/mini"))

    async with anyio.create_task_group() as tg:
        tg.start_soon(slow)
        await anyio.sleep(0.05)  # A is parked in its recheck
        first = await start(FakeSession(), "testapp/mini")
        assert first.cls is ResultClass.OK
        release.set()
    assert results[0].cls is ResultClass.REFUSED and results[0].reason is Reason.BUSY
    assert len(rig.store.started) == 1 and rig.lock.taken == 1


def test_n1_the_next_slack_stays_inside_the_lease_boundary_margin():
    """Fails when someone raises ``NEXT_SLACK_S`` to the lease margin or above (the lease would no longer cover the slack)."""
    assert NEXT_SLACK_S < deadlines.RECIPE_BOUNDARY_MARGIN_S


def test_n4_an_over_cap_cia_says_over_the_cap_and_a_missing_one_says_cannot_be_read(tmp_path, monkeypatch):
    """Fails without N4: the over-cap file got the 'cannot be read' text."""
    big, gone = tmp_path / "big.cia", tmp_path / "gone.cia"
    big.write_bytes(b"x" * 20)
    monkeypatch.setattr(session, "PIN_CAP", 10)
    monkeypatch.setattr(session, "hash_file", lambda path: None)

    def plan_of(path):
        call = types.SimpleNamespace(args={"path": str(path)})
        return types.SimpleNamespace(steps=[types.SimpleNamespace(step=types.SimpleNamespace(id="s1", do="install"), calls=[call])])

    with pytest.raises(RunnerRefused) as over:
        session.make_pins(plan_of(big), lambda: tmp_path, lambda: tmp_path)
    assert "over the cap" in over.value.text and "cannot be read" not in over.value.text
    with pytest.raises(RunnerRefused) as missing:
        session.make_pins(plan_of(gone), lambda: tmp_path, lambda: tmp_path)
    assert "cannot be read" in missing.value.text


def test_n5_the_store_must_carry_integrity_no_quiet_default(tmp_path):
    """Fails without N5: ``getattr(..., None)`` let a store without ``integrity`` start a run."""
    rig = Rig(tmp_path)
    rig.console.run = types.SimpleNamespace(start=rig.store.start, end=rig.store.end, pass_refusal=rig.store.pass_refusal)
    with pytest.raises(AttributeError):
        rig.start()
