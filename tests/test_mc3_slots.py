"""MC-3 part 2: ``n3ds_group`` bound to the console slots. The slot adapter over fake slots (each step is an existing tool run through the
dispatcher with a step token of the call's one fence token), admission of every member's gate in id order all or none, and the registration."""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.test_mc1b1_dispatch import FakeGate, FakeRegistry, spec_of
from threeds_mcp.run import group as g
from threeds_mcp.run.grouptool import Busy, GroupTool, ReleaseOutcome
from threeds_mcp.server import dispatch as dispatch_mod
from threeds_mcp.server import groupslots
from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher
from threeds_mcp.server.gate import FenceToken, Gate
from threeds_mcp.server.groupslots import GROUP_TOOL, FenceMismatch, SlotMember, hold_gates
from threeds_mcp.server.linktools import RELEASE_GROUP, SETTLE_MARGIN_S, _net_release_budget
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio
GID = "g-20261214-120000-ab12"


class HoldGate(FakeGate):
    """A fake gate with the real ``Gate.hold`` (it needs a mutex, and no latch stands)."""

    def __init__(self, cid: str, log: list[str]) -> None:
        super().__init__(cid)
        self._mutex = anyio.Lock()
        self._free_if_latched = lambda: None
        self.order = log
        self.hold = lambda token, tool, use_id, try_s=0.05: self._hold(token, tool, use_id, try_s)

    def _hold(self, token, tool, use_id, try_s):
        self.order.append(f"try:{self.cid}")
        return Gate.hold(self, token, tool, use_id, try_s)  # type: ignore[arg-type]


def slots_of(ids, log):
    return {cid: SimpleNamespace(gate=HoldGate(cid, log)) for cid in ids}


@contextlib.asynccontextmanager
async def held_elsewhere(slot):
    """Another call (its own task) holds this slot's gate for the duration."""
    taken, free = anyio.Event(), anyio.Event()

    async def other():
        async with slot.gate._mutex:  # noqa: SLF001
            taken.set()
            await free.wait()

    async with anyio.create_task_group() as tg:
        tg.start_soon(other)
        await taken.wait()
        try:
            yield
        finally:
            free.set()



# ------------------------------------------------------------------------------------------------ step 2: all gates or none
async def test_every_gate_is_taken_in_id_order_with_the_one_token():
    log: list[str] = []
    slots = slots_of(["n1", "n2", "n3"], log)
    token = FenceToken(GROUP_TOOL, "u1")
    async with hold_gates(slots, ["n3", "n1", "n2"], token, "u1"):
        assert log == ["try:n1", "try:n2", "try:n3"]
        assert all(s.gate._mutex.locked() for s in slots.values())  # noqa: SLF001
    assert token.taken == 3 and not any(s.gate._mutex.locked() for s in slots.values())  # noqa: SLF001


async def test_a_busy_member_gives_busy_naming_it_and_the_gates_already_taken_are_let_go():
    log: list[str] = []
    slots = slots_of(["n1", "n2", "n3"], log)
    async with held_elsewhere(slots["n2"]):
        with pytest.raises(Busy) as busy:
            async with hold_gates(slots, ["n1", "n2", "n3"], FenceToken(GROUP_TOOL, "u1"), "u1"):
                raise AssertionError("must not run")
    assert busy.value.member == "n2"
    assert not slots["n1"].gate._mutex.locked(), "n1 was taken first and must be let go"  # noqa: SLF001
    assert log == ["try:n1", "try:n2"], "n3 is never tried after n2 was busy"


async def test_the_busy_text_reaches_the_caller_as_refused_busy_with_nothing_sent():
    slots = slots_of(["n1", "n2"], [])
    sent: list[str] = []

    class Quiet:
        console_id = "n1"

        async def precheck(self):
            sent.append("precheck")

    tool = GroupTool(now=lambda: 0.0)
    token = FenceToken(GROUP_TOOL, "u1")

    def hold(ids):
        return hold_gates(slots, ids, token, "u1")

    async with held_elsewhere(slots["n2"]):
        got = await tool.call("verdict", GID, hold=hold, resolved=(GID, [Quiet(), SimpleNamespace(console_id="n2")]))
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.BUSY and "n2" in got.text and not sent


async def test_a_token_for_another_call_is_refused_before_a_gate_is_taken():
    slots = slots_of(["n1"], [])
    with pytest.raises(FenceMismatch):
        async with hold_gates(slots, ["n1"], FenceToken(GROUP_TOOL, "other"), "u1"):
            pass
    assert not slots["n1"].gate._mutex.locked()  # noqa: SLF001


# ------------------------------------------------------------------------------------------------ step 1: the slot adapter
class Rec(FakeRegistry):
    def __init__(self, cid, results=None):
        super().__init__(cid, ok("fine"))
        self.by_tool = results or {}
        self.seen: list[tuple[str, dict, Any, Any]] = []

    def spec(self, name):
        return spec_of(name)

    async def invoke(self, name, kwargs, tool_use_id=None, token=None):
        self.seen.append((name, dict(kwargs), token, RELEASE_GROUP.get()))
        assert token is not None and token.take(name, tool_use_id), "a step runs only with a token for its own tool and this call"
        return self.by_tool.get(name, ok(name))


def rig(tmp_path: Path, by_tool=None):
    run = SimpleNamespace(current=lambda: SimpleNamespace(folder=str(tmp_path)))
    wiring = SimpleNamespace(console=SimpleNamespace(run=run, calibration=SimpleNamespace(inert=False)), routes=None, release=None)
    registry = Rec("n1", by_tool)
    slot = ConsoleSlot("n1", wiring, registry, HoldGate("n1", []))
    d = Dispatcher([slot])
    token = FenceToken(GROUP_TOOL, "u1")
    return d, SlotMember(d, "n1", GID, token, "u1", clock=iter([10.0, 10.2, 11.0, 11.2]).__next__), registry, token


async def test_a_member_step_runs_the_existing_tool_through_the_slot_with_a_step_token(tmp_path):
    d, member, registry, token = rig(tmp_path)
    got = await member.keep_awake(8)
    assert got.cls is ResultClass.OK
    name, kwargs, step, _ = registry.seen[0]
    assert (name, kwargs) == ("n3ds_keep_awake", {"on": True, "minutes": 8}) and step.tool == "n3ds_keep_awake" and step.tool_use_id == "u1"
    assert token.taken == 1


async def test_the_run_file_is_put_from_the_run_folder_and_launch_is_not_a_catch(tmp_path):
    d, member, registry, _ = rig(tmp_path)
    await member.put_run_file('{"a": 1}')
    await member.launch()
    put, launch = registry.seen
    assert put[0] == "n3ds_put" and (tmp_path / "peer-run.json").read_text() == '{"a": 1}'
    assert put[1] == {"local": str(tmp_path / "peer-run.json"), "path": "sdmc:/3ds-mcp/testapp/peer-run.json"}
    assert launch[0] == "n3ds_launch" and launch[1]["catch"] is False


async def test_the_release_send_runs_the_net_release_tool_with_the_bound_and_maps_every_class(tmp_path):
    for result, outcome in ((ok("x"), ReleaseOutcome.OK), (refused(Reason.BUSY, "x"), ReleaseOutcome.REFUSED),
                            (failed(Reason.LINK_ERROR, "x"), ReleaseOutcome.FAILED), (unknown(Reason.LINK_UNSETTLED, "x"), ReleaseOutcome.NO_REPLY)):
        d, member, registry, _ = rig(tmp_path, {"n3ds_net_release": result})
        assert await member.release_send(5, 5.0) is outcome
        name, kwargs, _step, bound = registry.seen[0]
        assert name == "n3ds_net_release" and kwargs == {"minutes": 5} and bound == (5.0, GID), "the bound and the gid reach the tool body"
    assert RELEASE_GROUP.get() is None, "the bound never leaks past the step"


async def test_the_bound_is_the_budget_of_a_group_release_and_nothing_else():
    assert _net_release_budget({"minutes": 5}).deadline_s == 5 * 60 + 105
    mark = RELEASE_GROUP.set((5.0, GID))
    try:
        assert _net_release_budget({"minutes": 25}).deadline_s == 5.0 + SETTLE_MARGIN_S + 5.0
    finally:
        RELEASE_GROUP.reset(mark)


async def test_the_status_sample_is_a_preflight_reading_and_a_reading_without_ticks_is_an_error(tmp_path):
    reading = ok("go", boot_count=7, ticks=123_456)
    d, member, registry, _ = rig(tmp_path, {"n3ds_preflight": reading})
    sample = await member.status_sample()
    assert sample == g.StatusSample(10.0, 10.2, 123_456, 7)
    d, member, registry, _ = rig(tmp_path, {"n3ds_preflight": refused(Reason.LINK_UNREACHABLE, "down")})
    with pytest.raises(g.GroupError):
        await member.status_sample()


async def test_the_evidence_file_is_read_from_the_copy_the_get_kept(tmp_path):
    kept = tmp_path / "kept.jsonl"
    kept.write_bytes(b"x" * (g.EVIDENCE_FILE_MAX + 50))
    d, member, registry, _ = rig(tmp_path, {"n3ds_get": ok("read", saved_to=str(kept))})
    data = await member.read_file(f"peer-{GID}.jsonl")
    assert data is not None and len(data) == g.EVIDENCE_FILE_MAX + 1, "at most 256 KiB + 1 is read"
    assert registry.seen[0][1] == {"path": f"sdmc:/3ds-mcp/testapp/peer-{GID}.jsonl"}
    d, member, registry, _ = rig(tmp_path, {"n3ds_get": failed(Reason.BAD_ARGUMENT, "no such file")})
    assert await member.read_file("peer-x.jsonl") is None


# ------------------------------------------------------------------------------------------------ step 3: the registration and the hook
async def test_the_dispatcher_hook_runs_the_group_tool_with_one_token_and_refuses_a_console_argument(monkeypatch, tmp_path):
    d, _member, registry, _ = rig(tmp_path)
    spec = groupslots.group_spec()
    assert spec.kind is Kind.CONSOLE and not d.takes_console(spec) and spec.resolver is groupslots.group_resolver
    got = await d.call(spec, {"action": "verdict"}, "n1", "u1")
    assert got.reason is Reason.BAD_ARGUMENT
    seen: list[Any] = []

    def fake_members(dispatcher, token, tool_use_id):
        seen.append(token)
        return lambda gid: (GID, [SimpleNamespace(console_id="n1")])

    class Probe:
        async def call(self, action, gid, *, hold, resolved, **args):
            async with hold(["n1"]):
                seen.append((action, gid, args, [s.gate._mutex.locked() for s in d.slots.values()]))  # noqa: SLF001
            return ok("done")

    monkeypatch.setattr(dispatch_mod, "members_for", fake_members)
    d.group_tool = Probe()
    d.slots["n1"].gate.hold = lambda token, tool, use_id: Gate.hold(d.slots["n1"].gate, token, tool, use_id)  # type: ignore[arg-type]
    got = await d.call(spec, {"action": "release", "gid": GID, "b_s": None}, None, "u1")
    assert got.cls is ResultClass.OK
    assert seen[1] == ("release", GID, {}, [True]) and seen[0].taken == 1, "no None argument is passed on; the gate was held inside"


def test_the_action_budgets_follow_the_plan():
    assert groupslots.action_budget_s({"action": "prepare"}, 6) == 180 and groupslots.action_budget_s({"action": "release"}, 6) == 90
    assert groupslots.action_budget_s({"action": "verdict"}, 6) == 150
    assert groupslots.action_budget_s({"action": "prepare", "p_s": 30}, 2) == 110
    assert groupslots.group_budget({"action": "release", "b_s": 15}).deadline_s == 6 * 20 + 30


def test_n3ds_group_is_in_the_all_group_only():
    from threeds_mcp.server.groups import Group, TOOL_GROUP

    assert TOOL_GROUP["n3ds_group"] is Group.ALL


# ------------------------------------------------------------------------------------------------ the two bridges the others rely on
async def test_a_tool_run_by_the_task_that_holds_the_gate_does_not_wait_for_its_own_mutex(isolated_env):
    from tests.server_helpers import build
    from tests.test_s0_regressions import _press_body

    h = build()
    spec = h.registry._specs["n3ds_t_press"]  # noqa: SLF001
    group_token = FenceToken(GROUP_TOOL, "u1")
    async with h.gate.hold(group_token, GROUP_TOOL, "u1"):
        got = await h.gate.run(spec, {}, _press_body, "u1", FenceToken(spec.name, "u1"))
    assert got.cls is ResultClass.OK, got
    assert not h.gate._mutex.locked()  # noqa: SLF001


async def test_the_group_release_sends_the_reply_bound_to_the_link_and_a_plain_release_does_not(tmp_path):
    from tests.test_mc1b2_release import NetLink, Session

    asked: list[tuple[Any, Any]] = []

    class Bounded(NetLink):
        def net_release(self, minutes, budget_s=None, reply_bound_s=None):
            asked.append((budget_s, reply_bound_s))
            return link_settled()

    def link_settled():
        from threeds_mcp.link import client as link

        return link.Settled(link.ResultKind.OK, "ok", "console_reply")

    from threeds_mcp.link import client as link

    spec2, _rel2 = _with_link(tmp_path, Bounded(link.ResultKind.OK))
    mark = RELEASE_GROUP.set((5.0, GID))
    try:
        await spec2.fn(Session(), 5)
    finally:
        RELEASE_GROUP.reset(mark)
    await spec2.fn(Session(), 5)
    assert asked[0][1] == 5.0 and asked[1][1] is None and asked[1][0] is not None


def _with_link(tmp_path, fake):
    from tests.test_mc1b2_release import Probe, Wall, det, watch
    from threeds_mcp.link import client as link
    from threeds_mcp.server.linktools import build_link_tools
    from threeds_mcp.server.routing import RouteTable

    wall = Wall()
    rel = watch(tmp_path, wall, Probe(wall))
    table = RouteTable(lambda: det(caps=0x1FFF), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", b"k" * 32, 1)
    specs = {s.name: s for s in build_link_tools(table, link_target=lambda: target, release=rel, link_factory=lambda t: fake)}
    return specs["n3ds_net_release"], rel


# ------------------------------------------------------------------------------------------------ MC-FIX-F3G (review MC-23-ASBUILT)
def test_m3_4_a_step_token_is_minted_only_for_the_groups_step_tools():
    for name in ("n3ds_put", "n3ds_launch", "n3ds_kill", "n3ds_keep_awake", "n3ds_net_release", "n3ds_get", "n3ds_rm", "n3ds_preflight"):
        assert FenceToken(GROUP_TOOL, "u1").for_step(name).tool == name
    token = FenceToken(GROUP_TOOL, "u1")
    for name in ("n3ds_reboot", "n3ds_press", "n3ds_title_delete", "n3ds_group"):
        with pytest.raises(ValueError):
            token.for_step(name)
    assert token.taken == 0, "a refused step is not counted as taken"


async def test_m4_the_fence_mismatch_is_refused_but_an_os_permission_error_is_not_read_as_one(monkeypatch, tmp_path):
    d, _member, _registry, _ = rig(tmp_path)
    monkeypatch.setattr(dispatch_mod, "members_for", lambda dispatcher, token, use_id: lambda gid: (GID, [SimpleNamespace(console_id="n1")]))
    spec = groupslots.group_spec()
    mismatch = {"raise": FenceMismatch("x")}

    class Probe:
        async def call(self, action, gid, *, hold, resolved, **args):
            raise mismatch["raise"]

    d.group_tool = Probe()
    got = await d.call(spec, {"action": "verdict", "gid": GID}, None, "u1")
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.FENCE_NO_RECORD
    mismatch["raise"] = PermissionError("EACCES on the run folder")
    with pytest.raises(PermissionError):
        await d.call(spec, {"action": "verdict", "gid": GID}, None, "u2")


async def test_the_pre_pass_refuses_a_member_whose_catch_session_is_live(tmp_path):
    d, member, registry, _ = rig(tmp_path)
    d.slots["n1"].gate._catch_probe = lambda: True  # noqa: SLF001
    d.slots["n1"].gate.latch_reason = lambda: None
    text = await member.precheck()
    assert text and "catch" in text and not registry.seen, "nothing was sent to the console"


async def test_n3_5_a_group_action_consumes_exactly_one_fence_record_and_every_step_runs_on_its_token(monkeypatch, tmp_path):
    d, _member, registry, _ = rig(tmp_path)

    def fake_members(dispatcher, token, tool_use_id):
        return lambda gid: (GID, [SlotMember(dispatcher, "n1", GID, token, tool_use_id)])

    monkeypatch.setattr(dispatch_mod, "members_for", fake_members)
    fence_log: list[str] = d.primary.gate.fence_log
    spec = groupslots.group_spec()
    class Probe:
        async def call(self, action, gid, *, hold, resolved, **args):
            async with hold(["n1"]):
                await resolved[1][0].keep_awake(3)
                await resolved[1][0].keep_awake(4)
            return ok("done")

    d.slots["n1"].gate.hold = lambda token, tool, use_id: Gate.hold(d.slots["n1"].gate, token, tool, use_id)  # type: ignore[arg-type]
    d.group_tool = Probe()
    got = await d.call(spec, {"action": "release", "gid": GID}, None, "u1")
    assert got.cls is ResultClass.OK
    assert fence_log == [GROUP_TOOL], "one fence record for the whole action"
    assert [(n, t.tool_use_id) for n, _k, t, _g in registry.seen] == [("n3ds_keep_awake", "u1")] * 2


def test_a_group_step_token_is_never_marked_as_the_clients_own_call():
    """CLOSE-SWITCH part B: the parent token says the client called it; the step token minted from it does not (a step may not take the new close road)."""
    parent = FenceToken(GROUP_TOOL, "u1")
    parent.by_client = True
    assert parent.for_step("n3ds_kill").by_client is False
