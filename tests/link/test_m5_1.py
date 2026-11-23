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
from tests.link.test_m6c import Rig as TreeRig
from tests.link.test_m6c import make_tree, wait_for_job
from tests.link.test_routing import CAPS_ALL, anyio_backend, det  # noqa: F401 - fixture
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
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import LumaCheck
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio
NO_ARM_CAPS = CAPS_ALL & ~(1 << CAP_ARM)
LONG = ToolBudget.of(60.0)  # the ARM step wants the file-tool margin (6 s) left in the call's budget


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


def test_a_failing_neutral_step_still_lets_the_disarm_go(fake):
    f = fake("--arm")

    def broken() -> int:
        raise OSError("no route (test)")

    with new_link(f, neutral=broken) as lk:
        assert lk.arm(1).kind is ResultKind.OK
        assert lk.arm(1, disarm=True).kind is ResultKind.OK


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

    def __init__(self, fake, rig) -> None:
        self.fake, self.rig, self.checks = fake, rig, 0

    async def check(self) -> LumaCheck:
        self.checks += 1
        return LumaCheck(True, "v13.4", read_status(self.fake).debugger_arm in (1, 2))


class ArmRig:
    """The real gate over a ``fakeconsole --arm``: ``n3ds_t_read5`` needs the debugger (check 7), ``n3ds_t_press5`` plays input."""

    def __init__(self, fake, isolated_env, *options: str, caps: int = CAPS_ALL, target_ok: bool = True, wire: bool = True) -> None:
        self.fake = fake("--arm", *options)
        table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
        table.refresh()
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port) if target_ok else None
        self.neutral, self.neutral_times = neutral_recorder()
        self.arms: list[tuple[int, bool]] = []
        self.runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=self._factory)
        specs = [ToolSpec("n3ds_t_read5", n3ds_t_read, Kind.CONSOLE, "test read", LONG, needs_gdb=True),
                 ToolSpec("n3ds_t_press5", n3ds_t_press, Kind.CONSOLE, "test press", LONG)]
        self.h: Harness = build(specs=specs, directory=isolated_env)
        self.h.rig.gdb.check = ProofGdb(self.fake, self.h.rig).check  # type: ignore[method-assign]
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
    assert "UNKNOWN" in text and text.startswith("LATCH SET"), text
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
    assert "UNKNOWN" in text and text.startswith("LATCH SET"), text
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
def test_the_fake_does_not_show_a_started_state_so_the_scripted_rows_stand():
    """The fake console answers OP_QUERY done ok or not seen for ARM and DISARM; a ``started`` ARM needs a scripted console, and
    its two rows (same boot count asks again, a newer boot count is UNKNOWN, latched) are pinned in test_settle_script.py."""
    import tests.link.test_settle_script as script

    assert callable(script.test_arm_started_then_done_ok_on_the_next_query_is_ok)
    assert callable(script.test_arm_started_on_a_newer_boot_is_unknown)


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
    """The fake cannot show a menu that refuses the disarm, so the byte is forced: STATUS reads 2 after the release answered OK."""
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
    f = fake("--arm", "--drop-after-frame", "3")  # the status read after the release is cut
    with new_link(f, neutral=lambda: 3) as lk:
        result = lk.net_release(1)
    assert result.kind in (ResultKind.OK, ResultKind.UNKNOWN) and "still on" not in result.message
