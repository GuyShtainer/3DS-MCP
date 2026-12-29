"""AT2: samples (reads and pictures) while ``n3ds_hold`` holds. The pure plan and the sampler run on a fake clock; the tool
runs through the real gate on the socket stub (``hold_rig``), with a real ``Screens`` for the files and a fake link client
for the pictures. Fake title id only."""

from __future__ import annotations

import functools
import hashlib
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests import test_hold_tool
from tests.test_hold_tool import Rig, latched
from threeds_mcp.gdb.client import GdbError, HaltExpired
from threeds_mcp.input import holds, samples
from threeds_mcp.input.holds import build_hold_tools
from threeds_mcp.input.samples import Sample, during, held_spans, parse_samples, run_samples
from threeds_mcp.script import step_from_dict
from threeds_mcp.link import client as link_client
from threeds_mcp.screens import Screens
from threeds_mcp.screens.image import Pixels
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

PICTURE = Pixels(2, 1, b"\x01\x02\x03\x04\x05\x06")
LONG = [{"buttons": ["A"], "ms": 900}]
SHORT = [{"buttons": ["A"], "ms": 100}]
READ = ["g_frame"]


# ---------------------------------------------------------------- AT2.1: the plan of the samples
def test_a_good_list_is_parsed():
    got = parse_samples([{"ms": 0, "read": ["a", "b"]}, {"ms": 0, "shot": "top"}, {"ms": 900, "shot": "bottom"}], 900)
    assert got == (Sample(0, read=("a", "b")), Sample(0, shot="top"), Sample(900, shot="bottom"))


R = {"ms": 0, "read": ["a"]}


@pytest.mark.parametrize(
    "raw, number",
    [
        ([R, "x"], 2),
        ([{"ms": 0}], 1),
        ([{"ms": 0, "read": ["a"], "shot": "top"}], 1),
        ([{**R, "extra": 1}], 1),
        ([{"ms": 1.5, "read": ["a"]}], 1),
        ([{"ms": True, "read": ["a"]}], 1),
        ([{"ms": -1, "read": ["a"]}], 1),
        ([{"ms": 901, "read": ["a"]}], 1),
        ([{"ms": 5, "read": ["a"]}, {"ms": 4, "read": ["a"]}], 2),
        ([{"ms": 0, "read": []}], 1),
        ([{"ms": 0, "read": [str(i) for i in range(17)]}], 1),
        ([{"ms": 0, "read": ["a", "a"]}], 1),
        ([{"ms": 0, "read": [1]}], 1),
        ([{"ms": 0, "shot": "both"}], 1),
        ([R] * 9, 9),
        ([{"ms": 0, "shot": "top"}] * 5, 5),
    ],
)
def test_each_bad_item_is_refused_with_its_number(raw, number):
    with pytest.raises(Refused) as caught:
        parse_samples(raw, 900)
    assert caught.value.reason is Reason.BAD_ARGUMENT and f"sample {number}:" in caught.value.text


def test_samples_that_are_no_list_are_refused():
    with pytest.raises(Refused):
        parse_samples({"ms": 0, "read": ["a"]}, 900)


def test_during_is_wholly_inside_both_edges():
    held = ((0, 900),)
    assert during(200, 700, held) and not during(199, 700, held) and not during(200, 701, held)


# ---------------------------------------------------------------- AT2.2: the sampler on a fake clock
class Clock:
    def __init__(self) -> None:
        self.now = 50.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await anyio.sleep(0)


async def _run(items, clock, *, read=None, shot=None, stop=None, total=2000):
    async def good_read(names):
        clock.now += 0.01
        return {name: {"type": "u32", "value": 1} for name in names}

    async def good_shot(_screen, _deadline_s):
        clock.now += 1.5
        return PICTURE

    return await run_samples(
        parse_samples(items, total), read=read or good_read, shot=shot or good_shot, clock=clock, sleep=clock.sleep,
        t0=clock.now, total_ms=total, stop=stop or anyio.Event(),
    )  # fmt: skip


async def test_t8_samples_run_in_order_at_their_times_and_a_late_one_is_not_during():
    clock, deadlines = Clock(), []

    async def slow(_screen, deadline_s):
        deadlines.append(round(deadline_s, 2))
        clock.now += 1.5
        return PICTURE

    run = await _run([{"ms": 0, "read": READ}, {"ms": 300, "shot": "top"}, {"ms": 1000, "read": READ}], clock, shot=slow)
    rows = [r.row(50.0, ((0, 2000),)) for r in run.records]
    assert [(r["start_ms"], r["end_ms"], r["during"]) for r in rows] == [(0, 10, False), (300, 1800, True), (1800, 1810, False)]
    assert rows[0]["values"] == {"g_frame": {"type": "u32", "value": 1}} and run.records[1].pixels is PICTURE
    assert deadlines == [1.7 + samples.PICTURE_TAIL_S] and run.hard is None


async def test_t10_one_failing_picture_leaves_the_other_samples_alone():
    clock, calls = Clock(), []

    async def once(screen, _deadline_s):
        calls.append(screen)
        if len(calls) == 1:
            raise link_client.LinkError("the link went quiet")
        return PICTURE

    run = await _run([{"ms": 0, "shot": "top"}, {"ms": 100, "shot": "bottom"}, {"ms": 200, "read": READ}], clock, shot=once)
    assert [r.error for r in run.records] == ["the link went quiet", "", ""] and run.hard is None
    assert run.records[1].pixels is PICTURE and run.records[2].values


@pytest.mark.parametrize("error", [HaltExpired(1.0, True), Unknown(Reason.INTERNAL, "crash"), samples.ProcessGone("gone"), KeyError("x")])
async def test_each_hard_error_ends_the_sampling(error):
    clock = Clock()

    async def read(_names):
        raise error

    run = await _run([{"ms": 0, "read": READ}, {"ms": 100, "read": READ}], clock, read=read)
    assert run.hard is error and run.records[1].error == samples.STOPPED and run.records[1].started is None


@pytest.mark.parametrize("error", [GdbError("no"), Refused(Reason.PROBE_HUSHED, "no"), OSError("no"), TimeoutError("no")])
async def test_each_ordinary_error_stays_in_its_sample(error):
    clock, seen = Clock(), []

    async def read(_names):
        seen.append(1)
        raise error

    run = await _run([{"ms": 0, "read": READ}, {"ms": 100, "read": READ}], clock, read=read)
    assert run.hard is None and len(seen) == 2 and all(r.error for r in run.records)


async def test_stop_ends_a_wait_and_the_rest_are_not_taken():
    stop = anyio.Event()
    clock = Clock()

    async def forever(_seconds):
        stop.set()
        await anyio.sleep_forever()

    with anyio.fail_after(2):
        run = await run_samples(
            (Sample(500, read=("a",)), Sample(600, read=("a",))), read=None, shot=None, clock=clock, sleep=forever,
            t0=clock.now, total_ms=900, stop=stop,
        )  # fmt: skip
    assert [r.error for r in run.records] == [samples.HOLD_OVER] * 2


# ---------------------------------------------------------------- AT2.3, AT2.5: in the tool
class Link:
    """A fake ``LinkClient``: ``answers`` are consumed per shot (an exception is raised, ``"hang"`` waits for ``release``)."""

    def __init__(self) -> None:
        self.answers: list[object] = []
        self.asked: list[tuple[int, float]] = []
        self.release = threading.Event()
        self.hanging = threading.Event()

    def __call__(self, _host, _port, _key):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def shot_exact(self, screens, *, deadline_s):
        self.asked.append((screens, deadline_s))
        answer = self.answers.pop(0) if self.answers else "good"
        if answer == "hang":
            self.hanging.set()
            self.release.wait(10)
        if isinstance(answer, Exception):
            raise answer
        name = "top" if screens == 1 else "bottom"
        header = SimpleNamespace(torn=answer == "torn_header")
        return SimpleNamespace(pixels={name: PICTURE}, headers={name: header}, late_torn=answer == "late_torn")


@dataclass
class Sampled:
    r: Rig
    link: Link
    folder: Path

    def script(self, *, seconds: float = 0.0, anchor: str = "start", during=None) -> None:
        """The guard's play takes ``seconds`` and then answers with a real anchor (or 0, or one 10 s late)."""
        guard = self.r.guard
        real = guard.play

        async def play(script):
            start = time.monotonic()
            guard.play_s = seconds
            if during is not None:
                during()
            outcome = await real(script)
            return replace(outcome, anchor_mono={"start": start, "none": 0.0, "late": start + 10.0}[anchor])

        guard.play = play

    async def hold(self, items, steps=LONG) -> str:
        return await self.r.h.text("n3ds_hold", app="HOLDAPP", steps=steps, samples=items)

    async def data(self, items, steps=LONG):
        results = []
        real = self.r.h.gate._finish  # noqa: SLF001 - the result object, not its text

        def keep(result, session):
            results.append(result)
            return real(result, session)

        self.r.h.gate._finish = keep  # noqa: SLF001
        text = await self.hold(items, steps)
        return text, results[-1].data


@asynccontextmanager
async def sampled(monkeypatch, tmp_path, *, paired: bool = True, hush_check=None) -> AsyncIterator[Sampled]:
    link = Link()
    target = SimpleNamespace(host="test-host", port=1, key=b"k") if paired else None
    monkeypatch.setattr(link_client, "default_link_target", lambda: target)
    monkeypatch.setattr(link_client, "LinkClient", link)
    wired = functools.partial(build_hold_tools, shot=holds.link_picture, hush_check=hush_check)
    monkeypatch.setattr(test_hold_tool, "build_hold_tools", wired)
    async with test_hold_tool.hold_rig() as r:
        folder = tmp_path / "run"
        r.g.rig.console.screens = Screens(shots_dir=lambda: folder)
        yield Sampled(r, link, folder)


async def test_reads_and_pictures_during_the_hold_are_answered_with_files_and_hashes(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        s.script(seconds=0.6)  # ends well before the last sample, so which timer fires first never decides
        text, data = await s.data([{"ms": 0, "read": READ}, {"ms": 250, "shot": "top"}, {"ms": 300, "read": READ},
                                   {"ms": 900, "shot": "bottom"}])  # fmt: skip
        assert text.startswith("OK"), text
        first, picture, read, late = data["samples"]
        assert data["timing"] == "guard" and data["released"] == "proven"
        assert first["during"] is False and picture["during"] is True and read["during"] is True and late["during"] is False
        assert read["values"]["g_frame"]["type"] == "bytes" and read["values"]["g_frame"]["value"]
        assert picture["file"] == "shot-hold-during-001_top.png"
        assert picture["sha256"] == hashlib.sha256((s.folder / picture["file"]).read_bytes()).hexdigest()
        assert late["error"] == samples.HOLD_OVER and late["start_ms"] is None
        assert [a[0] for a in s.link.asked] == [1] and 0 < s.link.asked[0][1] <= 0.9 + samples.PICTURE_TAIL_S
        assert s.r.after_play() == ["read", "abort", "read"] and not latched(s.r)


@pytest.mark.parametrize("anchor, timing", [("none", "estimated"), ("late", "guard")])
async def test_the_times_are_counted_from_the_guards_own_start(isolated_env, monkeypatch, tmp_path, anchor, timing):
    async with sampled(monkeypatch, tmp_path) as s:
        s.script(seconds=0.9, anchor=anchor)
        text, data = await s.data([{"ms": 300, "shot": "top"}])
        row = data["samples"][0]
        assert text.startswith("OK") and data["timing"] == timing
        if anchor == "late":  # arming took seconds: the picture was taken before the hold began
            assert row["during"] is False and row["start_ms"] < -9000 and row["file"].startswith("shot-hold-late-")
        else:
            assert row["during"] is True and row["file"].startswith("shot-hold-during-")


@pytest.mark.parametrize(
    "answer, error",
    [("late_torn", "torn"), ("torn_header", "torn"), (link_client.LinkError("quiet"), "quiet")],
)
async def test_a_torn_or_failed_picture_is_that_samples_error_and_writes_no_file(isolated_env, monkeypatch, tmp_path, answer, error):
    async with sampled(monkeypatch, tmp_path) as s:
        s.link.answers = [answer]
        s.script(seconds=0.9)
        text, data = await s.data([{"ms": 0, "shot": "top"}])
        row = data["samples"][0]
        assert text.startswith("OK") and row["error"] == error and "file" not in row and not s.folder.exists()


async def test_no_key_is_link_not_paired(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path, paired=False) as s:
        s.script(seconds=0.9)
        text, data = await s.data([{"ms": 0, "shot": "top"}])
        assert text.startswith("OK") and data["samples"][0]["error"] == "link_not_paired"


async def test_a_picture_that_cannot_be_written_is_that_samples_error(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        s.folder.write_text("a file where the folder should be")
        s.script(seconds=0.9)
        text, data = await s.data([{"ms": 0, "shot": "top"}])
        assert text.startswith("OK") and "not stored" in data["samples"][0]["error"], text


@pytest.mark.parametrize("items", [[{"ms": 0, "read": ["nope"]}], [{"ms": 901, "read": READ}], [{"ms": 0, "shot": "left"}]])
async def test_a_bad_sample_is_refused_with_no_packet(isolated_env, monkeypatch, tmp_path, items):
    """901 ms is past the caller's 900 ms script: the neutral tail is not part of the samples' time."""
    async with sampled(monkeypatch, tmp_path) as s:
        text = await s.hold(items)
        assert text.startswith("REFUSED bad_argument"), text
        assert s.r.guard.plays == [] and s.r.order == []


async def test_the_quiet_window_is_checked_before_every_read_and_no_packet_follows_a_refusal(isolated_env, monkeypatch, tmp_path):
    calls: list[int] = []

    def hush(_manifest):
        calls.append(1)
        if len(calls) > 2:  # the precheck and the body's plan pass; the window opens during the play
            raise Refused(Reason.PROBE_HUSHED, "hushed")

    async with sampled(monkeypatch, tmp_path, hush_check=hush) as s:
        real = s.r.g.client.resolve_target
        monkeypatch.setattr(s.r.g.client, "resolve_target", lambda app: replace(real(app), probe=True))
        s.script(seconds=0.3)
        text, data = await s.data([{"ms": 0, "read": READ}])
        assert text.startswith("OK") and "hushed" in data["samples"][0]["error"], text
        assert "procs" not in s.r.order and s.r.after_play() == ["read", "abort", "read"]


async def test_the_play_ends_first_and_the_samples_left_over_say_so(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        s.script(seconds=0.05)
        with anyio.fail_after(5):
            text, data = await s.data([{"ms": 800, "read": READ}])
        assert text.startswith("OK") and data["samples"][0]["error"] == samples.HOLD_OVER


async def test_t22_a_refused_play_with_a_sample_at_0_ms_stays_refused_and_the_read_finishes(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        real_read, done, playing = s.r.g.client.read_symbol_span, [], []

        async def slow(*args, **kwargs):
            sampling = bool(playing)
            if sampling:
                await anyio.sleep(0.1)
            got = await real_read(*args, **kwargs)
            if sampling:
                done.append(1)
            return got

        async def health(_self, *_args, **_kwargs):
            playing.append(1)
            await anyio.sleep(0.02)
            raise Refused(Reason.HEALTH_DUE, "a health check is due")

        s.r.g.client.read_symbol_span = slow
        monkeypatch.setattr(GateSession, "play", health)
        text = await s.hold([{"ms": 0, "read": READ}])
        assert text.startswith("REFUSED health_due"), text
        assert done == [1] and not latched(s.r) and s.r.guard.plays == []


# ---------------------------------------------------------------- hard errors during the play
def _fail_sample_read(s: Sampled, error: Exception) -> list[str]:
    """The sample's own read raises ``error`` once the play runs; the proof's reads answer."""
    real = s.r.g.client.read_symbol_span
    state: list[str] = []

    async def read(*args, **kwargs):
        if state == ["playing"]:
            state.append("failed")
            raise error
        return await real(*args, **kwargs)

    s.r.g.client.read_symbol_span = read
    return state


def _abortable(s: Sampled, state: list[str] | None = None, *, during=None) -> list[str]:
    """A play that hangs until the guard is told to abort; the returned marks note both."""
    guard, marks = s.r.guard, []
    real_play, real_abort = guard.play, guard.abort
    guard.hang = anyio.Event()

    async def abort():
        marks.append("abort")
        guard.hang.set()
        return await real_abort()

    async def play(script):
        if state is not None:
            state.append("playing")
        if during is not None:
            during()
        outcome = await real_play(script)
        marks.append("play returned")
        return replace(outcome, anchor_mono=0.0)

    guard.abort, guard.play = abort, play
    return marks


async def test_t9_a_stub_silent_inside_the_halt_aborts_the_play_and_latches(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        stub = s.r.g.stub
        marks = _abortable(s, during=lambda: setattr(stub, "stall_m", True))
        with anyio.fail_after(20):
            text = await s.hold([{"ms": 0, "read": READ}, {"ms": 500, "read": READ}])
        assert "UNKNOWN" in text and "n3ds_neutral" in text and "halt budget" in text, text
        assert marks == ["abort", "play returned"] and latched(s.r)


@pytest.mark.parametrize("ticking", [True, False])
@pytest.mark.parametrize("steps", [LONG, SHORT])
async def test_an_expired_halt_in_a_sample_is_unknown_unless_frames_advance(isolated_env, monkeypatch, tmp_path, ticking, steps):
    async with sampled(monkeypatch, tmp_path) as s:
        state = _fail_sample_read(s, HaltExpired(1.0, True))
        stop_frames = None if ticking else lambda: setattr(s.r.g.stub, "frame_ticks", False)
        marks = _abortable(s, state, during=stop_frames)
        with anyio.fail_after(20):
            text = await s.hold([{"ms": 0, "read": READ}], steps=steps)
        assert marks[0] == "abort", text
        if ticking:
            assert text.startswith("FAILED deadline") and not latched(s.r), text
            assert s.r.guard.aborts == 2 and s.r.order[-3:] == ["read", "abort", "read"]  # proven, also after a short hold
        else:
            assert "UNKNOWN" in text and "n3ds_neutral" in text and latched(s.r), text


@pytest.mark.parametrize(
    "error, words",
    [(Unknown(Reason.DEADLINE, "the detach is not confirmed"), "not confirmed"), (KeyError("odd"), "KeyError")],
)
async def test_a_raised_unknown_or_a_surprise_in_a_sample_aborts_and_latches(isolated_env, monkeypatch, tmp_path, error, words):
    async with sampled(monkeypatch, tmp_path) as s:
        state = _fail_sample_read(s, error)
        marks = _abortable(s, state)
        with anyio.fail_after(20):
            text = await s.hold([{"ms": 0, "read": READ}], steps=SHORT)
        assert "UNKNOWN" in text and words in text and "n3ds_neutral" in text and latched(s.r), text
        assert marks == ["abort", "play returned"]


async def test_a_hard_sample_with_no_acknowledgement_is_unknown(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        state = _fail_sample_read(s, HaltExpired(1.0, True))
        _abortable(s, state)
        heard, answers = s.r.guard.abort, [False]  # only the sample's own abort goes unanswered

        async def abort():
            acked = await heard()
            return answers.pop() if answers else acked

        s.r.guard.abort = abort
        with anyio.fail_after(20):
            text = await s.hold([{"ms": 0, "read": READ}])
        assert "UNKNOWN" in text and "after a failed sample" in text and latched(s.r), text


@pytest.mark.parametrize("steps", [LONG, SHORT])
async def test_a_process_that_is_gone_is_failed_after_the_release_proof(isolated_env, monkeypatch, tmp_path, steps):
    async with sampled(monkeypatch, tmp_path) as s:
        state: list[str] = []
        real = s.r.g.client.read_symbol_span

        async def read(*args, **kwargs):
            if "playing" in state:
                raise GdbError("the app cannot be read")
            return await real(*args, **kwargs)

        s.r.g.client.read_symbol_span = read
        marks = _abortable(s, state, during=lambda: setattr(s.r.g.stub.processes[1], "name", "OTHER"))
        with anyio.fail_after(20):
            text = await s.hold([{"ms": 0, "read": READ}], steps=steps)
        assert text.startswith("FAILED gdb_unavailable") and not latched(s.r), text
        assert marks[0] == "abort" and s.r.order[-3:] == ["procs", "abort", "procs"], s.r.order


async def test_a_process_missing_from_one_list_is_failed_even_when_it_answers_again(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        state = _fail_sample_read(s, GdbError("one bad read"))
        real, missed = s.r.g.client.processes, []

        async def processes():
            found = await real()
            if "failed" in state and not missed:
                missed.append(True)
                return [p for p in found if p.name != "HOLDAPP"]
            return found

        s.r.g.client.processes = processes
        s.script(seconds=0.6, during=lambda: state.append("playing"))
        with anyio.fail_after(20):
            text = await s.hold([{"ms": 0, "read": READ}])
        assert missed and text.startswith("FAILED gdb_unavailable") and not latched(s.r), text


async def test_an_error_with_the_process_still_there_is_only_that_samples_error(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        state = _fail_sample_read(s, GdbError("one bad read"))
        s.script(seconds=0.6, during=lambda: state.append("playing"))
        text, data = await s.data([{"ms": 0, "read": READ}, {"ms": 200, "read": READ}])
        assert text.startswith("OK"), text
        assert data["samples"][0]["error"] == "one bad read" and data["samples"][1]["values"]
        assert s.r.order.count("procs") == 1


async def test_the_plays_own_unknown_goes_first(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        state = _fail_sample_read(s, KeyError("odd"))

        async def lost(_self, *_args, **_kwargs):
            state.append("playing")
            await anyio.sleep(0.05)
            raise Unknown(Reason.GUARD_LOST, "the guard went away")

        monkeypatch.setattr(GateSession, "play", lost)
        text = await s.hold([{"ms": 0, "read": READ}])
        assert "UNKNOWN guard_lost" in text and "KeyError" not in text and latched(s.r), text


# ---------------------------------------------------------------- a cancel, the budget
async def test_a_cancel_while_a_picture_hangs_aborts_within_a_second(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        s.link.answers = ["hang"]
        s.r.guard.hang = anyio.Event()  # the play is in flight too
        aborted: list[float] = []
        heard = s.r.guard.abort

        async def abort():
            aborted.append(time.monotonic())
            return await heard()

        s.r.guard.abort = abort
        release = threading.Timer(4.0, s.link.release.set)  # without abandon_on_cancel the cancel waits for this
        release.start()
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(s.hold, [{"ms": 0, "shot": "top"}])
                with anyio.fail_after(10):
                    while not (s.link.hanging.is_set() and s.r.guard.playing):
                        await anyio.sleep(0.01)
                began = time.monotonic()
                group.cancel_scope.cancel()
        finally:
            release.cancel()
            s.link.release.set()
        assert aborted and aborted[0] - began < 1.0


async def test_the_budget_grows_by_what_can_come_after_the_play(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        (spec,) = build_hold_tools(s.r.g.client, s.r.g.rig.console.calibration)
        cal = s.r.g.rig.console.calibration
        per_read = cal.param("halt_budget_s") + cal.param("rsp_timeout_s")

        def deadline(items):
            args = {"steps": LONG} if items is None else {"steps": LONG, "samples": items}
            return spec.budget(args).deadline_s

        plain = deadline(None)
        assert deadline([{"ms": 0, "read": READ}]) - plain >= per_read
        assert deadline([{"ms": 0, "shot": "top"}]) - plain >= samples.PICTURE_TAIL_S + link_client.CONNECT_TIMEOUT_S
        for bad in ("x", [None], 3):
            assert deadline(bad) == plain


# ---------------------------------------------------------------- "during" means while something is held
def _spans(*steps: dict) -> tuple:
    return held_spans([step_from_dict(step) for step in steps])


def test_held_stretches_join_neighbours_and_a_neutral_step_ends_one():
    a, b, rest = {"buttons": ["A"], "ms": 1000}, {"buttons": ["B"], "ms": 1000}, {"ms": 200}
    one = _spans(a, b)
    assert one == ((0, 2000),) and during(900, 950, one)
    two = _spans(a, rest, a)
    assert two == ((0, 1000), (1200, 2200)) and not during(1100, 1110, two) and during(1500, 1510, two)
    assert _spans({"touch": [1, 1], "ms": 100}) == ((0, 100),) and _spans({"cpad": [0.5, 0], "ms": 100}) == ((0, 100),)
    assert _spans(rest, {"cpad": [0, 0], "cstick": [0, 0], "ms": 100}) == ()


async def test_a_sample_after_the_input_was_let_go_is_not_during(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        s.script(seconds=0.9)
        steps = [{"buttons": ["A"], "ms": 100}, {"ms": 800}]
        text, data = await s.data([{"ms": 400, "read": READ}, {"ms": 500, "shot": "top"}], steps=steps)
        read, picture = data["samples"]
        assert read["during"] is False and picture["during"] is False, text
        assert picture["file"].startswith("shot-hold-late-")


async def test_a_hold_that_holds_nothing_is_refused_with_no_packet(isolated_env, monkeypatch, tmp_path):
    async with sampled(monkeypatch, tmp_path) as s:
        text = await s.r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"ms": 900}])
        assert text.startswith("REFUSED bad_argument") and "nothing is held" in text, text
        assert s.r.guard.plays == [] and s.r.order == []
