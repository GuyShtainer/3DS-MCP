"""B2 lane G (M4): ``StepTag.soft``. A FAILED soft child leaves the parent's worst class alone; UNKNOWN and REFUSED are
absorbed exactly as for a hard child, so the UNKNOWN latch is never softened. Fakes only, no socket."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from tests.test_gate_run_step import Rigged, line_kind, s_fail, s_ok, s_refuse, s_unknown, sp
from threeds_mcp.server.gate import GateSession, StepOutcome, StepTag
from threeds_mcp.server.results import Reason, ResultClass, ToolResult

pytestmark = pytest.mark.anyio


async def soft_step(r: Rigged, session: GateSession, name: str, *, soft: bool = True, index: int = 0) -> StepOutcome:
    """Run one child with the given ``soft`` flag, as the explore backend will."""
    session.at_boundary = False
    tag = StepTag("run-1", index, f"s{index}", 0, False, False, soft=soft)
    out = await r.gate.run_step(session, r.specs[name], {}, tag=tag)
    r.outcomes.append(out)
    return out


async def test_a_failed_soft_child_leaves_the_parent_ok(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await soft_step(r, s, "n3ds_t_s_fail")
        assert out.result.cls is ResultClass.FAILED  # the child itself is FAILED, as recorded
        assert s.worst_child is None and s.at_boundary and s.settled  # absorbed, but no worst class
        return (await soft_step(r, s, "n3ds_t_s_ok", index=1)).result

    r = Rigged([sp("n3ds_t_s_fail", s_fail), sp("n3ds_t_s_ok", s_ok)], body)
    assert line_kind(await r.run()) == ("OK", "")
    assert [e["class"] for e in r.child_lines()] == ["FAILED", "OK"]  # both calls left their line


async def test_an_unknown_soft_child_makes_the_parent_unknown_and_latched(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await soft_step(r, s, "n3ds_t_s_unknown")
        assert out.result.cls is ResultClass.UNKNOWN
        assert s.worst_child is ResultClass.UNKNOWN and s.latched and not s.settled
        return (await soft_step(r, s, "n3ds_t_s_ok", index=1)).result  # the latch refuses what follows

    r = Rigged([sp("n3ds_t_s_unknown", s_unknown), sp("n3ds_t_s_ok", s_ok)], body)
    line = await r.run()
    assert line_kind(line)[0] == "UNKNOWN"
    assert r.guard.latch_reason is not None  # latched, not merely reported
    assert (r.outcomes[1].result.cls, r.outcomes[1].result.reason) == (ResultClass.REFUSED, Reason.LATCH_SET)


async def test_a_refused_latch_set_soft_child_copies_latch_seen(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        r.guard.latch_reason = "someone latched"
        out = await soft_step(r, s, "n3ds_t_s_ok")
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.LATCH_SET)
        assert s.latch_seen == "someone latched" and not s.latched
        assert s.worst_child is ResultClass.REFUSED  # REFUSED is as today for a soft child
        return out.result

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    await r.run()


async def test_a_failed_hard_child_still_fails_the_parent(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await soft_step(r, s, "n3ds_t_s_fail", soft=False)
        assert s.worst_child is ResultClass.FAILED
        return (await soft_step(r, s, "n3ds_t_s_ok", index=1, soft=False)).result

    r = Rigged([sp("n3ds_t_s_fail", s_fail), sp("n3ds_t_s_ok", s_ok)], body)
    assert line_kind(await r.run()) == ("FAILED", Reason.PLAY_FAILED.value)


async def test_a_soft_failed_then_a_hard_failed_child_fails_the_parent(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await soft_step(r, s, "n3ds_t_s_fail")
        assert s.worst_child is None
        await soft_step(r, s, "n3ds_t_s_fail", soft=False, index=1)
        assert s.worst_child is ResultClass.FAILED
        return (await soft_step(r, s, "n3ds_t_s_ok", index=2)).result

    r = Rigged([sp("n3ds_t_s_fail", s_fail), sp("n3ds_t_s_ok", s_ok)], body)
    assert line_kind(await r.run())[0] == "FAILED"


async def test_a_soft_refused_child_still_raises_a_refused_parent_to_failed_after_a_send(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await soft_step(r, s, "n3ds_t_s_refuse")
        assert out.result.cls is ResultClass.REFUSED and s.worst_child is ResultClass.REFUSED
        return out.result

    r = Rigged([sp("n3ds_t_s_refuse", s_refuse)], body)
    assert line_kind(await r.run())[0] == "REFUSED"


async def test_soft_defaults_off_for_every_existing_caller(isolated_env: Any) -> None:
    positional = StepTag("r", 0, "s", 0, False, True)
    assert positional.soft is False
    assert StepTag("r", 0, "s", 0, False, True, True).soft is False  # the 7th positional slot is still ``retry``
    assert [f.name for f in dataclasses.fields(StepTag)][-2:] == ["retry", "soft"]
    assert StepTag("r", 0, "s", 0, False, True, soft=True).soft is True
