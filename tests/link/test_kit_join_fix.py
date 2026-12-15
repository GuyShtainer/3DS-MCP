"""KIT-JOIN-FIX: the put seam's UNKNOWN latch (H1: a bulk wait is an effect pending; M1: a REFUSED after a put landed is FAILED), the
name wall's dot and case rules (L3) and the release before a bulk job (L2). The gate tests run the put through the real gate."""

from __future__ import annotations

import anyio
import pytest

from tests.link.test_kit_over_link import rig, settled  # noqa: F401 - rig is a fixture
from tests.link.test_put_seam_over_link import DATA, HB, MOD, PLUGIN, SHA, build, kit_files, no_arm_bits  # noqa: F401 - fixtures
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.server_helpers import build as gate_build
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.install import hbput
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio


class Seat:
    """A gate session stand-in that records the marks in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.pending: str | None = None
        self.sent = False
        self.time_left_s = lambda: 100.0

    def mark_effect_pending(self, text: str, reason: Reason = Reason.PROBE_MARKER_UNSURE) -> None:
        self.pending = text
        self.events.append("mark")

    def clear_effect_pending(self) -> None:
        self.pending = None
        self.events.append("clear")

    def mark_state_sent(self) -> None:
        self.sent = True


def held_jobs() -> TreeJobs:
    """A job registry whose job is registered and never runs: it stays active until the test ends it."""
    jobs = TreeJobs()
    jobs.start = lambda job: setattr(job, "state", "running")  # type: ignore[method-assign,assignment]
    return jobs


def ending_jobs(state: str) -> TreeJobs:
    jobs = TreeJobs()
    real = jobs.start

    def start(job):  # noqa: ANN001, ANN202
        real(job)
        job.snapshot = lambda: {"state": state, "message": "x"}  # type: ignore[method-assign]

    jobs.start = start  # type: ignore[method-assign]
    return jobs


@pytest.fixture
def bulk(monkeypatch):  # noqa: ANN001, ANN201
    monkeypatch.setattr(hbput, "LINK_PUT_CAP_BYTES", 1)


# ---- H1: the bulk wait is an effect pending -------------------------------------------------------------------------------------
@pytest.mark.parametrize(("state", "cls", "cleared"), [("done", None, True), ("failed", Failed, True), ("paused", Failed, True),
                                                       ("cancelled", Failed, True), ("unknown", Unknown, False)])
async def test_the_mark_is_cleared_unless_the_job_ends_unknown(rig, tmp_path, bulk, no_arm_bits, state, cls, cleared):
    seat = Seat()
    hb = build(rig(), tmp_path, jobs=ending_jobs(state))
    if cls is None:
        await hb.put(seat, HB, DATA)
    else:
        with pytest.raises(cls):
            await hb.put(seat, HB, DATA)
    assert seat.events == ["mark", "clear"] if cleared else seat.events == ["mark"]
    assert (seat.pending is None) is cleared and seat.sent


class Roomy:
    """The real gate session with a long ``time_left_s``: the rig's link clock runs 200x fast, so a short real deadline would starve the link."""

    def __init__(self, session):  # noqa: ANN001
        self._session = session

    def time_left_s(self) -> float:
        return 100.0

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._session, name)


def held_put_spec(r, tmp_path):  # noqa: ANN001, ANN202
    hb = build(r, tmp_path, jobs=held_jobs())

    async def n3ds_t_bulk(session):  # noqa: ANN001, ANN202
        await hb.put(Roomy(session), HB, DATA)
        return ok("put")

    return ToolSpec("n3ds_t_bulk", n3ds_t_bulk, Kind.CONSOLE, "", ToolBudget(1.5, 4.0))


async def test_a_deadline_while_the_bulk_job_runs_is_unknown_and_latched_not_failed(rig, tmp_path, bulk, no_arm_bits, isolated_env):
    h = gate_build(specs=[held_put_spec(rig(), tmp_path)])
    text = await h.text("n3ds_t_bulk")
    assert text.startswith("LATCH SET") and "UNKNOWN" in text and "may be under way" in text and "FAILED deadline" not in text, text
    assert h.rig.guard.latch_reason


async def test_a_cancel_while_the_bulk_job_runs_latches(rig, tmp_path, bulk, no_arm_bits, isolated_env):
    h = gate_build(specs=[held_put_spec(rig(), tmp_path)])
    with anyio.move_on_after(0.7):
        await h.text("n3ds_t_bulk")
    assert h.rig.guard.latch_reason and "cancelled with an effect pending" in h.rig.guard.latch_reason


# ---- M1: REFUSED after a put landed is FAILED -----------------------------------------------------------------------------------
async def test_a_small_put_marks_the_state_sent_before_the_first_folder(rig, tmp_path):
    seat = Seat()
    await build(rig(), tmp_path).put(seat, HB, DATA)
    assert seat.sent


async def test_a_put_refused_before_anything_went_out_marks_nothing(rig, tmp_path):
    seat = Seat()
    with pytest.raises(Refused):
        await build(rig(down=True), tmp_path).put(seat, HB, DATA)
    assert not seat.sent


async def test_a_wall_refusal_after_the_folders_were_made_still_marks_the_state_sent(rig, tmp_path, monkeypatch):
    r, seat = rig(), Seat()
    hb = build(r, tmp_path)
    real = hb._files.wall
    monkeypatch.setattr(hb._files, "wall", lambda op, *a, **k: real(op, *a, **k) if op == "mkdir" else link._refused("wall", "no"))
    with pytest.raises(Refused):
        await hb.put(seat, HB, DATA)
    assert seat.sent


async def test_a_route_refusal_after_a_settled_put_is_failed_through_the_gate(rig, tmp_path, isolated_env):
    hb = build(rig(), tmp_path)

    async def n3ds_t_route(session):  # noqa: ANN001, ANN202
        await hb.put(Roomy(session), HB, DATA)
        return refused(Reason.KIT_REFUSED, "the target was refused after the put")

    h = gate_build(specs=[ToolSpec("n3ds_t_route", n3ds_t_route, Kind.CONSOLE, "", ToolBudget(20.0, 25.0))])
    text = await h.text("n3ds_t_route")
    assert "FAILED" in text and "REFUSED" not in text.split()[0], text


async def test_a_bulk_put_marks_the_state_sent_before_the_job_starts(rig, tmp_path, bulk, no_arm_bits):
    seat = Seat()
    await build(rig(), tmp_path, jobs=ending_jobs("done")).put(seat, HB, DATA)
    assert seat.sent


# ---- L3: the name wall ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/./a.bin", "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/.../a.bin", "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/x./a.bin",
    "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/a.", "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/a/..",
])
async def test_put_file_refuses_dot_names_before_any_send(rig, tmp_path, path):
    r = rig()
    with pytest.raises(Refused) as caught:
        await kit_files(r, tmp_path).put_file(Seat(), path, DATA)
    assert caught.value.reason is Reason.PATH_POLICY and r.opened == 0


# ---- L2: the release before a bulk job ------------------------------------------------------------------------------------------
async def test_a_disarm_that_went_out_before_a_preflight_problem_is_failed_with_the_disarm_words(rig, tmp_path, bulk, monkeypatch):
    monkeypatch.setattr(hbput, "release_link_armed_bits", lambda lk, budget_s, **kw: (None, 2))
    monkeypatch.setattr(hbput, "preflight", lambda *a, **k: type("P", (), {"refusal": None, "failure": None, "problems": ["battery low"]})())
    jobs = TreeJobs()
    started = []
    jobs.start = lambda job: started.append(job)  # type: ignore[method-assign]
    with pytest.raises(Failed) as caught:
        await build(rig(), tmp_path, jobs=jobs).put(Seat(), HB, DATA)
    assert "DISARM" in caught.value.text and started == []


async def test_a_release_problem_stops_the_job_with_nothing_sent(rig, tmp_path, bulk, monkeypatch):
    monkeypatch.setattr(hbput, "release_link_armed_bits", lambda lk, budget_s, **kw: (settled(link.ResultKind.REFUSED, "disarm_refused"), 0))
    called = []
    monkeypatch.setattr(hbput, "preflight", lambda *a, **k: called.append("preflight"))
    jobs = TreeJobs()
    started = []
    jobs.start = lambda job: started.append(job)  # type: ignore[method-assign]
    seat = Seat()
    with pytest.raises((Refused, Failed)):
        await build(rig(), tmp_path, jobs=jobs).put(seat, HB, DATA)
    assert started == [] and called == [] and seat.pending is None
