"""B3-T1: the sampler loop (``threeds_mcp/profile/sampler.py``) on ``ProfileStub``, a fake clock and a fake sleep (plan 2.5, 4, 5.3, 8).

Every safety test names the mutation it fails against in its docstring ("Mutation:"); the lane report shows each run.
The stub is a real loopback RSP server, so a halt takes a few real milliseconds; the loop's clock and its gap sleeps are fake.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.fakes.profile_stub import ProfileStub, ScriptedStop
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.catch import CatchSession
from threeds_mcp.gdb.rsp import RspStream
from threeds_mcp.gdb.symbolize import Frame
from threeds_mcp.profile import sampler
from threeds_mcp.profile.pace import Pacer
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

STACK_BASE = 0x200000
SP = STACK_BASE + 0x100
HOT_A, HOT_B = 0x100010, 0x100110
BUDGET_S = 400.0  # the fake gate's time left at clock 0


class FakeClock:
    """Our side's clock: only the fake sleep moves it. ``hooks`` run (in order) at the k-th gap sleep, counted from 1."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.hooks: dict[int, Callable[[], Any]] = {}
        self.settled: Callable[[], bool] = lambda: True  # the stub has read the last ``c``

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        hook = self.hooks.get(len(self.sleeps))
        if hook is not None:
            result = hook()
            if hasattr(result, "__await__"):
                await result
        self.now += seconds
        await anyio.sleep(0.002)
        with anyio.move_on_after(30):
            while not self.settled():
                await anyio.sleep(0.002)


class LoopbackPacer(Pacer):
    """The real pacer, told at most 10 ms per halt: a longer halt over loopback is the Mac's load, and it would stretch every gap."""

    def gap(self, halted_s: float) -> float:
        return super().gap(min(halted_s, 0.010))


class FakeCalibration:
    def param(self, name: str) -> float:
        return {"rsp_timeout_s": 5.0, "halt_budget_s": 2.0}[name]


class FakeSymbolizer:
    """``hot_a`` at 0x100000-0x1000ff, ``hot_b`` at 0x100100-0x1001ff, nothing else. ``calls`` records the wire length at each lookup."""

    def __init__(self, stub: ProfileStub) -> None:
        self.stub = stub
        self.calls: list[int] = []

    def lookup(self, addr: int) -> Frame:
        self.calls.append(len(self.stub.trace))
        for name, start in (("hot_a", 0x100000), ("hot_b", 0x100100)):
            if start <= addr < start + 0x100:
                return Frame(addr, name, addr - start, f"/opt/dk/build/{name}.c", 10)
        return Frame(addr, None, None, None, None)


@dataclass
class Rig:
    stub: ProfileStub
    session: CatchSession
    clock: FakeClock
    view: Any
    tmp: Path
    latches: list[tuple[Reason, str]] = field(default_factory=list)

    @property
    def tid(self) -> str:
        return f"p{self.session.pid:x}.{self.session.pid:x}"

    def mix(self, a: int = 7, b: int = 3) -> None:
        """A script of ``a`` stops in ``hot_a`` then ``b`` in ``hot_b``, one thread, all at ``SP``."""
        self.stub.set_script(*[ScriptedStop(self.tid, HOT_A, SP)] * a, *[ScriptedStop(self.tid, HOT_B, SP)] * b)

    def sends(self) -> list[str]:
        return [head for way, head in self.stub.trace if way == "recv"]

    def resumes(self) -> int:
        """The sampler's own ``c`` packets (the launch handover sent the first one)."""
        return self.sends().count("c") - 1

    def interrupts(self) -> int:
        return self.sends().count("\x03")

    async def heard(self, resumes: int) -> None:
        """Until the stub has read ``resumes`` ``c`` packets of the sampler (it reads on its own task, later on a loaded Mac)."""
        with anyio.move_on_after(30):
            while self.resumes() < resumes:
                await anyio.sleep(0.005)
        await anyio.sleep(0.02)  # a packet sent after them would show now

    async def go(self, seconds: int = 60, *, threads: str = "running", stack: bool = True, hz: float = 2.5, hush: Callable[[], None] | None = None,
                 time_left: Callable[[], float] | None = None, share: float = 0.10) -> sampler.Run:
        pacer = LoopbackPacer(hz, share, random.Random(5))
        with anyio.fail_after(60):
            return await sampler.run(
                self.session, self.view, pacer, seconds=seconds, threads=threads, stack=stack, hush=hush,
                time_left=time_left or (lambda: BUDGET_S - self.clock.now), clock=self.clock, sleep=self.clock.sleep,
                calibration=FakeCalibration(), seed=5, halt_clock=self.clock,
            )


@asynccontextmanager
async def rig(tmp_path: Path, *, proof_text: str = "") -> AsyncIterator[Rig]:
    """A ``ProfileStub`` with a launched app held by a catch session that is then continued: the app runs."""
    stub = ProfileStub()
    stub.processes = [p for p in stub.processes if p.name != stub.app_name]
    stub.memory[STACK_BASE] = bytes(range(256)) * 64
    stub.set_map((STACK_BASE, STACK_BASE + 0x4000, "rw-", "normal"))
    async with stub.serving():
        stream = RspStream(await anyio.connect_tcp("127.0.0.1", stub.port))
        await stream.transact("?", 2.0)
        await stream.transact("qSupported:multiprocess+;swbreak+;vContSupported+", 2.0)
        await stream.transact("!", 2.0)
        entry = await stream.transact("vRun;3030;31", 2.0)
        pid = stub.attached.pid  # type: ignore[union-attr]
        latches: list[tuple[Reason, str]] = []

        async def latch(reason: Reason, text: str) -> None:
            latches.append((reason, text))

        async def proof() -> str:
            return proof_text

        catchrecord.write("n1", pid, "stopped", directory=tmp_path)
        session = CatchSession(stream, pid=pid, name="0MCPTEST", console_id="n1", latch=latch, proof=proof,
                               run_dir=tmp_path / "run", record_dir=tmp_path, timeout=1.0, halt_budget=1.0)  # fmt: skip
        out = Rig(stub, session, FakeClock(), SimpleNamespace(symbolizer=FakeSymbolizer(stub), cfi=None, in_text=lambda a: 0x100000 <= a < 0x200000,
                                                              build_id="ab" * 8), tmp_path, latches)
        out.clock.settled = lambda: session.ended is not None or session.state != "running" or out.resumes() >= out.interrupts()
        async with anyio.create_task_group() as tasks:
            session.bind_spawn(tasks.start_soon)
            session.start(tasks.start_soon)
            await session.on_stop(entry, entry=True)
            await session.continue_()
            await anyio.sleep(0.02)
            try:
                yield out
            finally:
                with anyio.CancelScope(shield=True):
                    if session.ended is None:
                        await session.stream.aclose()
                tasks.cancel_scope.cancel()


def profile_dir(r: Rig) -> Path:
    return r.tmp / "run" / "profile" / "1"


def fault_reply(r: Rig) -> bytes:
    return ScriptedStop(r.tid, 0x100010, SP, signal=0x0B).reply()


async def test_runs_to_seconds(tmp_path: Path) -> None:
    """The loop runs until ``seconds`` of its own clock, with every sample one ``\\x03`` and one ``c`` and the app left running."""
    async with rig(tmp_path) as r:
        r.mix()
        run = await r.go(20)
        assert run.ended == "done" and run.samples >= 8
        await r.heard(run.samples)
        assert r.interrupts() == run.samples and r.resumes() == run.samples
        assert r.session.state == "running" and r.session.ended is None
        assert 20 <= r.clock.now < 25
        assert run.header.startswith("perturbed:") and "no timing" in run.header
        assert run.saved == "profile/1" and (profile_dir(r) / "stacks.folded").exists()


async def test_70_30_pc_mix_within_10_points(tmp_path: Path) -> None:
    """A 70/30 hot_a/hot_b script reads back within 10 points, and every folded line starts with PERTURBED."""
    async with rig(tmp_path) as r:
        r.mix()
        run = await r.go(60)
        rows = {row.function: row for row in run.profile.flat()}
        assert abs(rows["hot_a"].self_pct - 70.0) <= 10 and abs(rows["hot_b"].self_pct - 30.0) <= 10
        assert all(line.startswith("PERTURBED;stop-thread;") for line in run.folded)
        names = [p.name for p in (profile_dir(r)).iterdir()]
        assert sorted(names) == ["flat.txt", "samples.jsonl", "session.json", "stacks.folded"]
        assert "/opt/dk" not in (profile_dir(r) / "flat.txt").read_text()  # basename only


async def test_exit_in_a_gap_is_ok_partial_with_no_unknown(tmp_path: Path) -> None:
    """An exit between samples ends OK partial with ``exited``, no byte after it. Mutation: remove the per-sample ``live.ended`` check."""
    async with rig(tmp_path) as r:
        r.mix()
        r.clock.hooks[3] = lambda: r.session.end_exited(b"W00")
        run = await r.go(60)
        sent = r.interrupts()
        assert run.ended == "exited" and run.samples == 3 and sent == 3
        assert r.latches == []


async def test_loss_in_a_gap_answers_once_and_never_latches_twice(tmp_path: Path) -> None:
    """A loss proven harmless is FAILED ``catch_lost`` (the app was seen running); an unproven loss raises one UNKNOWN, and neither
    sends a byte after it. Mutation: replace the loss answer with ``raise Unknown(...)``."""
    async with rig(tmp_path, proof_text="") as r:  # "" = the frame counter moved: proven running
        r.mix()
        r.clock.hooks[2] = lambda: r.session.lose("test")
        with pytest.raises(Failed) as proven:
            await r.go(60)
        assert proven.value.reason is Reason.CATCH_LOST and r.interrupts() == 2
    async with rig(tmp_path / "b", proof_text="the counter is stuck") as r:
        r.mix()
        r.clock.hooks[2] = lambda: r.session.lose("test")
        with pytest.raises(Unknown) as unproven:
            await r.go(60)
        assert unproven.value.reason is Reason.CATCH_LOST and r.interrupts() == 2
        assert len(r.latches) == 1 and r.session.loss_reported  # the loss's one latch; the tool did not write another
        assert (r.tmp / "run" / "profile" / "1" / "samples.jsonl").exists() and not (r.tmp / "run" / "profile" / "1" / "flat.txt").exists()


async def test_stop_in_a_gap_is_failed_catch_stopped_with_no_interrupt(tmp_path: Path) -> None:
    """A fault that arrives in a gap ends FAILED ``catch_stopped``, the stop kept, no ``\\x03``. Mutation: remove the per-sample ``state`` check."""
    async with rig(tmp_path) as r:
        r.mix()
        r.clock.hooks[2] = lambda: r.session.on_stop(fault_reply(r))
        with pytest.raises(Failed) as stopped:
            await r.go(60)
        assert stopped.value.reason is Reason.CATCH_STOPPED and r.interrupts() == 2
        assert r.session.state == "stopped" and r.session.kind == "fault"
        assert (profile_dir(r) / "samples.jsonl").exists()


async def test_raced_ends_failed_and_keeps_the_stop(tmp_path: Path) -> None:
    """A fault that answers our ``\\x03`` ends FAILED ``catch_stopped`` with the stop kept and no ``c`` for it. Mutation: go on sampling after ``raced``."""
    async with rig(tmp_path) as r:
        r.mix()
        r.stub.fault_at = 2
        with pytest.raises(Failed) as raced:
            await r.go(60)
        assert raced.value.reason is Reason.CATCH_STOPPED and "fault" in raced.value.text
        assert r.interrupts() == 3 and r.resumes() == 2
        assert len(r.clock.sleeps) == 2  # no gap is slept after the raced sample, and no more samples are tried
        assert r.session.state == "stopped" and r.session.kind == "fault"


async def test_no_thread_text_never_says_a_fault(tmp_path: Path) -> None:
    """Luma's ``S02`` with no thread ends FAILED ``catch_stopped`` in its own words, with no ``c``. Mutation: reuse the ``raced`` text."""
    async with rig(tmp_path) as r:
        r.stub.interrupt_reply = b"S02"
        with pytest.raises(Failed) as lone:
            await r.go(60)
        text = lone.value.text.lower()
        assert lone.value.reason is Reason.CATCH_STOPPED and "no thread" in text and "fault" not in text and "raced" not in text
        assert r.resumes() == 0 and r.session.state == "stopped"


async def test_hush_mid_run_is_ok_partial(tmp_path: Path) -> None:
    """A hush window that opens mid-run stops the sampling OK partial; before the first sample it is the REFUSED the hush raised.
    Mutation: check the hush once, before the first sample only."""
    calls: list[int] = []

    def hush() -> None:
        calls.append(1)
        if len(calls) == 4:
            raise Refused(Reason.PROBE_HUSHED, "hushed")

    async with rig(tmp_path) as r:
        r.mix()
        run = await r.go(60, hush=hush)
        assert run.ended == "probe_hushed" and run.samples == 3 and r.interrupts() == 3
    calls.clear()
    async with rig(tmp_path / "b") as r:
        r.mix()
        calls.extend([0, 0, 0])
        with pytest.raises(Refused) as first:
            await r.go(60, hush=hush)
        assert first.value.reason is Reason.PROBE_HUSHED and r.interrupts() == 0


async def test_slow_reads_end_ok_deadline_and_no_read_is_cancelled(tmp_path: Path) -> None:
    """All mode, the gate's time running out inside a sample: the rest of its reads are skipped, ``c`` is sent, no reply is dropped,
    the run ends OK ``deadline``. Mutation: ``may_read`` always true."""
    async with rig(tmp_path) as r:
        pid = r.session.pid
        stops = [ScriptedStop(f"p{pid:x}.{pid + n:x}" if n else r.tid, 0x100010 + n * 0x100, SP + n * 0x400) for n in range(3)]
        r.stub.set_script(*stops)
        r.stub.read_delay_s = 0.01

        def left() -> float:
            hg = sum(1 for way, head in r.stub.trace if way == "recv" and head.startswith("Hg"))
            return 10.0 if hg >= 3 else BUDGET_S - r.clock.now  # drops once the third thread's reads have begun

        run = await r.go(60, threads="all", time_left=left)
        assert run.ended == "deadline" and run.samples >= 1
        assert any(row["cut"] for row in run.sample_rows)
        await r.heard(r.interrupts())
        assert r.resumes() == r.interrupts() and r.session.ended is None and r.session.state == "running"
        assert not any("unexpected" in row["text"] for row in r.session.log.lines("all"))  # nothing dropped as unexpected (m7: this once could not fail)


async def test_cancel_in_a_gap_leaves_nothing_halted(tmp_path: Path) -> None:
    """A cancel in the gap sleep: every ``\\x03`` already has its ``c``, none follows. Mutation: send the next ``\\x03`` before the gap sleep."""
    async with rig(tmp_path) as r:
        r.mix()
        async with anyio.create_task_group() as tg:
            r.clock.hooks[2] = tg.cancel_scope.cancel

            async def body() -> None:
                await r.go(60)

            tg.start_soon(body)
        await r.heard(2)
        assert r.interrupts() == 2 and r.resumes() == 2 and r.session.state == "running"


async def test_cancel_mid_sample_shows_c_or_a_loss(tmp_path: Path) -> None:
    """A cancel while the app is halted (the reply to our ``\\x03`` is slow): afterwards the ``c`` was sent and the state is running,
    or the session is lost. Mutation: remove the resume in S1a's ``finally`` (``sample_interrupted``)."""
    async with rig(tmp_path) as r:
        r.mix()
        r.stub.reply_delays = [0.0, 0.3]
        async with anyio.create_task_group() as tg:

            async def body() -> None:
                await r.go(60)

            tg.start_soon(body)
            with anyio.fail_after(5):
                while r.interrupts() < 2:
                    await anyio.sleep(0.005)
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
        with anyio.move_on_after(2):
            while r.resumes() < r.interrupts() and r.session.ended is None:
                await anyio.sleep(0.01)
        assert (r.resumes() == r.interrupts() and r.session.state == "running") or (r.session.ended is not None and r.session.ended.why.startswith("lost"))


async def test_cancel_or_loss_writes_raw_files_only(tmp_path: Path) -> None:
    """After a cancel only ``samples.jsonl`` and ``session.json`` exist, with an end reason. Mutation: run the offline pass in the ``finally``."""
    async with rig(tmp_path) as r:
        r.mix()
        async with anyio.create_task_group() as tg:
            r.clock.hooks[3] = tg.cancel_scope.cancel

            async def body() -> None:
                await r.go(60)

            tg.start_soon(body)
        assert sorted(p.name for p in profile_dir(r).iterdir()) == ["samples.jsonl", "session.json"]
        info = json.loads((profile_dir(r) / "session.json").read_text())
        assert info["ended"] == "cancelled" and info["perturbed"] is True and info["samples"] == 3
        assert len((profile_dir(r) / "samples.jsonl").read_text().splitlines()) == 3
        assert r.view.symbolizer.calls == []  # nothing was named


async def test_unwind_after_the_last_c(tmp_path: Path) -> None:
    """The packet log is closed before the first symbol lookup. Mutation: call the offline pass inside the loop."""
    async with rig(tmp_path) as r:
        r.mix()
        run = await r.go(10)
        calls = r.view.symbolizer.calls
        assert calls and run.samples >= 3
        assert min(calls) == len(r.stub.trace) and r.stub.trace[-1] == ("recv", "c")


async def test_offline_pass_runs_in_a_thread(tmp_path: Path) -> None:
    """The unwinding and naming go through ``anyio.to_thread.run_sync``. Mutation: call it directly."""
    seen: list[Any] = []
    real = sampler.to_thread.run_sync

    async def spy(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        seen.append(fn)
        return await real(fn, *args, **kwargs)

    async with rig(tmp_path) as r:
        r.mix()
        monkey = pytest.MonkeyPatch()
        monkey.setattr(sampler, "to_thread", SimpleNamespace(run_sync=spy))
        try:
            await r.go(6)
        finally:
            monkey.undo()
        assert len(seen) == 1 and r.view.symbolizer.calls


async def test_three_skips_end_hio_busy(tmp_path: Path) -> None:
    """An F request that stays pending skips the sample: three skips in a row end OK partial ``hio_busy``, nothing sent for them.
    Mutation: retry ``skipped`` forever."""
    async with rig(tmp_path) as r:
        r.mix()
        r.clock.hooks[2] = lambda: r.session._deferred.append(b"Fopen")  # noqa: SLF001
        run = await r.go(60)
        assert run.ended == "hio_busy" and run.samples == 2 and r.interrupts() == 2
        assert Counter(r.sends())["\x03"] == 2


async def test_an_offline_error_keeps_the_raw_files_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """M1: the offline pass raising still writes the raw files, ends OK with a note, no flat.txt. Mutation: take the offline pass and the
    save out of the ``try`` (the run then raises the stub's error and no file exists)."""

    def boom(view: Any, raw: Any, mode: str) -> Any:
        raise ValueError("odd cfi")

    monkeypatch.setattr(sampler, "_offline", boom)
    async with rig(tmp_path) as r:
        r.mix()
        run = await r.go(6)
        assert run.profile is None and run.flat_text is None and run.notes and "naming the samples failed" in run.notes[0]
        assert sorted(p.name for p in profile_dir(r).iterdir()) == ["samples.jsonl", "session.json"]
        assert json.loads((profile_dir(r) / "session.json").read_text())["note"] == run.notes[0]


async def test_a_cancel_during_the_offline_pass_saves_the_raw_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """M1: a cancel delivered at the offline pass's await writes the raw files, then re-raises. (A real worker thread is not
    cancellable: anyio returns its result and delivers the cancel at the next checkpoint, so the stub cancels at the await itself.)
    Mutation: take the offline pass out of the ``try`` (no file is written)."""
    async with rig(tmp_path) as r:
        r.mix()
        async with anyio.create_task_group() as tg:

            async def cancelled_run_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                tg.cancel_scope.cancel()
                await anyio.sleep(0)
                raise AssertionError("the cancel was not delivered")

            monkeypatch.setattr(sampler, "to_thread", SimpleNamespace(run_sync=cancelled_run_sync))

            async def body() -> None:
                await r.go(6)

            tg.start_soon(body)
        assert sorted(p.name for p in profile_dir(r).iterdir()) == ["samples.jsonl", "session.json"]
        assert json.loads((profile_dir(r) / "session.json").read_text())["ended"] == "cancelled"


async def test_an_exit_during_the_first_sample_is_failed_never_refused(tmp_path: Path) -> None:
    """M2: the first ``\\x03`` is answered by an exit: bytes went out, so FAILED ``not_caught``. Mutation: pass ``taken`` (0) to ``_loss_answer``."""
    async with rig(tmp_path) as r:
        r.mix()
        r.stub.exit_at = 0
        with pytest.raises(Failed) as lost:
            await r.go(60)
        assert lost.value.reason is Reason.NOT_CAUGHT and r.interrupts() == 1


async def test_loss_answer_refuses_only_when_nothing_was_sent() -> None:
    """M2 on ``_loss_answer`` itself: an asked end is REFUSED with nothing sent, FAILED once an interrupt went out."""
    live = SimpleNamespace(ended=SimpleNamespace(why="asked"))
    with pytest.raises(Refused):
        await sampler._loss_answer(live, FakeCalibration(), 0, False)  # noqa: SLF001
    with pytest.raises(Failed):
        await sampler._loss_answer(live, FakeCalibration(), 0, True)  # noqa: SLF001
    with pytest.raises(Failed):
        await sampler._loss_answer(SimpleNamespace(ended=SimpleNamespace(why="exited")), FakeCalibration(), 0, True)  # noqa: SLF001


async def test_session_json_carries_the_tool_version(tmp_path: Path) -> None:
    """m8: ``session.json`` names the version of the code that made the profile."""
    from threeds_mcp import __version__

    async with rig(tmp_path) as r:
        r.mix()
        await r.go(6)
        assert json.loads((profile_dir(r) / "session.json").read_text())["version"] == __version__


def test_the_offline_pass_unwinds_a_thumb_frame_through_r7() -> None:
    """m6: a Thumb CFI row with CFA = r7 + 8 unwinds when r7 is in the raw registers. Mutation: leave r7 out of the registers."""
    from threeds_mcp.gdb.unwind import CfiIndex, CfiRow
    from threeds_mcp.profile.sampler import _offline  # noqa: PLC2701

    sp, caller = 0x300000, 0x100123
    stack = b"".join(word.to_bytes(4, "little") for word in (0, 0, 0x300040, caller))  # caller's r7 at CFA-8 = sp+8, lr at CFA-4 = sp+12
    row = CfiRow(0x100010, 7, 8, {7: -8, 14: -4})
    view = SimpleNamespace(cfi=CfiIndex([(0x100000, 0x100100, [row])]), in_text=lambda a: 0x100000 <= a < 0x200000,
                           symbolizer=SimpleNamespace(lookup=lambda a: Frame(a, "f", 0, None, None)))  # fmt: skip
    from threeds_mcp.gdb.catch import _sample_registers  # noqa: PLC2701

    regs = _sample_registers({"pc": 0x100011, "sp": sp, "lr": 0, "r7": sp + 8, "cpsr": 0x20})
    entry: dict[str, Any] = {}
    _offline(view, [("1", regs, stack, entry)], "running")
    assert entry["frames"] == [0x100011, caller]
