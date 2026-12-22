"""MC-1b1 (MULTI-CONSOLE 2.2, 2.3, 2.9, R2-B1, R2-N2, R2-N3, R2-N10): the slot dispatcher over fake slots, the one fence token,
the link proof, the ``console`` argument, the new reasons and the redaction keys. Ids are made up; hosts are 192.0.2.x."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.server_helpers import build
from threeds_mcp.config import current_console_id, using_console
from threeds_mcp.run.redact import SECRET_WHOLE, redact
from threeds_mcp.server.dispatch import NO_CONSOLE_TOOLS, ConsoleSlot, Dispatcher
from threeds_mcp.server.fixlines import MC_FIX_LINES
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import FenceToken
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

MC_NEW = ("CONSOLE_UNKNOWN", "CONSOLE_DISABLED", "RELEASED", "GROUP_OPEN", "GROUP_LATE", "MEMBER_AWAY", "WINDOW_SHORT",
          "LINK_NOT_PROVEN", "GUARD_NO_CONSOLE", "GUARD_HOST_MISMATCH", "BULK_BUSY")


class FakeGate:
    def __init__(self, cid: str, fence_log: list[str] | None = None) -> None:
        self.cid, self.fence_log = cid, fence_log if fence_log is not None else []
        self.token_only = self.require_link_proof = self.tag_lines = False
        self.latched: list[str] = []
        self.lock = SimpleNamespace(holder=lambda: None)

    async def fence_check(self, spec: ToolSpec, tool_use_id: str | None) -> FenceToken:
        self.fence_log.append(spec.name)
        return FenceToken(spec.name, tool_use_id)

    def latch_reason(self) -> str | None:
        return self.latched[0] if self.latched else None

    async def latch_from_task(self, console_id: str, reason: Any, text: str = "") -> None:
        self.latched.append(text)


class FakeRegistry:
    def __init__(self, cid: str, result: ToolResult, delay: float = 0.0, run_open: bool = False) -> None:
        self.cid, self.result, self.delay, self.run_open = cid, result, delay, run_open
        self.calls: list[tuple[str, Any, str]] = []

    def spec(self, name: str) -> object:
        return object()

    def recipe_open(self) -> bool:
        return self.run_open

    async def invoke(self, name: str, kwargs: Any, tool_use_id: str | None = None, token: FenceToken | None = None) -> ToolResult:
        self.calls.append((name, token, current_console_id()))
        if token is not None:
            assert token.take(name, tool_use_id)
        await anyio.sleep(self.delay)
        return self.result


def spec_of(name: str, kind: Kind = Kind.CONSOLE, budget: float = 1.0) -> ToolSpec:
    async def fn() -> ToolResult:  # never run: the fake registries answer
        return ok("x")

    return ToolSpec(name, fn, kind, "d", ToolBudget.of(budget))


def dispatcher(ids=("n1", "n2"), *, results=None, delays=None, configured=None, fence_log=None, neutral_for=None, open_run=()):
    results = results or {}
    delays = delays or {}
    slots = []
    for cid in ids:
        wiring = SimpleNamespace(console=SimpleNamespace(run=SimpleNamespace(current=lambda: None),
                                                         calibration=SimpleNamespace(inert=False)), routes=None)
        slots.append(ConsoleSlot(cid, wiring, FakeRegistry(cid, results.get(cid, ok("fine")), delays.get(cid, 0.0), cid in open_run),
                                 FakeGate(cid, fence_log)))
    return Dispatcher(slots, configured=configured, neutral_for=neutral_for)


# ------------------------------------------------------------------------------------------------ default and exceptions
async def test_two_enabled_and_no_console_is_refused_console_required():
    got = await dispatcher().call(spec_of("n3ds_press"), {}, None, "u1")
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.CONSOLE_REQUIRED


async def test_one_enabled_takes_a_call_with_no_console_and_the_reply_is_untagged():
    d = dispatcher(("n1",))
    got = await d.call(spec_of("n3ds_press"), {}, None, "u1")
    assert got.cls is ResultClass.OK and "console" not in got.data and not d.multi


async def test_a_named_console_gets_the_call_and_the_reply_names_it():
    d = dispatcher()
    got = await d.call(spec_of("n3ds_press"), {}, "n2", "u1")
    assert got.data["console"] == "n2" and d.slots["n2"].registry.calls[0][2] == "n2" and not d.slots["n1"].registry.calls


async def test_an_unknown_or_disabled_console_is_refused():
    d = dispatcher(("n1", "n2"), configured=["n1", "n2", "n3"])
    assert (await d.call(spec_of("n3ds_press"), {}, "zz", "u")).reason is Reason.CONSOLE_UNKNOWN
    assert (await d.call(spec_of("n3ds_press"), {}, "n3", "u")).reason is Reason.CONSOLE_DISABLED


async def test_the_status_summary_and_the_one_open_run():
    d = dispatcher()
    got = await d.call(spec_of("n3ds_status", Kind.LOCAL), {}, None, "u")
    assert got.cls is ResultClass.OK and [c["id"] for c in got.data["consoles"]] == ["n1", "n2"]
    assert not any(slot.registry.calls for slot in d.slots.values())  # nothing was sent


async def test_a_per_spec_resolver_picks_the_slot_with_the_open_run():
    d = dispatcher(open_run=("n2",))
    got = await d.call(spec_of("n3ds_recipe_next", Kind.LOCAL), {}, None, "u")
    assert got.data["console"] == "n2"
    none = await dispatcher().call(spec_of("n3ds_recipe_next", Kind.LOCAL), {}, None, "u")
    assert none.reason is Reason.CONSOLE_REQUIRED


# ------------------------------------------------------------------------------------------------ B2: the fan-out
async def test_stop_reaches_every_console_with_one_fence_record_and_one_token():
    log: list[str] = []
    d = dispatcher(("n1", "n2"), fence_log=log)
    got = await d.call(spec_of("n3ds_stop", Kind.SAFETY), {}, None, "u9")
    assert log == ["n3ds_stop"], "the hook record is consumed once for the whole fan-out"
    tokens = [slot.registry.calls[0][1] for slot in d.slots.values()]
    assert tokens[0] is tokens[1] and tokens[0].taken == 2
    assert set(got.data["consoles"]) == {"n1", "n2"}


async def test_the_worst_kind_wins_and_no_console_is_left_out():
    d = dispatcher(results={"n1": ok("done"), "n2": failed(Reason.LINK_ERROR, "no")})
    got = await d.call(spec_of("n3ds_neutral", Kind.SAFETY), {}, None, "u")
    assert got.cls is ResultClass.FAILED and set(got.data["consoles"]) == {"n1", "n2"}


async def test_a_disabled_console_gets_the_bare_neutral_only():
    sent: list[str] = []

    def neutral_for(cid: str):
        async def send() -> int:
            sent.append(cid)
            return 3

        return send

    d = dispatcher(("n1",), configured=["n1", "n3"], neutral_for=neutral_for)
    got = await d.call(spec_of("n3ds_neutral", Kind.SAFETY), {}, None, "u")
    assert sent == ["n3"] and set(got.data["consoles"]) == {"n1", "n3"} and not d.slots["n1"].registry.calls[1:]


async def test_the_start_up_stop_runs_while_console_tools_wait():
    d = dispatcher()
    d.rebuilding = True
    assert (await d.call(spec_of("n3ds_press"), {}, "n1", "u")).reason is Reason.BUSY
    assert (await d.call(spec_of("n3ds_stop", Kind.SAFETY), {}, None, "u")).cls is ResultClass.OK


async def test_a_slot_that_never_settles_is_unknown_and_latched_without_delaying_the_other():
    d = dispatcher(delays={"n1": 30.0})
    stop = spec_of("n3ds_stop", Kind.SAFETY, 0.05)
    import threeds_mcp.server.dispatch as module

    original = module.FAN_GRACE_S
    module.FAN_GRACE_S = 0.1
    try:
        started = time.monotonic()
        got = await d.call(stop, {}, None, "u")
    finally:
        module.FAN_GRACE_S = original
    assert time.monotonic() - started < 15
    assert got.cls is ResultClass.UNKNOWN and d.slots["n1"].gate.latched and not d.slots["n2"].gate.latched


async def test_the_two_consoles_run_at_once_not_one_after_the_other(monkeypatch):
    d = dispatcher()
    inside: list[str] = []
    both = anyio.Event()

    async def meets_the_other(self, name, kwargs, tool_use_id=None, token=None):  # noqa: ANN001, ANN202
        inside.append(self.cid)
        if len(inside) == 2:
            both.set()
        await both.wait()  # one after the other: the first never leaves, and its budget ends it
        return self.result

    monkeypatch.setattr(FakeRegistry, "invoke", meets_the_other)
    got = await d.call(spec_of("n3ds_neutral", Kind.SAFETY, 20.0), {}, None, "u")
    assert got.cls is ResultClass.OK and sorted(inside) == ["n1", "n2"]


# ------------------------------------------------------------------------------------------------ the token and the link proof
async def test_a_slot_gate_without_a_token_refuses_fence_no_record():
    h = build()
    h.gate.token_only = True
    text = await h.text("n3ds_t_press")
    assert text.startswith("REFUSED") and Reason.FENCE_NO_RECORD.value in text, text


class ArmFake:
    def __init__(self, kind: str) -> None:
        self.kind, self.strict_seen = kind, []

    async def arm_input(self, session: Any, *, strict: bool = False) -> Any:
        self.strict_seen.append(strict)
        return SimpleNamespace(kind=self.kind, text="STATUS did not authenticate", started=False)


async def test_a_play_with_two_consoles_needs_an_authenticated_status():
    h = build()
    h.gate.require_link_proof = True
    h.gate.arm_link = ArmFake("unproven")  # the wrong-key slot: the address answered, not with this slot's key
    text = await h.text("n3ds_t_press")
    assert text.startswith("REFUSED") and Reason.LINK_NOT_PROVEN.value in text and h.gate.arm_link.strict_seen == [True]
    h.gate.arm_link = None  # no link route at all
    assert Reason.LINK_NOT_PROVEN.value in await h.text("n3ds_t_press")
    h.gate.arm_link = ArmFake("on")  # an authenticated STATUS
    assert (await h.text("n3ds_t_press")).startswith("OK")


async def test_one_console_needs_no_proof_and_the_arm_call_is_not_strict():
    h = build()
    h.gate.arm_link = ArmFake("on")
    assert (await h.text("n3ds_t_press")).startswith("OK") and h.gate.arm_link.strict_seen == [False]
    h.gate.arm_link = None
    assert (await h.text("n3ds_t_press")).startswith("OK")


# ------------------------------------------------------------------------------------------------ the argument, reasons, redaction
async def test_every_built_tool_but_the_listed_ones_takes_a_console_argument():
    from tests.test_tool_groups import wired

    registry = wired()
    d = dispatcher()
    registry.bind_dispatcher(d)
    server = registry.build_mcp()
    tools = {t.name: t for t in await server.list_tools()}
    for name, tool in tools.items():
        has = "console" in tool.input_schema.get("properties", {})
        spec = registry.spec(name)
        want = name not in NO_CONSOLE_TOOLS and spec.resolver is None
        assert has == want, (name, has, want)


def test_the_new_reasons_are_appended_and_each_has_a_fix_line():
    names = [r.name for r in Reason]
    assert all(n in names for n in MC_NEW)
    for n in MC_NEW:
        assert n in {r.name for r in MC_FIX_LINES}, n


def test_the_redaction_keys_cover_peer_host_addr_and_the_host_digest_pair():
    for key in ("peer", "host", "addr"):
        assert key in SECRET_WHOLE
    assert "digest" not in SECRET_WHOLE  # S4: a plan's digest is evidence; the guard's host digest is the pair (host, digest)
    blob = {f"c{i}": {"host": f"192.0.2.{i}", "peer": "x", "addr": "y", "host_digest": "z", "keep": i} for i in range(6)}
    out = redact(blob)
    for i in range(6):
        assert out[f"c{i}"]["keep"] == i
        assert not {"192.0.2.%d" % i, "x", "y", "z"} & set(map(str, out[f"c{i}"].values()))


def test_the_console_context_is_scoped():
    assert current_console_id() == "n1"
    with using_console("n2"):
        assert current_console_id() == "n2"
    assert current_console_id() == "n1"


# ------------------------------------------------------------------------------------------------ CLOSE-SWITCH part B: the by_client marker
async def test_the_marker_is_true_only_for_the_direct_call_and_false_for_every_other_caller():
    """``Dispatcher.call(by_client=True)`` (the MCP tool function) marks its one token; a runner's plain ``call`` leaves it False."""
    d = dispatcher(("n1",))
    await d.call(spec_of("n3ds_kill"), {}, None, "u1", by_client=True)
    await d.call(spec_of("n3ds_kill"), {}, None, "u2")
    marks = [token.by_client for _, token, _ in d.slots["n1"].registry.calls]
    assert marks == [True, False]
