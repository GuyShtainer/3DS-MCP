"""B3-S1b: the cancel, loss and cut matrix of ``CatchSession.sample_interrupted`` (plan ``B3-PROFILE-PLAN.md`` 5.3, 8).

The rule under every case: no thread is left halted while the session says it is live; the outcome is the one the plan names; no ``c``
goes where the plan forbids one. Every safety test names the mutation it fails against in its docstring ("Mutation:").
"""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import Rig, catch_rig, run_session
from tests.test_catch_sample import PCS, SP, arm, sample
from threeds_mcp.gdb.rsp import RspError
from threeds_mcp.server.results import Reason, Unknown

pytestmark = pytest.mark.anyio

FAULT_REPLY = b"T0bthread:p1.1;core:0;"


async def settled_safe(rig: Rig) -> None:
    """The §5.3 rule: a live session is running, its last packet is the ``c``, and the stub's app is not halted."""
    session = rig.session
    await anyio.sleep(0.1)  # the stub handles the ``c`` a moment after it is sent
    if session.ended is None:
        assert session.state == "running" and session.sent[-1] == "c"
        assert not rig.stub._halted, "the app was left halted under a live session"
    else:
        assert session.ended.why.startswith("lost") or session.ended.why == "exited"
    assert not session._interrupt_held and not session._hold_deferred and session._waiter is None


def on_send(rig: Rig, after) -> None:  # noqa: ANN001
    """Call ``after(n, packet)`` once a packet is out (``n`` counts from 1 after the call); the session's own ``_send`` is wrapped."""
    original = rig.session._send
    seen = 0

    async def send(packet) -> None:  # noqa: ANN001
        nonlocal seen
        await original(packet)
        seen += 1
        after(seen, packet)

    rig.session._send = send  # type: ignore[method-assign]


def answer_with(rig: Rig, head: str, reply: bytes | None, *, delay: float = 0.0) -> None:
    """Make the stub answer the first packet that starts with ``head`` with ``reply`` (None: the normal answer), after ``delay`` s."""
    original = rig.stub._answer
    armed = True

    async def answer(stream, payload, held):  # noqa: ANN001
        nonlocal armed
        if delay:
            await anyio.sleep(delay)
        if armed and payload.decode(errors="replace").startswith(head) and reply is not None:
            armed = False
            return reply, held
        return await original(stream, payload, held)

    rig.stub._answer = answer  # type: ignore[method-assign]


async def test_cancel_before_the_interrupt_sends_nothing(tmp_path) -> None:
    """A cancel while the sample waits for the send lock: no byte goes out and the hold is cleared.
    Mutation: send the ``\\x03`` before setting ``_hold_deferred`` and running the pre-check."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        before = len(rig.session.sent)
        with anyio.CancelScope() as scope:
            async with rig.session._send_lock:
                async with anyio.create_task_group() as tasks:

                    async def run() -> None:
                        await rig.session.sample_interrupted(None, 0, None, lambda: True)

                    tasks.start_soon(run)
                    await anyio.sleep(0.1)  # the sample is waiting for the lock, hold set
                    assert rig.session._hold_deferred
                    tasks.cancel_scope.cancel()
        assert not scope.cancelled_caught
        assert rig.session.sent[before:] == [] and not rig.session._hold_deferred
        assert rig.session.state == "running" and rig.session.ended is None and not rig.stub._halted


@pytest.mark.parametrize("step", range(1, 15))
async def test_cancel_at_every_step_never_leaves_the_app_halted(tmp_path, step: int) -> None:
    """A cancel right after the ``step``-th packet of an all-mode sample with stacks (the ``\\x03`` is step 1) is out. Afterwards a live
    session is running with ``c`` its last packet, and the next sample works. Steps past the sample's last packet cancel nothing.
    Mutation: remove the ``finally`` resume (``_resume_after_interrupt``) in ``sample_interrupted``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        before = len(rig.session.sent)
        with anyio.CancelScope() as scope:
            on_send(rig, lambda n, packet: scope.cancel() if n == step else None)
            await rig.session.sample_interrupted([], 64, None, lambda: True)
        del rig.session._send  # back to the class method
        await anyio.sleep(0.3)  # a reply still in flight arrives (and is dropped) before anything is judged
        assert rig.session.sent[before] == "\x03"
        await settled_safe(rig)
        if rig.session.ended is None:
            again = await sample(rig.session, threads=[], stack=64)
            assert again.outcome == "taken"
            await settled_safe(rig)


async def test_read_timeout_loses_the_session_unknown(tmp_path) -> None:
    """A read that is never answered: UNKNOWN ``catch_lost`` (the gate latches it), the session ended "lost", no partial returned.
    Mutation: catch ``Unknown`` inside ``sample_interrupted`` and return a partial."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        rig.session._timeout = 0.3
        rig.stub.stall_m = True
        with pytest.raises(Unknown) as caught:
            await sample(rig.session, stack=64)
        assert caught.value.reason is Reason.CATCH_LOST
        assert rig.session.ended is not None and rig.session.ended.why.startswith("lost")
        assert not rig.session._interrupt_held and not rig.session._hold_deferred


async def test_transport_loss_mid_read_loses_the_session_unknown(tmp_path) -> None:
    """The socket breaks under a read's send: UNKNOWN ``catch_lost``, never a raw error. Mutation: let ``RspError`` out of ``request``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        original = rig.session.stream.send_frame

        async def broken(payload) -> None:  # noqa: ANN001
            if str(payload) == "g":
                raise RspError("send failed")
            await original(payload)

        rig.session.stream.send_frame = broken  # type: ignore[method-assign]
        with pytest.raises(Unknown) as caught:
            await sample(rig.session, threads=[])
        assert caught.value.reason is Reason.CATCH_LOST
        assert rig.session.ended is not None and rig.session.ended.why.startswith("lost")
        assert not rig.session._interrupt_held and not rig.session._hold_deferred


async def test_resume_failure_loses_the_session_unknown(tmp_path) -> None:
    """The ``c`` cannot be sent: UNKNOWN ``catch_lost`` "the app may still be halted", the session lost.
    Mutation: wrap ``_resume_after_interrupt`` in ``contextlib.suppress(Unknown)``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        original = rig.session.stream.send_frame

        async def broken(payload) -> None:  # noqa: ANN001
            if str(payload) == "c":
                raise RspError("send failed")
            await original(payload)

        rig.session.stream.send_frame = broken  # type: ignore[method-assign]
        with pytest.raises(Unknown) as caught:
            await sample(rig.session, stack=64)
        assert caught.value.reason is Reason.CATCH_LOST and "halted" in str(caught.value)
        assert rig.session.ended is not None and rig.session.ended.why.startswith("lost")
        assert not rig.session._interrupt_held and not rig.session._hold_deferred


@pytest.mark.parametrize("allowed", range(0, 9))
async def test_may_read_false_cuts_the_reads_and_resumes(tmp_path, allowed: int) -> None:
    """``may_read`` says yes ``allowed`` times, then no: nothing but the ``c`` goes out after the first no, ``cut`` is set when a read was
    refused, and the app runs. Mutation: ignore ``may_read``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        answers = 0
        refused_at: list[int] = []

        def may_read() -> bool:
            nonlocal answers
            answers += 1
            if answers > allowed:
                refused_at.append(len(rig.session.sent))
                return False
            return True

        read = await sample(rig.session, threads=[], stack=128, may_read=may_read)
        assert read.outcome == "taken" and answers >= 1  # the reads ask before they go
        if allowed <= 3:
            assert refused_at, "a sample with this few yeses must have been refused"
        if refused_at:
            assert read.cut and rig.session.sent[refused_at[0] :] == ["c"]
        else:
            assert not read.cut
        await settled_safe(rig)
        assert rig.session.sent.count("c") == 2  # the launch handover's and ours


async def test_no_read_is_cancelled_mid_flight(tmp_path) -> None:
    """Slow replies: every request's reply is taken by its own waiter, none is dropped as "unexpected", the session lives.
    Mutation: wrap each read in ``anyio.move_on_after(0.1)``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        answer_with(rig, "\x00never", None, delay=0.25)
        read = await sample(rig.session, threads=[], stack=64)
        await anyio.sleep(0.5)
        assert read.outcome == "taken" and len(read.threads) == 3 and not read.cut
        assert not [row for row in rig.session.log.tail if "unexpected packet" in row["text"]]
        assert rig.session.ended is None
        await settled_safe(rig)


async def test_exit_mid_sample_returns_ended_and_sends_no_c(tmp_path) -> None:
    """The app exits while a read waits: ``ended``, the session over "exited", no ``c`` for this sample.
    Mutation: send ``c`` when ``ended`` is set."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        answer_with(rig, "Hg", b"W00")
        before = len(rig.session.sent)
        read = await sample(rig.session, threads=[], stack=64)
        assert read.outcome == "ended"
        assert rig.session.ended is not None and rig.session.ended.why == "exited"
        assert "c" not in rig.session.sent[before:] and rig.latches == []


async def test_fault_mid_reads_returns_raced_and_sends_no_c(tmp_path) -> None:
    """A fault answers a read: ``raced``, the stop is kept, no ``c``. Mutation: treat ``Failed(catch_stopped)`` as a per-thread error."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        answer_with(rig, "g", FAULT_REPLY)
        before = len(rig.session.sent)
        read = await sample(rig.session, threads=[], stack=64)
        assert read.outcome == "raced" and read.kind == "fault"
        await anyio.sleep(0.3)  # the fault's own collect reads the threads
        assert "c" not in rig.session.sent[before:]
        assert rig.session.state == "stopped" and rig.session.kind == "fault" and rig.session.ended is None
        assert not rig.session._interrupt_held and not rig.session._hold_deferred


async def test_fault_mid_stack_read_returns_raced_and_sends_no_c(tmp_path) -> None:
    """The fault comes at the stack read of a running-mode sample: ``raced`` too."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS[:1], sp=SP)
        await run_session(rig)
        answer_with(rig, "m", FAULT_REPLY)
        before = len(rig.session.sent)
        read = await sample(rig.session, stack=64)
        assert read.outcome == "raced" and read.kind == "fault"
        await anyio.sleep(0.3)
        assert "c" not in rig.session.sent[before:] and rig.session.state == "stopped"
