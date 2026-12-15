"""B3-S1a: ``CatchSession.sample_interrupted``, the profiler's one halt-read-resume (plan ``B3-PROFILE-PLAN.md`` 2.4, 2.5, 5.3, 8).

Every safety test names the mutation it fails against in its docstring ("Mutation:"); the lane report shows each run.
"""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import STACK_BASE, Rig, catch_rig, run_session
from threeds_mcp.gdb.catch import CatchSession, SampleRead, packet_allowed
from threeds_mcp.gdb.rsp import RspError
from threeds_mcp.server.results import Reason, Unknown

pytestmark = pytest.mark.anyio

REGION_END = STACK_BASE + 0x4000
SP = STACK_BASE + 0x100
PCS = [0x100010, 0x100020, 0x100030]


def yes() -> bool:
    return True


def arm(rig: Rig, pcs: list[int] | None = None, *, sp: int = SP) -> list[str]:
    """Threads at ``pcs`` (the first is the one a ``\\x03`` stops) and a one-row memory map around the stack."""
    ids = rig.stub.set_threads(rig.session.pid, pcs or PCS[:1], sp=sp)
    rig.stub.set_map((STACK_BASE, REGION_END, "rw-", "normal"))
    return ids


async def sample(session: CatchSession, *, threads: list[str] | None = None, stack: int = 0, regions=None, may_read=yes) -> SampleRead:
    with anyio.fail_after(10):
        return await session.sample_interrupted(threads, stack, regions, may_read)


async def wait_for(check, what: str) -> None:
    with anyio.fail_after(3):
        while not check():
            await anyio.sleep(0.01)


async def test_running_sample_sends_interrupt_and_continue_only(tmp_path) -> None:
    """The stop thread comes from the reply: exactly ``\\x03`` then ``c``. Mutation: send ``Hg<stop thread>`` before the ``c``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session)
        assert rig.session.sent[before:] == ["\x03", "c"]
        assert read.outcome == "taken" and len(read.threads) == 1
        assert read.threads[0].registers["pc"] == PCS[0] and read.threads[0].registers["sp"] == SP
        assert read.threads[0].stack == b"" and read.halted_s >= 0
        assert rig.session.state == "running" and rig.session.ended is None


async def test_stack_window_is_one_read_at_sp(tmp_path) -> None:
    """One ``m`` at sp for the stop thread, after the map; the bytes are the window. Mutation: none (shape)."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session, stack=256)
        sent = rig.session.sent[before:]
        assert [p for p in sent if p.startswith("m")] == [f"m{SP:x},100"]
        assert read.threads[0].stack == rig.stub.memory[STACK_BASE][0x100:0x200]
        assert sent[0] == "\x03" and sent[-1] == "c"


async def test_stack_clamped_at_mapping_end(tmp_path) -> None:
    """sp 100 bytes below the region end gives a 100-byte read. Mutation: drop the ``min`` with the region end."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, sp=REGION_END - 100)
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session, stack=256)
        assert [p for p in rig.session.sent[before:] if p.startswith("m")] == [f"m{REGION_END - 100:x},64"]
        assert len(read.threads[0].stack) == 100


async def test_all_threads_reads_each_and_restores_hg(tmp_path) -> None:
    """``Hg`` + ``g`` per other thread, one ``Hg`` back to the stop thread, ``c`` last. Mutation: none (shape)."""
    async with catch_rig(tmp_path) as rig:
        ids = arm(rig, PCS)
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session, threads=[])
        sent = rig.session.sent[before:]
        tail = sent[sent.index("qfThreadInfo") :]
        assert tail[0:2] == ["qfThreadInfo", "qsThreadInfo"]
        assert tail[2:] == [f"Hg{ids[1]}", "g", f"Hg{ids[2]}", "g", f"Hg{ids[0]}", "c"]
        assert [t.registers["pc"] for t in read.threads] == PCS
        assert read.thread_ids == tuple(ids) and read.stop_thread == ids[0]


async def test_all_mode_reads_at_most_16_threads_round_robin(tmp_path) -> None:
    """20 threads: a sample reads the stop thread and 15 others; the next starts where the last stopped. Mutation: remove the cap."""
    async with catch_rig(tmp_path) as rig:
        ids = arm(rig, [0x100000 + 4 * n for n in range(20)])
        await run_session(rig)
        first = await sample(rig.session, threads=[])
        second = await sample(rig.session, threads=list(first.thread_ids), regions=first.regions)
        assert len(first.threads) == 16 and len(second.threads) == 16
        assert [t.tid for t in first.threads][1:] == ids[1:16]
        assert [t.tid for t in second.threads][1:] == [*ids[16:], *ids[1:12]]
        assert {t.tid for t in first.threads} | {t.tid for t in second.threads} == set(ids)


async def test_one_map_probe_per_session(tmp_path) -> None:
    """Ten samples with the map handed back: one ``qXfer:memory-map`` and one ``getmemregions`` in all. Mutation: none (round trips)."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        before = len(rig.session.sent)
        regions = None
        for _ in range(10):
            read = await sample(rig.session, stack=64, regions=regions)
            regions = read.regions
        sent = rig.session.sent[before:]
        assert sum(p.startswith("qXfer:memory-map") for p in sent) == 1
        assert sum(p == "qRcmd,6765746d656d726567696f6e73" for p in sent) == 1
        assert sum(p.startswith("m") for p in sent) == 10


async def test_map_asked_again_when_sp_leaves_it(tmp_path) -> None:
    """A sp outside every cached region re-reads the map once (``getmemregions`` only: the qXfer absence is remembered)."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        rig.stub.memory[0x300000] = bytes(range(256)) * 16
        await run_session(rig)
        first = await sample(rig.session, stack=64)
        rig.stub.set_map((STACK_BASE, REGION_END, "rw-", "normal"), (0x300000, 0x301000, "rw-", "normal"))
        rig.stub.set_threads(rig.session.pid, PCS[:1], sp=0x300040)
        before = len(rig.session.sent)
        second = await sample(rig.session, stack=64, regions=first.regions)
        sent = rig.session.sent[before:]
        assert second.regions_refreshed and second.threads[0].stack == rig.stub.memory[0x300000][0x40:0x80]
        assert sum(p == "qRcmd,6765746d656d726567696f6e73" for p in sent) == 1
        assert not any(p.startswith("qXfer:memory-map") for p in sent)


async def test_map_refreshed_with_the_thread_list(tmp_path) -> None:
    """A thread-list refresh (the empty list) re-reads the map too; a sample with both handed back reads neither."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        first = await sample(rig.session, threads=[], stack=64)
        before = len(rig.session.sent)
        quiet = await sample(rig.session, threads=list(first.thread_ids), stack=64, regions=first.regions)
        assert not any(p.startswith(("qfThreadInfo", "qRcmd", "qXfer")) for p in rig.session.sent[before:])
        before = len(rig.session.sent)
        again = await sample(rig.session, threads=[], stack=64, regions=quiet.regions)
        sent = rig.session.sent[before:]
        assert "qfThreadInfo" in sent and "qRcmd,6765746d656d726567696f6e73" in sent and again.regions_refreshed


async def test_g_error_skips_the_thread_and_flags_refresh(tmp_path) -> None:
    """A thread whose ``g`` answers an error is left out of the sample, counted, and the caller is told to re-read the list."""
    async with catch_rig(tmp_path) as rig:
        ids = arm(rig, PCS)
        rig.stub.thread_regs[ids[1]] = b"E01"
        await run_session(rig)
        read = await sample(rig.session, threads=[])
        bad = next(t for t in read.threads if t.tid == ids[1])
        assert bad.error and not bad.registers and read.refresh_threads and read.threads_lost == 1
        assert next(t for t in read.threads if t.tid == ids[2]).registers["pc"] == PCS[2]


async def test_stopped_session_sends_no_interrupt(tmp_path) -> None:
    """A fault holds the app stopped: the sample sends nothing. Mutation: delete the ``state`` check in ``_interrupt(require_live=True)``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        await rig.stub.push_fault()
        await wait_for(lambda: rig.session.state == "stopped", "stopped")
        await anyio.sleep(0.1)
        before = len(rig.session.sent)
        read = await sample(rig.session)
        assert read.outcome == "skipped" and rig.session.sent[before:] == []
        assert rig.session.state == "stopped" and rig.session.kind == "fault"


async def test_ended_session_sends_no_interrupt(tmp_path) -> None:
    """An exited app: nothing is sent. Mutation: delete the ``ended`` check."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        await rig.stub.push_stop(b"W00")
        await wait_for(lambda: rig.session.ended is not None, "ended")
        rig.session.state = "running"  # the ``ended`` check alone must stop it (the state check would also, so it is set aside)
        before = len(rig.session.sent)
        read = await sample(rig.session)
        assert read.outcome == "skipped" and "\x03" not in rig.session.sent[before:]
        assert rig.session.ended is not None and rig.session.ended.why == "exited"


async def test_pending_f_request_skips_the_sample(tmp_path) -> None:
    """An F request waiting (Luma's process is then broken): nothing is sent. Mutation: delete the ``_deferred`` check."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        rig.session._deferred.append(b"Fclose,3")
        before = len(rig.session.sent)
        read = await sample(rig.session)
        rig.session._deferred.clear()
        assert read.outcome == "skipped" and "\x03" not in rig.session.sent[before:]


async def test_check_runs_under_the_send_lock(tmp_path) -> None:
    """A stop that lands while another request holds the lock: the sample, once it has the lock, sends nothing.
    Mutation: move the checks before ``async with self._send_lock``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        results: list[SampleRead] = []

        async def run() -> None:
            results.append(await sample(rig.session))

        before = len(rig.session.sent)
        async with anyio.create_task_group() as tasks:
            async with rig.session._send_lock:
                tasks.start_soon(run)
                await anyio.sleep(0.1)  # the sample waits for the lock
                await rig.stub.push_fault()
                await wait_for(lambda: rig.session.state == "stopped", "stopped")
        assert results[0].outcome == "skipped"
        assert "\x03" not in rig.session.sent[before:]


async def test_hio_request_mid_sample_is_served_after_c(tmp_path) -> None:
    """Luma's HIO reply resumes the app, so an F request that comes during the halt is answered after our ``c``.
    Mutation: remove ``self._hold_deferred = True``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        rig.stub.hio_during_halt = (1, "close", ("3",))
        base = len(rig.stub.log)
        await sample(rig.session, stack=64)
        await wait_for(lambda: "F-1,270f" in rig.stub.log[base:], "the F reply")
        log = rig.stub.log[base:]
        assert log.index("c") < log.index("F-1,270f")


async def test_fault_racing_the_interrupt_returns_raced_and_sends_no_c(tmp_path) -> None:
    """A fault answers our ``\\x03``: the stop is kept, no ``c``. Mutation: make the ``raced`` path call ``continue_()``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        rig.stub.interrupt_reply = b"T0bthread:p1.1;core:0;"
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session)
        assert read.outcome == "raced" and read.kind == "fault"
        await anyio.sleep(0.2)  # the fault's own collect reads the threads; the sample itself sent the \x03 and nothing after
        sent = rig.session.sent[before:]
        assert sent[0] == "\x03" and "c" not in sent and sent.count("\x03") == 1
        assert rig.session.state == "stopped" and rig.session.kind == "fault"


async def test_s02_answer_returns_no_thread_and_sends_no_c(tmp_path) -> None:
    """Luma's ``S02`` with no current thread: its own outcome, halted on our interrupt, no ``c``.
    Mutation: map it to ``raced`` and call ``continue_()``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        rig.stub.interrupt_reply = b"S02"
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session)
        assert read.outcome == "no_thread" and rig.session.sent[before:] == ["\x03"]
        assert rig.session.state == "stopped" and rig.session.ended is None


async def test_exit_answering_the_interrupt_returns_ended_and_sends_no_c(tmp_path) -> None:
    """The app exited under the interrupt: ``ended``, no ``c`` (the session is over)."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        rig.stub.interrupt_reply = b"W00"
        await run_session(rig)
        before = len(rig.session.sent)
        read = await sample(rig.session)
        assert read.outcome == "ended" and rig.session.sent[before:] == ["\x03"]
        assert rig.session.ended is not None and rig.session.ended.why == "exited"


async def test_stray_s02_keeps_the_fault_kind(tmp_path) -> None:
    """A stray ``S02`` never overwrites a fault's record, in both orders. Mutation: remove the ``on_stop`` guard."""
    async with catch_rig(tmp_path) as rig:  # (a) the fault first, then our interrupt to the stopped process
        arm(rig)
        rig.stub.s02_when_stopped = True
        await run_session(rig)
        await rig.stub.push_fault()
        await wait_for(lambda: rig.session.state == "stopped", "stopped")
        await anyio.sleep(0.1)
        serial = rig.session.stop_serial
        kind, _reply = await rig.session.interrupt_and_wait()
        assert kind == "fault" and rig.session.kind == "fault" and rig.session.stop_serial == serial
        assert rig.session.last_stop is not None and rig.session.last_stop.signal == 0x0B
    async with catch_rig(tmp_path / "b") as rig:  # (b) our S02 races the fault: the fault answers first, the S02 comes behind it
        arm(rig)
        rig.stub.s02_when_stopped = True
        rig.stub.interrupt_delay_s = 0.3
        await run_session(rig)
        async with anyio.create_task_group() as tasks:
            results: list[SampleRead] = []

            async def run() -> None:
                results.append(await sample(rig.session))

            tasks.start_soon(run)
            await anyio.sleep(0.1)
            await rig.stub.push_fault()
        assert results[0].outcome == "raced" and results[0].kind == "fault"
        await anyio.sleep(0.5)  # the S02 has come by now
        assert rig.session.kind == "fault" and rig.session.last_stop is not None and rig.session.last_stop.signal == 0x0B


async def test_transport_error_under_interrupt_loses_the_session(tmp_path) -> None:
    """A send that raises is the session's loss (UNKNOWN ``catch_lost``), never a raw error. Mutation: remove the new
    ``RspError``/``OSError`` catch in ``_interrupt``."""
    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)

        async def broken() -> None:
            raise RspError("boom")

        rig.session.stream.send_interrupt = broken  # type: ignore[method-assign]
        with pytest.raises(Unknown) as caught:
            await sample(rig.session)
        assert caught.value.reason is Reason.CATCH_LOST
        assert rig.session.ended is not None and rig.session.ended.why.startswith("lost")


async def test_stack_read_outside_an_interrupt_is_refused(tmp_path) -> None:
    """After the sample the stack fence is shut again (``catch_fence``). Mutation: never clear ``_interrupt_held`` in the ``finally``."""
    from threeds_mcp.server.results import Refused

    async with catch_rig(tmp_path) as rig:
        arm(rig)
        await run_session(rig)
        await sample(rig.session, stack=64)
        assert rig.session.state == "running"
        with pytest.raises(Refused) as caught:
            await rig.session.read_stack(SP, SP, 16, REGION_END)
        assert caught.value.reason is Reason.CATCH_FENCE


async def test_only_whitelisted_packets_are_sent(tmp_path) -> None:
    """Every packet the stub received during an all-mode sample with stacks is on the catch list.
    Mutation: send one ``qXfer:features`` probe through ``stream.send_frame`` directly."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        base = len(rig.stub.log)
        await sample(rig.session, threads=[], stack=128)
        await anyio.sleep(0.1)
        got = rig.stub.log[base:]
        assert got and got[-1] == "c"
        assert all(packet_allowed(p) for p in got), [p for p in got if not packet_allowed(p)]
        assert all(packet_allowed(p) for p in rig.session.sent)


async def test_round_robin_moves_past_the_threads_read_only(tmp_path) -> None:
    """m1: a sample cut after 3 reads advances the cursor by 3, so the next one starts at the 4th other thread. Mutation: advance by the
    whole chosen slice."""
    async with catch_rig(tmp_path) as rig:
        ids = arm(rig, [0x100000 + 4 * n for n in range(20)])
        await run_session(rig)
        calls = 0

        def three_reads() -> bool:
            nonlocal calls
            calls += 1
            return calls <= 7  # the list, then (before Hg, before g) for three threads

        first = await sample(rig.session, threads=[], may_read=three_reads)
        assert first.cut and [t.tid for t in first.threads][1:] == ids[1:4]
        second = await sample(rig.session, threads=list(first.thread_ids), regions=first.regions)
        assert [t.tid for t in second.threads][1] == ids[4]


async def test_a_cut_at_the_thread_list_keeps_the_stop_threads_registers(tmp_path) -> None:
    """m2: ``may_read`` false before the thread list still returns the stop thread's registers. Mutation: return no threads."""
    async with catch_rig(tmp_path) as rig:
        arm(rig, PCS)
        await run_session(rig)
        read = await sample(rig.session, threads=[], may_read=lambda: False)
        assert read.cut and len(read.threads) == 1 and read.threads[0].registers["pc"] == PCS[0]


async def test_a_malformed_thread_or_map_list_falls_back(tmp_path) -> None:
    """m3: a thread row with no id, or a memory row with no start, is not a raw RspError: the stub's other packets answer, and the
    session remembers. Mutation: remove the ``except RspError`` of either."""
    async with catch_rig(tmp_path) as rig:
        ids = arm(rig, PCS)
        await run_session(rig)
        real = rig.session.request

        async def request(packet: str, *args, **kwargs):
            if packet.startswith("qXfer:threads"):
                return b'm<threads><thread core="0"/></threads>'
            if packet.startswith("qXfer:memory-map"):
                return b'm<memory-map><memory type="ram"/></memory-map>'
            return await real(packet, *args, **kwargs)

        rig.session.request = request  # type: ignore[method-assign]
        read = await sample(rig.session, threads=[], stack=64)
        assert read.thread_ids == tuple(ids) and read.threads[0].stack
        assert rig.session._no_xfer_threads and rig.session._no_xfer_map  # noqa: SLF001


def test_a_sample_keeps_r7_and_the_other_low_registers() -> None:
    """m6: Thumb code keeps its frame pointer in r7. Mutation: the old five-register list."""
    from threeds_mcp.gdb.catch import _sample_registers  # noqa: PLC2701

    kept = _sample_registers({"pc": 1, "sp": 2, "lr": 3, "cpsr": 4, "r7": 7, "r11": 11, "r12": 12})
    assert kept["r7"] == 7 and kept["r12"] == 12 and kept["fp"] == 11
