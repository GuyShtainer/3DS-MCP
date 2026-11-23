"""M5-1 lane B (the Mac): the neutral step before input stops, ARM in gate check 7 and the "input on" step, a lost ARM or DISARM
reply settled by OP_QUERY and STATUS bytes 110 and 111, UNKNOWN that latches, bulk jobs that disarm what the link armed, and the
real hooks of the launch. The console is the real core, ``fakeconsole`` built with ``--arm`` (clang, run as a subprocess).
Loopback addresses and throwaway keys only."""

import dataclasses
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from tests.link.conftest import KEY as FAKE_KEY
from tests.link.scripted import status_payload
from tests.link.test_m6c import FakeClock, FakeSd, new_job, make_tree, ok, wait_for_job
from tests.link.test_m6c import Rig as TreeRig
from tests.link.test_m6c import scanned  # noqa: F401 - fixture
from tests.link.test_routing import CAPS_ALL, anyio_backend, closed_port, det  # noqa: F401 - fixture
from tests.server_helpers import Harness, build, n3ds_t_press, n3ds_t_read
from threeds_mcp.config import state_dir
from threeds_mcp.files import treejob
from threeds_mcp.install.link_launch import build_link_hooks
from threeds_mcp.ir import NEUTRAL_PACKET, send_neutral_udp
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armctl import release_link_armed
from threeds_mcp.link.armstate import arm_notice, armed_bits
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.detect import CAP_ARM
from threeds_mcp.input.tools import play_budget
from threeds_mcp.server.deadlines import read_budget
from threeds_mcp.server.facade import LumaCheck
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio
NO_ARM_CAPS = CAPS_ALL & ~(1 << CAP_ARM)
HALT_S = 2.0  # the calibration's default halt budget: the read tool's budget is the real ``read_budget`` of it, about 4 s


def neutral_recorder():
    """A neutral step that only notes when it ran."""
    times: list[float] = []

    def step() -> int:
        times.append(time.monotonic())
        return 3

    return step, times


def new_link(fake, *, neutral=None, scale: float = 1.0) -> link.Link:
    return link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, fake.port), clock=link.Clock(scale), io_timeout=10.0, neutral_step=neutral)


def read_status(fake) -> frames.Status:
    """One STATUS over a short connection of its own (the fake serves one connection at a time: call it between a tool's calls)."""
    with new_link(fake) as lk:
        done = lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())
    assert done.kind is ResultKind.OK, done
    return done.value  # type: ignore[return-value]


@pytest.fixture
def sent_frames(monkeypatch):
    """Every frame type the Mac sends, in order."""
    seen: list[int] = []
    original = link.LinkClient._send

    def recording(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        seen.append(frame_type)
        return original(self, frame_type, *args, **kwargs)

    monkeypatch.setattr(link.LinkClient, "_send", recording)
    return seen


@pytest.fixture
def lose_reply(monkeypatch):
    """``lose_reply(T_ARM)``: the next such command reaches the console and ran, and its reply never comes back (the Mac's read
    ends ``LinkLost`` and the settle starts)."""
    pending: set[int] = set()
    original = link.LinkClient.call_s

    def lossy(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if frame_type in pending:
            pending.discard(frame_type)
            self._send(frame_type, *args[:1])
            time.sleep(0.25)  # the console takes it from the socket and runs it before the Mac drops the connection
            raise link.LinkLost("the reply was lost (test)")
        return original(self, frame_type, *args, **kwargs)

    monkeypatch.setattr(link.LinkClient, "call_s", lossy)
    return pending.add


# ---- B1: the neutral step before an input stop ----------------------------------------------------------------------------
def test_an_input_disarm_with_no_neutral_step_is_refused_and_nothing_is_sent(fake, sent_frames):
    f = fake("--arm")
    with new_link(f) as lk:
        assert lk.arm(1).kind is ResultKind.OK
        sent_frames.clear()
        for bits in (1, 3):
            result = lk.arm(bits, disarm=True)
            assert (result.kind, result.code) == (ResultKind.REFUSED, "no_neutral_step"), result
    assert frames.T_DISARM not in sent_frames and sent_frames == []
    assert read_status(f).input_arm == 2  # still armed: nothing went out


def test_a_debugger_disarm_needs_no_neutral_step(fake):
    f = fake("--arm")
    with new_link(f) as lk:
        assert lk.arm(2).kind is ResultKind.OK
        assert lk.arm(2, disarm=True).kind is ResultKind.OK


def test_the_neutral_step_comes_before_the_disarm_frame_with_the_gaps_of_plan_4_3(fake, monkeypatch):
    """Three neutral packets at least 20 ms apart, then at least 50 ms before the DISARM frame (a local UDP listener times the packets)."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("127.0.0.1", 0))
    listener.settimeout(5.0)
    port = listener.getsockname()[1]
    arrivals: list[float] = []

    def listen() -> None:
        for _ in range(3):
            data, _addr = listener.recvfrom(64)
            assert data == NEUTRAL_PACKET
            arrivals.append(time.monotonic())

    thread = threading.Thread(target=listen)
    thread.start()
    f = fake("--arm")
    disarm_sent: list[float] = []
    original = link.LinkClient._send

    def stamping(self, frame_type, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if frame_type == frames.T_DISARM:
            disarm_sent.append(time.monotonic())
        return original(self, frame_type, *args, **kwargs)

    monkeypatch.setattr(link.LinkClient, "_send", stamping)
    with new_link(f, neutral=lambda: send_neutral_udp("127.0.0.1", port)) as lk:
        assert lk.arm(1).kind is ResultKind.OK
        assert lk.arm(1, disarm=True).kind is ResultKind.OK
    thread.join(5)
    listener.close()
    assert len(arrivals) == 3 and len(disarm_sent) == 1
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    assert all(g >= 0.019 for g in gaps), gaps
    assert disarm_sent[0] - arrivals[-1] >= 0.049, disarm_sent[0] - arrivals[-1]


def test_the_default_link_factory_builds_the_link_with_the_udp_neutral_step(monkeypatch):
    from threeds_mcp.server.linkrun import default_link_factory

    lk = default_link_factory(link.LinkTarget("127.0.0.1", FAKE_KEY, 1))
    assert lk._neutral_step is not None


def test_a_failing_neutral_step_stops_the_input_disarm_and_nothing_is_sent(fake, sent_frames):
    """Fail closed (review N3): when the neutral packets could not be sent, input stays on and no DISARM frame goes out."""
    f = fake("--arm")

    def broken() -> int:
        raise OSError("no route (test)")

    with new_link(f, neutral=broken) as lk:
        assert lk.arm(1).kind is ResultKind.OK
        sent_frames.clear()
        result = lk.arm(1, disarm=True)
        assert (result.kind, result.code) == (ResultKind.REFUSED, "neutral_failed"), result
        assert frames.T_DISARM not in sent_frames
        assert lk.arm(2, disarm=True).kind is ResultKind.OK  # a debugger stop needs no neutral step
    assert read_status(f).input_arm == 2


def test_a_failing_neutral_step_does_not_keep_a_release_from_going(fake):
    """NET_RELEASE and REBOOT go on: the console ends input itself when it hands the network back or restarts."""
    f = fake("--arm")

    def broken() -> int:
        raise OSError("no route (test)")

    with new_link(f, neutral=broken) as lk:
        assert lk.net_release(1).kind is ResultKind.OK


def test_net_release_and_reboot_run_the_neutral_step_first(fake):
    """The P12 line of PLAN 4.3: the console ends the link and its input on both."""
    order: list[str] = []
    f = fake("--arm", "--running-title", "0004000000123400")  # a running title: REBOOT is refused after the step
    with new_link(f, neutral=lambda: order.append("neutral") or 3, scale=100) as lk:  # type: ignore[func-returns-value]
        original = lk.new_op_id
        lk.new_op_id = lambda *a, **k: (order.append("op"), original(*a, **k))[1]  # type: ignore[method-assign]
        lk.net_release(1)
        assert order[:2] == ["neutral", "op"], order
        order.clear()
        assert lk.reboot().kind is ResultKind.FAILED  # running title: needs force
        assert order[0] == "neutral", order


# ---- B5: ARM and the existing proofs, in gate check 7 ----------------------------------------------------------------------
class ProofGdb:
    """The gate's port-4000 proof, standing on the fake's STATUS byte 111: the debugger answers when the byte is 1 or 2."""

    def __init__(self, fake, rig, version: str = "v13.4") -> None:
        self.fake, self.rig, self.checks, self.version = fake, rig, 0, version

    async def check(self) -> LumaCheck:
        self.checks += 1
        return LumaCheck(True, self.version, read_status(self.fake).debugger_arm in (1, 2))


class ArmRig:
    """The real gate over a ``fakeconsole --arm``: ``n3ds_t_read5`` needs the debugger (check 7), ``n3ds_t_press5`` plays input."""

    def __init__(self, fake, isolated_env, *options: str, caps: int = CAPS_ALL, target_ok: bool = True, wire: bool = True,
                 dead_port: bool = False, luma: str = "v13.4") -> None:
        self.fake = fake("--arm", *options)
        table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
        table.refresh()
        port = closed_port() if dead_port else self.fake.port  # a console the Mac cannot connect to: nothing can be sent
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, port) if target_ok else None
        self.neutral, self.neutral_times = neutral_recorder()
        self.arms: list[tuple[int, bool]] = []
        self.runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=self._factory)
        specs = [ToolSpec("n3ds_t_read5", n3ds_t_read, Kind.CONSOLE, "test read", read_budget(HALT_S), needs_gdb=True),
                 ToolSpec("n3ds_t_press5", n3ds_t_press, Kind.CONSOLE, "test press", play_budget([100]))]  # the REAL budgets (B1)
        self.h: Harness = build(specs=specs, directory=isolated_env)
        self.h.rig.gdb.check = ProofGdb(self.fake, self.h.rig, luma).check  # type: ignore[method-assign]
        if wire:
            self.h.gate.arm_link = ArmLink(self.runner)

    def _factory(self, target: link.LinkTarget) -> link.Link:
        lk = link.Link(target, clock=link.Clock(5.0), io_timeout=10.0, neutral_step=self.neutral)
        original = lk.arm

        def counting(bits, *, disarm=False):  # noqa: ANN001
            self.arms.append((bits, disarm))
            return original(bits, disarm=disarm)

        lk.arm = counting  # type: ignore[method-assign]
        return lk

    async def text(self, tool: str, **kw) -> str:
        return await self.h.text(tool, **kw)

    def byte(self, which: str) -> int | None:
        status = read_status(self.fake)
        return status.input_arm if which == "input" else status.debugger_arm


@pytest.fixture
def arm_rig(fake, isolated_env):
    return lambda *options, **kw: ArmRig(fake, isolated_env, *options, **kw)


async def test_check_7_sends_arm_when_port_4000_is_closed_and_then_the_proof_passes(arm_rig):
    r = arm_rig()
    assert r.byte("debugger") == 0
    assert (await r.text("n3ds_t_read5")).startswith("OK")
    assert r.arms == [(2, False)] and r.h.rig.gdb.check.__self__.checks == 2  # the proof twice: before the ARM and after it
    assert r.byte("debugger") == 2


async def test_check_7_with_the_debugger_already_on_sends_nothing(arm_rig):
    r = arm_rig("--arm-hand", "2")
    assert (await r.text("n3ds_t_read5")).startswith("OK")
    assert r.arms == []


async def test_check_7_without_the_arm_capability_is_refused_debugger_off_and_sends_nothing(arm_rig, sent_frames):
    r = arm_rig(caps=NO_ARM_CAPS)
    text = await r.text("n3ds_t_read5")
    assert text.startswith("REFUSED debugger_off"), text
    assert r.arms == [] and frames.T_ARM not in sent_frames


async def test_check_7_without_a_link_key_is_refused_debugger_off(arm_rig):
    r = arm_rig(target_ok=False)
    assert (await r.text("n3ds_t_read5")).startswith("REFUSED debugger_off")
    assert r.arms == []


async def test_check_7_an_ok_arm_followed_by_a_failed_proof_is_failed_not_refused(arm_rig):
    """The console says the ARM worked (answers 1), the byte still reads 0 (forced), port 4000 does not answer: a service may be
    on, so FAILED, which says the debugger may be on."""
    r = arm_rig("--arm-byte-debugger", "0")
    text = await r.text("n3ds_t_read5")
    assert text.startswith("FAILED") and "may be on" in text, text
    assert r.arms == [(2, False)] and read_latch(state_dir()) is None


async def test_check_7_an_arm_the_console_refuses_is_failed(arm_rig):
    r = arm_rig("--arm-state", "3")  # the console answers state 3 (failed) for the debugger
    text = await r.text("n3ds_t_read5")
    assert text.startswith("FAILED"), text
    assert r.arms == [(2, False)]


# ---- B5: UNKNOWN, latched ------------------------------------------------------------------------------------------------
UNREADABLE = [("--arm-byte-debugger", "255"), ("--arm-byte-debugger", "7"), ("--status-len", "111")]


@pytest.mark.parametrize("opts", UNREADABLE, ids=["0xff", "out_of_range", "short_status_111"])
async def test_a_lost_arm_reply_with_an_unreadable_byte_is_unknown_latched_and_the_next_call_is_refused(arm_rig, lose_reply, opts):
    r = arm_rig(*opts)
    lose_reply(frames.T_ARM)
    text = await r.text("n3ds_t_read5")
    assert "UNKNOWN" in text and text.startswith("LATCH SET") and "does not say what each service did" in text, text  # this cause, not another
    assert r.h.rig.guard.latch_calls and r.h.rig.guard.latch_reason, r.h.rig.guard.latch_calls  # the latch is written (to the guard)
    again = await r.text("n3ds_t_read5")
    assert "REFUSED latch_set" in again, again


async def test_a_lost_input_arm_reply_with_an_unreadable_byte_is_unknown_latched_and_the_next_call_is_refused(arm_rig, lose_reply, monkeypatch):
    """Input starts at 0 (so the Mac sends ARM) and the byte reads unreadable at the check afterwards: the fake cannot show both
    at once, so the STATUS decode drops byte 110 from the second STATUS of the call on."""
    r = arm_rig()
    reads = {"n": 0}
    original = link.LinkClient.status_info

    def status_info(self):  # noqa: ANN001
        status = original(self)
        reads["n"] += 1
        return status if reads["n"] == 1 else dataclasses.replace(status, input_arm=None)

    monkeypatch.setattr(link.LinkClient, "status_info", status_info)
    lose_reply(frames.T_ARM)
    text = await r.text("n3ds_t_press5")
    assert "UNKNOWN" in text and text.startswith("LATCH SET") and "does not say what each service did" in text, text
    assert r.h.rig.guard.latch_calls and r.h.rig.guard.latch_reason
    monkeypatch.undo()
    assert "REFUSED latch_set" in await r.text("n3ds_t_press5")


# ---- B3: "input on" ------------------------------------------------------------------------------------------------------
async def test_input_off_means_arm_bit_1_and_a_health_check_is_due_and_no_input_is_sent(arm_rig):
    r = arm_rig()
    text = await r.text("n3ds_t_press5")
    assert text.startswith("REFUSED health_due") and "n3ds_ir_health" in text, text
    assert r.arms == [(1, False)] and r.h.rig.guard.plays == []
    assert r.byte("input") == 2
    assert r.h.gate.link.due  # the health check is owed
    again = await r.text("n3ds_t_press5")  # input is on now: no second ARM, the check is still owed
    assert again.startswith("REFUSED health_due") and r.arms == [(1, False)]


@pytest.mark.parametrize("hand", ["1", "3"])
async def test_input_already_on_sends_no_arm_and_plays(arm_rig, hand):
    r = arm_rig("--arm-hand", hand)
    assert (await r.text("n3ds_t_press5")).startswith("OK")
    assert r.arms == [] and len(r.h.rig.guard.plays) == 1


async def test_a_console_that_does_not_carry_byte_110_keeps_the_old_behaviour(arm_rig):
    r = arm_rig("--status-len", "110")
    assert (await r.text("n3ds_t_press5")).startswith("OK")
    assert r.arms == []


async def test_a_gate_without_the_arm_service_never_sends_arm(arm_rig):
    r = arm_rig(wire=False)
    assert (await r.text("n3ds_t_press5")).startswith("OK") and r.arms == []


# ---- B5: a lost ARM reply, settled by OP_QUERY and the bytes ----------------------------------------------------------------
BITS = [(1, "input"), (2, "debugger"), (3, "both")]


def forced(value: int) -> list[str]:
    return ["--arm-byte-input", str(value), "--arm-byte-debugger", str(value)]


@pytest.mark.parametrize(("bits", "label"), BITS)
@pytest.mark.parametrize(("byte", "kind"), [(2, ResultKind.OK), (1, ResultKind.OK), (0, ResultKind.FAILED)])
def test_a_lost_arm_reply_is_settled_by_op_query_and_then_the_bytes(fake, lose_reply, bits, label, byte, kind):
    f = fake("--arm", *forced(byte))
    with new_link(f) as lk:
        lose_reply(frames.T_ARM)
        result = lk.arm(bits)
    assert result.kind is kind, (label, byte, result)
    assert result.proof == "status_byte"  # the answer came from OP_QUERY done ok and then bytes 110 and 111
    if byte == 2:
        assert "already on" not in result.message and result.value == (2,) * len(result.value)
    if byte == 1:
        assert "already on" in result.message
    if byte == 0:
        assert "off at the check" in result.message and "the start failed" not in result.message and not result.latches


def test_a_lost_arm_reply_names_only_the_service_that_is_off(fake, lose_reply):
    f = fake("--arm", "--arm-byte-input", "2", "--arm-byte-debugger", "0")
    with new_link(f) as lk:
        lose_reply(frames.T_ARM)
        result = lk.arm(3)
    assert result.kind is ResultKind.FAILED and "debugger off at the check" in result.message and "input off" not in result.message


# ---- B5: a lost DISARM reply -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("bits", "label"), BITS)
@pytest.mark.parametrize(("byte", "kind", "word"), [(0, ResultKind.OK, ""), (1, ResultKind.OK, "not ours"), (2, ResultKind.FAILED, "still on")])
def test_a_lost_disarm_reply_is_settled_by_op_query_and_then_the_bytes(fake, lose_reply, bits, label, byte, kind, word):
    f = fake("--arm", *forced(byte))
    neutral, times = neutral_recorder()
    with new_link(f, neutral=neutral) as lk:
        lose_reply(frames.T_DISARM)
        result = lk.arm(bits, disarm=True)
    assert result.kind is kind, (label, byte, result)
    assert result.proof == "status_byte"
    assert len(times) == (1 if bits & 1 else 0)  # the neutral step ran once, before the frame, for an input stop only
    if word:
        assert word in result.message


@pytest.mark.parametrize("opts", [("--arm-byte-input", "255"), ("--arm-byte-input", "9"), ("--status-len", "110")],
                         ids=["0xff", "out_of_range", "short_status_110"])
@pytest.mark.parametrize("disarm", [False, True])
def test_a_lost_reply_with_an_unreadable_byte_is_unknown_and_latches(fake, lose_reply, opts, disarm):
    f = fake("--arm", *opts)
    neutral, _ = neutral_recorder()
    with new_link(f, neutral=neutral) as lk:
        lose_reply(frames.T_DISARM if disarm else frames.T_ARM)
        result = lk.arm(1, disarm=disarm)
    assert result.kind is ResultKind.UNKNOWN and result.latches, result


async def test_a_lost_input_disarm_reply_at_the_gate_edge_is_never_weakened(fake):
    """Pure-function check of the same rule: ``unknown`` wins over ``failed`` when one byte is unreadable and the other says still on."""
    base = frames.decode_status(__import__("tests.link.scripted", fromlist=["x"]).status_payload(tail={"input_arm": 2, "debugger_arm": 2}))
    mixed = dataclasses.replace(base, input_arm=None)
    assert link._arm_from_status("DISARM", 3, True, mixed).kind is ResultKind.UNKNOWN


# ---- B5: "started" in the scripted console is in test_settle_script.py (same boot asks again, a newer boot is UNKNOWN) -------
# ---- B4: bulk jobs disarm what the link armed ----------------------------------------------------------------------------
def test_release_link_armed_disarms_what_the_link_armed_with_the_neutral_step_and_reads_status_again(fake, sent_frames):
    f = fake("--arm")
    neutral, times = neutral_recorder()
    with new_link(f, neutral=neutral) as lk:
        assert lk.arm(3).kind is ResultKind.OK
        sent_frames.clear()
        assert release_link_armed(lk) is None
    assert len(times) == 1 and sent_frames.count(frames.T_DISARM) == 1
    after = read_status(f)
    assert (after.input_arm, after.debugger_arm) == (0, 0)


def test_release_link_armed_does_nothing_when_nothing_is_armed(fake, sent_frames):
    f = fake("--arm")
    with new_link(f) as lk:
        assert release_link_armed(lk) is None
    assert frames.T_DISARM not in sent_frames


def test_a_service_on_by_hand_is_never_disarmed_by_the_mac(fake, sent_frames):
    f = fake("--arm", "--arm-hand", "3")
    neutral, times = neutral_recorder()
    with new_link(f, neutral=neutral) as lk:
        assert release_link_armed(lk) is None  # nothing the link armed: the tool's own refusal ("armed") still stands
        assert lk.arm(3, disarm=True).kind is ResultKind.OK  # an explicit DISARM is "not ours": the console leaves it on
    after = read_status(f)
    assert (after.input_arm, after.debugger_arm) == (1, 1)


def test_release_link_armed_is_failed_when_a_service_stays_on(fake):
    f = fake("--arm", "--arm-byte-debugger", "2")  # byte 111 reads 2 whatever the DISARM did
    with new_link(f) as lk:
        result = release_link_armed(lk)
    assert result is not None and (result.kind, result.code) == (ResultKind.FAILED, "still_on"), result


def test_release_link_armed_without_a_neutral_step_is_refused_for_input(fake):
    f = fake("--arm")
    with new_link(f) as lk:
        assert lk.arm(1).kind is ResultKind.OK
        result = release_link_armed(lk)
    assert result is not None and (result.kind, result.code) == (ResultKind.REFUSED, "no_neutral_step")


async def test_a_folder_copy_disarms_what_the_link_armed_first_and_a_hand_armed_service_keeps_the_refusal(fake, isolated_env, tmp_path, monkeypatch):
    real = treejob.tree_problems
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [p for p in real(status) if "armed" in p])  # the fake carries no battery
    t = TreeRig(fake, isolated_env, tmp_path, "--arm")
    neutral, times = neutral_recorder()
    t.runner._factory = lambda target: link.Link(target, clock=link.Clock(5.0), io_timeout=10.0, neutral_step=neutral)
    with new_link(t.fake) as lk:
        assert lk.arm(3).kind is ResultKind.OK  # the link armed both
    src = make_tree(tmp_path, 3)
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-arm")
    assert text.startswith("OK") and "started" in text, text
    wait_for_job(t.jobs.get(None))
    assert len(times) == 1
    after = read_status(t.fake)
    assert (after.input_arm, after.debugger_arm) == (0, 0)


async def test_a_folder_copy_with_a_service_on_by_hand_is_still_refused(fake, isolated_env, tmp_path, monkeypatch):
    real = treejob.tree_problems
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [p for p in real(status) if "armed" in p])
    t = TreeRig(fake, isolated_env, tmp_path, "--arm", "--arm-hand", "3")
    neutral, times = neutral_recorder()
    t.runner._factory = lambda target: link.Link(target, clock=link.Clock(5.0), io_timeout=10.0, neutral_step=neutral)
    src = make_tree(tmp_path, 2)
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-hand")
    assert not text.startswith("OK") and "armed" in text, text
    assert times == []  # nothing was disarmed
    assert read_status(t.fake).input_arm == 1


# ---- N11: the real hooks of the launch, with the real model -------------------------------------------------------------
async def test_n11_the_real_hooks_arm_then_disarm_with_the_real_model(fake, isolated_env):
    """No ``--arm-state``: ARM answers 1 (started by the link), byte 111 reads 2, and DISARM stops it (byte 0)."""
    f = fake("--arm")
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", FAKE_KEY, f.port)
    runner = LinkRunner(table, GrantView(), link_target=lambda: target,
                        link_factory=lambda t: link.Link(t, clock=link.Clock(5.0), io_timeout=10.0))
    hooks = build_link_hooks(runner)
    session = SimpleNamespace(time_left_s=lambda: 100.0, mark_effect_pending=lambda e: None, clear_effect_pending=lambda: None)
    assert await hooks.arm(session) is True
    assert read_status(f).debugger_arm == 2
    assert await hooks.disarm(session) == ""
    assert read_status(f).debugger_arm == 0


# ---- the notice for a service the link left on ---------------------------------------------------------------------------
def test_arm_notice_names_the_service_and_the_way_out_and_the_low_memory_cause_when_it_is_known():
    base = frames.decode_status(__import__("tests.link.scripted", fromlist=["x"]).status_payload(tail={"input_arm": 2, "debugger_arm": 0}))
    assert armed_bits(base) == 1
    text = arm_notice(base)
    assert text and "input" in text and "Stop" in text and "Nothing was stopped for you" in text
    none = dataclasses.replace(base, input_arm=0)
    assert armed_bits(none) == 0


def test_the_route_table_keeps_the_notice_after_a_loss_until_a_status_shows_nothing_armed():
    base = frames.decode_status(__import__("tests.link.scripted", fromlist=["x"]).status_payload(tail={"input_arm": 2, "debugger_arm": 2}))
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    table.mark_lost("the link was lost (test)")
    table.note_status(base)
    assert table.arm_notice and "input" in table.arm_notice and "debugger" in table.arm_notice
    assert table.describe()["console"]["arm_notice"] == table.arm_notice
    table.note_status(dataclasses.replace(base, input_arm=0, debugger_arm=0))
    assert table.arm_notice is None
    assert "arm_notice" not in table.describe().get("console", {})


# ---- N8: the fake's own usage rule ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("args", [["--arm-hand", "1"], ["--arm-byte-input", "2"], ["--arm-byte-debugger", "2"]])
def test_the_fake_refuses_arm_hand_and_arm_byte_without_arm(fakeconsole, args):
    import subprocess

    done = subprocess.run([str(fakeconsole), "--port", "0", *args], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 2, done
    assert "usage" in done.stderr


# ---- N2: a release that could not stop a service says so ------------------------------------------------------------------
def test_net_release_names_a_service_the_console_could_not_stop(fake):
    """The fake cannot show a menu that refuses the disarm, so the byte is forced: STATUS still reads 2 at the end of the wait."""
    f = fake("--arm", "--arm-byte-input", "2")
    with new_link(f, neutral=lambda: 3) as lk:
        result = lk.net_release(1)
    assert result.kind is ResultKind.OK and "input still on from the link" in result.message and "debugger" not in result.message, result


def test_net_release_with_nothing_armed_adds_no_note(fake):
    f = fake("--arm")
    with new_link(f, neutral=lambda: 3) as lk:
        result = lk.net_release(1)
    assert result.kind is ResultKind.OK and "still on" not in result.message


def test_net_release_when_the_console_is_already_gone_stays_ok(fake):
    f = fake("--arm", "--drop-after-frame", "4")  # the status read after the release is cut
    with new_link(f, neutral=lambda: 3) as lk:
        result = lk.net_release(1)
    assert result.kind is ResultKind.OK and "still on" not in result.message  # the read after the release meets no console: it says nothing


# ---- fix lane: B1, the arming step has its own time (the tools' REAL budgets: a play's is about 2 s, a read's about 4 s) ----------
def test_the_real_budgets_are_short_so_the_step_cannot_live_inside_them():
    """The seam of B1: the arming step's own time is 40 s, the tool's whole budget a few seconds."""
    from threeds_mcp.server.linkarm import ARM_STEP_S
    from threeds_mcp.server.linkrun import FILE_MARGIN_S

    assert play_budget([100]).deadline_s < FILE_MARGIN_S and read_budget(HALT_S).deadline_s < FILE_MARGIN_S
    assert ARM_STEP_S > FILE_MARGIN_S


async def test_b1_a_short_play_on_a_console_with_input_off_arms_in_its_own_time(arm_rig):
    r = arm_rig()
    text = await r.text("n3ds_t_press5")
    assert text.startswith("REFUSED health_due"), text  # never FAILED link_error: "no time left to connect"
    assert r.arms == [(1, False)] and r.byte("input") == 2


async def test_b1_a_short_read_with_the_debugger_off_arms_in_its_own_time(arm_rig):
    r = arm_rig()
    assert (await r.text("n3ds_t_read5")).startswith("OK")
    assert r.arms == [(2, False)] and r.byte("debugger") == 2


async def test_b1_extra_time_moves_the_deadline_out_and_back_by_what_the_step_did_not_use(isolated_env):
    """The arming step runs in room of its own: when it ends the tool still has the time it had before it."""
    import time

    seen: dict[str, float] = {}

    async def n3ds_t_extra(session):  # noqa: ANN001, ANN202
        before = session.time_left_s()
        async with session.extra_time(40.0):
            seen["inside"] = session.time_left_s()
            time.sleep(0.05)  # a real wait the deadline's clock sees
        seen["before"], seen["after"] = before, session.time_left_s()
        from threeds_mcp.server.results import ok as ok_result

        return ok_result("done")

    h = build(specs=[ToolSpec("n3ds_t_extra", n3ds_t_extra, Kind.CONSOLE, "extra time", read_budget(HALT_S))])
    assert (await h.text("n3ds_t_extra")).startswith("OK")
    assert seen["inside"] > seen["before"] + 39.0  # room for the step
    assert abs(seen["after"] - seen["before"]) < 0.02  # the step's 0.05 s were not taken from the tool's own budget


async def test_b1_input_on_by_hand_never_fails_a_play_when_nothing_can_be_read(arm_rig):
    """The STATUS read fails (the console cannot be reached): nothing was sent, so the play goes the old way and is not FAILED."""
    r = arm_rig(dead_port=True)
    text = await r.text("n3ds_t_press5")
    assert text.startswith("OK"), text
    assert r.arms == [] and len(r.h.rig.guard.plays) == 1


async def test_b1_check_7_with_nothing_sent_is_refused_debugger_off_as_before(arm_rig):
    r = arm_rig(dead_port=True)
    text = await r.text("n3ds_t_read5")
    assert text.startswith("REFUSED debugger_off"), text  # not FAILED link_error
    assert read_latch(state_dir()) is None


async def test_b1_a_status_a_few_seconds_old_that_says_input_is_on_saves_the_read(arm_rig, sent_frames):
    r = arm_rig("--arm-hand", "1")
    r.runner.routes.note_status(read_status(r.fake))  # the route table's STATUS: byte 110 reads 1
    sent_frames.clear()
    assert (await r.text("n3ds_t_press5")).startswith("OK")
    assert frames.T_STATUS not in sent_frames and r.arms == []


# ---- fix lane: S1, a refusal after an OK ARM is FAILED ----------------------------------------------------------------------
async def test_s1_a_luma_version_outside_the_accepted_ones_after_an_arm_is_failed_and_says_the_debugger_is_on(arm_rig):
    r = arm_rig(luma="v0.0-not-accepted")
    text = await r.text("n3ds_t_read5")
    assert text.startswith("FAILED luma_version") and "debugger the link started is on" in text, text
    assert r.arms == [(2, False)] and r.byte("debugger") == 2


async def test_s1_the_same_version_with_the_debugger_on_already_is_still_refused(arm_rig):
    r = arm_rig("--arm-hand", "2", luma="v0.0-not-accepted")
    assert (await r.text("n3ds_t_read5")).startswith("REFUSED luma_version")
    assert r.arms == []


# ---- fix lane: S2, the debugger check 7's ARM started is the link's to stop after the kill ----------------------------------
async def test_s2_a_launch_whose_check_7_started_the_debugger_gets_its_disarm_after_the_kill(fake, isolated_env, monkeypatch):
    from tests.link.test_m7_2 import TID, RealHooks, arm_runner, x7_rig

    f = fake("--titles", "--arm", "--title", f"{TID:016X}:1:100:o")
    sent: list[bool] = []
    original = link.Link.arm

    def counting(self, bits, *, disarm=False):  # noqa: ANN001
        sent.append(disarm)
        return original(self, bits, disarm=disarm)

    monkeypatch.setattr(link.Link, "arm", counting)
    runner = arm_runner(f)
    ctx, g, h = await x7_rig(state_dir(), RealHooks(runner))
    try:
        g.client.check = ProofGdb(f, None).check  # type: ignore[method-assign]
        h.gate.arm_link = ArmLink(runner)
        assert read_status(f).debugger_arm == 0
        assert (await h.text("n3ds_launch", app="linkapp")).startswith("OK")
        assert read_status(f).debugger_arm == 2
        assert (await h.text("n3ds_kill", target="linkapp")).startswith("OK")
    finally:
        await ctx.__aexit__(None, None, None)
    assert sent == [False, False, True], sent  # check 7's ARM, the hook's ARM (answered "already on"), the one DISARM
    assert read_status(f).debugger_arm == 0


async def test_s2_the_hook_counts_check_7s_arm_as_started_only_when_the_console_said_so(fake):
    f = fake("--arm", "--arm-hand", "2")
    runner = LinkRunner(RouteTable(lambda: det(), lambda: 0.0), GrantView(), link_target=lambda: link.LinkTarget("127.0.0.1", FAKE_KEY, f.port),
                        link_factory=lambda t: link.Link(t, clock=link.Clock(5.0), io_timeout=10.0))
    runner.routes.refresh()
    hooks = build_link_hooks(runner)
    session = SimpleNamespace(time_left_s=lambda: 100.0, mark_effect_pending=lambda e: None, clear_effect_pending=lambda: None,
                              debugger_started_by_link=False)
    assert await hooks.arm(session) is False  # on by hand: not ours


# ---- fix lane: S3, the low-memory words reach the user in the call's own result ---------------------------------------------
def low_status() -> frames.Status:
    return frames.decode_status(status_payload(free_system=1, floor=100, tail={"input_arm": 0, "debugger_arm": 0}))


async def run_on(runner: LinkRunner, call):  # noqa: ANN001, ANN201
    session = SimpleNamespace(time_left_s=lambda: 100.0, mark_effect_pending=lambda e: None, clear_effect_pending=lambda: None)
    return await runner.run(session, "n3ds_title_list", "probe", call)


async def test_s3_the_first_result_after_a_loss_carries_the_notice_once_in_words_for_a_link_that_is_back(fake):
    f = fake("--arm", "--arm-byte-input", "2")
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    runner = LinkRunner(table, GrantView(), link_target=lambda: link.LinkTarget("127.0.0.1", FAKE_KEY, f.port),
                        link_factory=lambda t: link.Link(t, clock=link.Clock(5.0), io_timeout=10.0))
    table.mark_lost("the link was lost (test)")
    first = await run_on(runner, lambda lk, b: lk.arm(2))
    assert "stayed on" in first.text and "still the Mac's" in first.text and "start the link again" not in first.text.split("To stop")[0], first.text
    assert first.data["notice"] in first.text
    second = await run_on(runner, lambda lk, b: lk.arm(2))
    assert "stayed on" not in second.text and "notice" not in second.data
    assert table.arm_notice  # n3ds_status keeps showing it while the service is on


async def test_s3_a_call_that_ends_unproven_with_the_console_low_on_memory_says_so_and_how_to_fix_it(fake, monkeypatch):
    f = fake("--arm")
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    runner = LinkRunner(table, GrantView(), link_target=lambda: link.LinkTarget("127.0.0.1", FAKE_KEY, f.port),
                        link_factory=lambda t: link.Link(t, clock=link.Clock(5.0), io_timeout=10.0))
    original = link.LinkClient.status_info
    monkeypatch.setattr(link.LinkClient, "status_info", lambda self: dataclasses.replace(original(self), free_system=1, floor=100))

    def call(lk, b):  # noqa: ANN001, ANN202
        lk.arm(2)  # reads STATUS: the console is low on memory
        return link._unknown("no_reconnect", "the link did not come back (test)")

    result = await run_on(runner, call)
    assert result.cls.value == "UNKNOWN" and "low memory" in result.text and "Close any open applet" in result.text, result.text
    assert "Rosalina menu" in result.data["notice"]


def test_s3_a_folder_copy_whose_link_comes_back_low_on_memory_says_so_in_its_status_before_it_goes_on(scanned):
    plan, clock = scanned(4), FakeClock()
    sd = FakeSd(clock)
    sd.cut_at_stat[10] = 20  # the link drops for 20 s and comes back
    down_status = sd.status

    def status():  # noqa: ANN202
        answer = down_status()  # still lost while the link is down; low memory once it is back
        return ok(low_status()) if answer.kind is ResultKind.OK else answer

    sd.status = status  # type: ignore[method-assign]
    job = new_job(plan, sd, clock)
    seen: list[str | None] = []
    original = job._wait_link

    def watching() -> bool:
        back = original()
        seen.append(job.snapshot()["notice"])  # the notice stands the moment the link is back, before any more is sent
        return back

    job._wait_link = watching  # type: ignore[method-assign]
    job.run()
    assert seen and seen[0] and "Close any open applet" in seen[0] and "low memory" in seen[0], seen
    assert job.state == "done" and job.snapshot()["notice"] == seen[0]


# ---- fix lane: S4, the check after NET_RELEASE waits out the console's own disarm -------------------------------------------
def test_s4_a_disarm_the_console_makes_a_moment_after_its_ok_is_not_reported_as_still_on(fake, monkeypatch):
    """The console replies OK first and disarms after: the first read sees 2, the next 0. Only a byte that still reads 2 at the end counts."""
    f = fake("--arm")
    reads = {"n": 0}
    original = link.LinkClient.status_info

    def racing(self):  # noqa: ANN001
        status = original(self)
        reads["n"] += 1
        return dataclasses.replace(status, input_arm=2 if reads["n"] <= 3 else 0)  # the first reads (the release's own among them) race

    monkeypatch.setattr(link.LinkClient, "status_info", racing)
    with new_link(f, neutral=lambda: 3, scale=10) as lk:
        result = lk.net_release(1)
    assert result.kind is ResultKind.OK and "still on" not in result.message, result
    assert reads["n"] >= 3


def test_s4_a_byte_that_still_reads_2_at_the_end_of_the_wait_is_named(fake):
    f = fake("--arm", "--arm-byte-input", "2")
    with new_link(f, neutral=lambda: 3, scale=10) as lk:
        result = lk.net_release(1)
    assert result.kind is ResultKind.OK and "input still on from the link" in result.message, result


# ---- fix lane: S5, a refusal after a DISARM is FAILED; a cancel during check 7's ARM is a line that matches the latch ---------
def test_s5_after_disarm_makes_a_refusal_failed_and_names_what_was_stopped():
    from threeds_mcp.link.armctl import after_disarm

    refused = link._refused("not_granted", "the folder is not granted")
    out = after_disarm(refused, 3)
    assert out.kind is ResultKind.FAILED and "input and the debugger was stopped" in out.message and "not granted" in out.message, out
    assert after_disarm(refused, 0) is refused  # nothing was stopped: still REFUSED
    unknown = link._unknown("x", "y")
    assert after_disarm(unknown, 3) is unknown


async def test_s5_a_folder_copy_refused_after_the_link_armed_input_was_stopped_is_failed(fake, isolated_env, tmp_path, monkeypatch):
    real = treejob.tree_problems
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [p for p in real(status) if "armed" in p])
    t = TreeRig(fake, isolated_env, tmp_path, "--arm")
    neutral, _times = neutral_recorder()
    t.runner._factory = lambda target: link.Link(target, clock=link.Clock(5.0), io_timeout=10.0, neutral_step=neutral)
    with new_link(t.fake) as lk:
        assert lk.arm(1).kind is ResultKind.OK
    src = make_tree(tmp_path, 2)
    text = await t.text("n3ds_tree_put", local=str(src), path="/not-a-granted-folder/x")  # the Mac's wall refuses it after the DISARM
    assert text.startswith("FAILED") and "stopped (DISARM)" in text, text
    assert read_status(t.fake).input_arm == 0


async def test_s5_a_cancel_during_check_7s_arm_writes_a_transcript_line_that_matches_the_latch(arm_rig, monkeypatch):
    import anyio

    r = arm_rig()
    original = link.Link.arm

    def slow(self, bits, *, disarm=False):  # noqa: ANN001
        time.sleep(0.6)  # the ARM thread cannot be cut: the cancel meets it with the effect pending
        return original(self, bits, disarm=disarm)

    monkeypatch.setattr(link.Link, "arm", slow)
    proof = r.h.rig.gdb.check

    async def proof_after_a_checkpoint(*a, **k):  # noqa: ANN002, ANN003, ANN202
        await anyio.sleep(0)  # the first await after the ARM thread returns: the cancel is delivered here, with the ARM sent
        return await proof(*a, **k)

    r.h.rig.gdb.check = proof_after_a_checkpoint  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(r.text, "n3ds_t_read5")
        await anyio.sleep(0.3)
        tg.cancel_scope.cancel()
    lines = [e for e in r.h.rig.run.entries if e["tool"] == "n3ds_t_read5"]
    assert len(lines) == 1 and lines[-1]["class"] == "FAILED" and lines[-1]["reason"] == "cancelled", lines  # never "REFUSED: nothing was sent"
    assert bool(lines[-1]["latch"]) == bool(r.h.rig.guard.latch_calls)  # the line matches the latch (the ARM was answered, so none)
    assert r.byte("debugger") == 2  # and the debugger really is on, which the line says
