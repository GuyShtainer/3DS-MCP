"""AT1b: ``n3ds_hold`` through the real gate, the real GdbClient on the socket stub, and a manifest read from a FILE by
the real registry (``max_hold_ms = 1000``). One shared list notes the play, every read, every process list and every abort
in the order they happen, so each test can say what came before what. Fake title id only; no real sleeps beyond a few ms
(the two gaps of the tool are patched to 10 ms)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio
import pytest

from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import GdbRig, gdb_rig
from tests.server_helpers import Harness
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.client import GdbError
from threeds_mcp.input import holds
from threeds_mcp.input.tools import play_budget, input_specs
from threeds_mcp.input.holds import build_hold_tools
from threeds_mcp.manifests import ManifestRegistry
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity

pytestmark = pytest.mark.anyio

COMBO = "L+Y"
BOOT = "sdmc:/3ds-mcp/holdapp/boot.txt"
FRAME = 0x100000  # the stub's seeded frame word (``FRAME_ADDRESS`` in tests/fakes/gdb.py)
MANIFEST = f"""title_id = "000400000F3DE701"
process_name = "HOLDAPP"
writable = ["sdmc:/3ds-mcp/holdapp/"]
logs = ["{BOOT}"]
symbols = ["g_frame"]
{{key}}
[symbol.g_frame]
address = "0x{FRAME:08x}"
size = 4
"""
BOOT_TEXT = f"build_id=HOLDBUILD1\nstart_ms=1\ng_frame_addr=0x{FRAME:x}\n\n"
HOLD_ZR_CSTICK = [{"buttons": ["ZR"], "ms": 2000, "cstick": [1.0, 0.0]}]


@dataclass
class Rig:
    h: Harness
    g: GdbRig
    registry: ManifestRegistry
    order: list[str] = field(default_factory=list)
    reads_fail: bool = False  # every read and process list fails (a link that went away)
    reads_fail_only: bool = False  # only the frame read fails (the app is gone, the list still answers)
    late_first_read_after_play: bool = False

    @property
    def guard(self):
        return self.g.rig.guard

    def after_play(self) -> list[str]:
        return self.order[self.order.index("play") + 1 :] if "play" in self.order else []


@asynccontextmanager
async def hold_rig(*, key: str = "max_hold_ms = 1000", accept: bool = True, ticking: bool = True) -> AsyncIterator[Rig]:
    mp = pytest.MonkeyPatch()
    mp.setattr(holds, "FRONT_GAP_S", 0.01)
    mp.setattr(holds, "FRESH_GAP_S", 0.01)
    mp.setattr(holds, "RETRY_GAP_S", 0.01)
    folder = state_dir() / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "holdapp.toml").write_text(MANIFEST.format(key=key))
    registry = ManifestRegistry(state_dir())
    try:
        async with gdb_rig(state_dir(), on_boot=lambda name, text: registry.refresh_boot(name, text)) as g:
            g.stub.processes[1].name = "HOLDAPP"
            g.stub.frame_ticks = ticking
            g.rig.files.files[BOOT] = BOOT_TEXT.encode()
            g.rig.files.files[BOOT_PATH] = BOOT_TEXT.encode()
            g.client._manifests = registry  # noqa: SLF001 - the registry reads the real file; the rig's fake held the test app
            g.rig.console.manifests = registry
            if accept:
                assert (await registry.accept("holdapp", g.rig.guard)).accepted
            reg, gate = assemble(
                g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), directory=state_dir(),
                extra_specs=[*input_specs(lambda: COMBO), *build_gdb_tools(g.rig.console, g.client),
                             *build_hold_tools(g.client, g.rig.console.calibration, lambda: COMBO)],
            )  # fmt: skip
            rig = Rig(Harness(g.rig, reg, gate, reg.build_mcp()), g, registry)
            _note_everything(rig)
            yield rig
    finally:
        mp.undo()


def _note_everything(rig: Rig) -> None:
    """Wrap the seams once: the guard's play and abort, the client's frame read and process list, all into ``rig.order``."""
    guard, client, order = rig.guard, rig.g.client, rig.order
    real_read, real_list = client.read_symbol_span, client.processes

    async def on_play(_guard, _number) -> None:
        order.append("play")

    guard.on_play = on_play

    async def abort() -> bool:
        order.append("abort")
        guard.aborts += 1
        return guard.reachable and not getattr(rig, "silent_guard", False)

    guard.abort = abort

    async def read(*args: Any, **kwargs: Any) -> bytes:
        after = "play" in order
        if after and (rig.reads_fail or rig.reads_fail_only):
            order.append("read_fail")
            raise GdbError("the app cannot be read")
        if after and rig.late_first_read_after_play and "read" not in rig.after_play():
            await anyio.sleep(0.05)  # the first answer after the play comes late
        data = await real_read(*args, **kwargs)
        order.append("read")
        return data

    async def procs() -> Any:
        if rig.reads_fail:
            order.append("procs_fail")
            raise GdbError("the process list cannot be read")
        found = await real_list()
        order.append("procs")
        return found

    client.read_symbol_span, client.processes = read, procs


def played(rig: Rig) -> list[list[tuple]]:
    return [[(s.buttons, s.ms, s.touch, s.cpad, s.cstick) for s in script] for script in rig.guard.plays]


def latched(rig: Rig) -> bool:
    return rig.h.gate.peek_latch() is not None or rig.guard.latch_reason is not None or bool(rig.guard.pending)


# ---------------------------------------------------------------- T1: the happy path, and the key
async def test_t1_one_second_of_a_is_played_once_and_proven_released(isolated_env):
    async with hold_rig() as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1000}])
        assert text.startswith("OK"), text
        assert played(r) == [[(("A",), 1000, None, None, None), ((), 100, None, None, None)]]
        assert sum(holds.ticks_for(s.ms) for s in r.guard.plays[0][:1]) == 60
        assert r.after_play() == ["read", "abort", "read"]  # an answer, THEN the fresh neutral, then an answer
        assert not latched(r) and r.guard.latch_calls == []


async def test_t1_without_the_key_a_long_hold_is_refused_naming_max_hold_ms_and_nothing_is_sent(isolated_env):
    async with hold_rig(key="") as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1000}])
        assert text.startswith("REFUSED") and "max_hold_ms" in text and "user must accept" in text
        assert r.guard.plays == [] and r.order == [] and not latched(r)


async def test_t1_a_manifest_that_waits_for_the_users_yes_is_refused_with_no_packet(isolated_env):
    async with hold_rig(accept=False) as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1000}])
        assert text.startswith("REFUSED") and r.guard.plays == [] and r.order == [] and not latched(r)


async def test_t1_a_hold_past_the_keys_limit_is_refused(isolated_env):
    async with hold_rig() as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1200}])
        assert text.startswith("REFUSED") and "limit is 1000 ms" in text
        assert r.guard.plays == [] and r.order == []


async def test_a_short_hold_needs_no_proof_and_sends_no_fresh_neutral(isolated_env):
    async with hold_rig() as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 100}])
        assert text.startswith("OK") and "short hold" in text
        assert r.after_play() == [] and r.guard.aborts == 0


async def test_a_failed_short_play_is_failed_play_failed_without_the_proof(isolated_env):
    async with hold_rig() as r:
        r.guard.fail_next = 1
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 100}])
        assert text.startswith("FAILED play_failed")
        assert r.after_play() == [] and r.guard.aborts == 0


# ---------------------------------------------------------------- T3, T4: what is played, what is never played
async def test_t3_one_step_with_zr_touch_and_cstick_plays_all_three(isolated_env):
    async with hold_rig() as r:
        steps = [{"buttons": ["ZR"], "ms": 500, "touch": [10, 20], "cstick": [1.0, 0.0]}]
        assert (await r.h.text("n3ds_hold", app="HOLDAPP", steps=steps)).startswith("OK")
        assert played(r)[0][0] == (("ZR",), 500, (10, 20), None, (1.0, 0.0))


@pytest.mark.parametrize("steps", [[{"buttons": ["HOME"], "ms": 100}], [{"buttons": ["A", "home"], "ms": 100}],
                                   [{"buttons": ["L", "Y"], "ms": 100}]])  # fmt: skip
async def test_t4_home_and_the_menu_combo_are_refused_with_no_packet(isolated_env, steps):
    async with hold_rig() as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=steps)
        assert text.startswith("REFUSED"), text
        assert r.guard.plays == [] and r.order == [] and not latched(r)


@pytest.mark.parametrize("steps", [[], [{"buttons": ["A"]}], [{"buttons": ["NOPE"], "ms": 100}]])
async def test_bad_steps_are_refused_with_no_packet(isolated_env, steps):
    async with hold_rig() as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=steps)
        assert text.startswith("REFUSED") or "error" in text.lower()
        assert r.guard.plays == [] and r.order == []


# ---------------------------------------------------------------- T5: the app must be in front
async def test_t5_a_constant_frame_word_is_refused_and_nothing_is_played(isolated_env):
    async with hold_rig(ticking=False) as r:
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1000}])
        assert text.startswith("REFUSED context_unknown") and "frame counter does not advance" in text
        assert r.guard.plays == [] and not latched(r)


async def test_the_9800_ms_edge_is_exact_both_ways_and_the_refusal_names_the_split(isolated_env):
    """588 ticks at 9800 ms: 4 x 2000 + 1800 is exactly 588; 5 x 1960 rounds each step up to 118 ticks = 590."""
    async with hold_rig(key="max_hold_ms = 9800") as r:
        over = [{"buttons": ["A"], "ms": 1960}] * 5
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=over)
        assert text.startswith("REFUSED") and "multiples of 50" in text and "2000 ms" in text
        assert r.guard.plays == [] and r.order == []
        exact = [{"buttons": ["A"], "ms": 2000}] * 4 + [{"buttons": ["A"], "ms": 1800}]
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=exact)
        assert text.startswith("OK") and "proven" in text
        assert len(r.guard.plays) == 1


async def test_a_loading_pause_gets_one_retry_after_a_pause_and_then_plays(isolated_env, monkeypatch):
    async with hold_rig(ticking=False) as r:
        real, calls = holds.advancing, []

        async def second_look(client, app, boot, gap_s):
            calls.append(1)
            result = await real(client, app, boot, gap_s=gap_s)
            r.g.stub.frame_ticks = True  # the loading ends before the retry
            return result

        monkeypatch.setattr(holds, "advancing", second_look)
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1000}])
        assert text.startswith("OK") and len(calls) == 2 and len(r.guard.plays) == 1


async def test_a_counter_that_never_moves_gets_exactly_one_retry_and_nothing_is_sent(isolated_env, monkeypatch):
    async with hold_rig(ticking=False) as r:
        real, calls = holds.advancing, []

        async def counted(client, app, boot, gap_s):
            calls.append(1)
            return await real(client, app, boot, gap_s=gap_s)

        monkeypatch.setattr(holds, "advancing", counted)
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 1000}])
        assert text.startswith("REFUSED context_unknown") and len(calls) == 2
        assert r.guard.plays == [] and not latched(r)


def _expire(rig: Rig, monkeypatch, expiring) -> None:
    """The proof's reads after the play number 1, 2, ...: those ``expiring(n)`` says hit an expired halt."""
    real, seen = holds.read_frame, []

    async def read(client, app, boot):
        if "play" in rig.order:
            seen.append(1)
            if expiring(len(seen)):
                raise holds.HaltExpired(1.0, True)
        return await real(client, app, boot)

    monkeypatch.setattr(holds, "read_frame", read)


@pytest.mark.parametrize("which", [1, 2])
async def test_a_halt_that_expires_in_the_proof_with_frames_still_is_unknown_latched(isolated_env, monkeypatch, which):
    """No frames after the expiry: no settle, no FAILED, UNKNOWN + latch."""
    async with hold_rig() as r:
        _expire(r, monkeypatch, lambda n: n == which)

        async def freeze(_guard, _number) -> None:
            r.order.append("play")
            r.g.stub.frame_ticks = False

        r.guard.on_play = freeze
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert "UNKNOWN" in text and "n3ds_neutral" in text and "halt budget" in text, text
        assert latched(r)
        assert "GDB_UNAVAILABLE" not in text.upper() and "EXPECT_FAILED" not in text.upper()


@pytest.mark.parametrize("which", [1, 2])
async def test_a_halt_that_expires_in_the_proof_with_frames_advancing_is_failed_deadline(isolated_env, monkeypatch, which):
    async with hold_rig() as r:
        _expire(r, monkeypatch, lambda n: n == which)
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert text.startswith("FAILED deadline"), text
        assert not latched(r) and r.after_play()[-3:] == ["read", "abort", "read"]


async def test_a_second_expired_halt_is_unknown(isolated_env, monkeypatch):
    async with hold_rig() as r:
        _expire(r, monkeypatch, lambda n: True)
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert "UNKNOWN" in text and "again" in text and "n3ds_neutral" in text and latched(r), text


# ---------------------------------------------------------------- T2: the other tools keep their short cap
async def test_t2_press_and_sequence_still_refuse_a_one_second_hold_with_this_manifest(isolated_env):
    async with hold_rig() as r:
        assert (await r.h.text("n3ds_press", buttons=["A"], hold_ms=1000)).startswith("REFUSED")
        assert (await r.h.text("n3ds_sequence", steps=[{"buttons": ["A"], "ms": 1000}])).startswith("REFUSED")
        assert r.guard.plays == []


# ---------------------------------------------------------------- T6: the proof after a long hold
async def test_t6_i_a_late_first_answer_still_comes_before_the_fresh_neutral(isolated_env):
    async with hold_rig() as r:
        r.late_first_read_after_play = True
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=HOLD_ZR_CSTICK[:1] and [{"buttons": ["ZR"], "ms": 900}])
        assert text.startswith("OK"), text
        assert r.after_play() == ["read", "abort", "read"]
        assert not latched(r)


async def test_t6_ii_a_guard_that_does_not_acknowledge_is_unknown_and_latched(isolated_env):
    async with hold_rig() as r:
        r.silent_guard = True
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert text.startswith("LATCH SET") or "UNKNOWN" in text, text
        assert "UNKNOWN" in text and "n3ds_neutral" in text and "did not acknowledge" in text
        assert latched(r)
        assert r.after_play() == ["read", "abort"]  # no second answer was taken after an abort nobody acknowledged


async def test_t6_iii_a_stub_closed_during_the_play_is_unknown_latched_and_names_n3ds_neutral(isolated_env):
    async with hold_rig() as r:
        async def close_the_stub(_guard, _number) -> None:
            r.order.append("play")
            r.g.client._port = 1  # noqa: SLF001 - nothing listens there any more: the connection is refused
            await r.g.stub.drop_connections()
            await r.g.client._drop()  # noqa: SLF001

        r.guard.on_play = close_the_stub
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert "UNKNOWN" in text and "n3ds_neutral" in text and latched(r), text
        assert r.guard.aborts == 0  # no answer at all: no fresh neutral was claimed


async def test_t6_iv_a_process_that_is_gone_while_the_list_answers_is_failed_and_not_latched(isolated_env):
    async with hold_rig() as r:
        async def app_exits(_guard, _number) -> None:
            r.order.append("play")
            r.reads_fail_only = True

        r.guard.on_play = app_exits
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert text.startswith("FAILED gdb_unavailable") and "input is released" in text, text
        assert r.after_play() == ["read_fail", "procs", "abort", "procs"]
        assert not latched(r) and r.guard.latch_calls == []


async def test_a_frame_counter_that_stands_still_after_the_hold_is_expect_failed_and_settled(isolated_env):
    async with hold_rig() as r:
        async def freeze(_guard, _number) -> None:
            r.order.append("play")
            r.g.stub.frame_ticks = False

        r.guard.on_play = freeze
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert text.startswith("FAILED expect_failed") and "frames stand still" in text, text
        assert r.after_play() == ["read", "abort", "read"] and not latched(r)


# ---------------------------------------------------------------- T14: the play itself failed
async def test_t14_a_failed_play_with_the_link_alive_is_failed_play_failed_one_abort_not_latched(isolated_env):
    async with hold_rig() as r:
        r.guard.fail_next = 1
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert text.startswith("FAILED play_failed"), text
        assert r.guard.aborts == 1 and r.after_play() == ["read", "abort", "read"]
        assert not latched(r) and r.guard.latch_calls == []


async def test_t14_a_failed_play_with_the_link_dead_is_unknown(isolated_env):
    async with hold_rig() as r:
        async def die(guard, _number) -> None:
            r.order.append("play")
            guard.fail_next = 1
            guard.reachable = False

        r.guard.on_play = die
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        assert "UNKNOWN" in text and "n3ds_neutral" in text, text
        assert latched(r) or r.guard.pending


# ---------------------------------------------------------------- the spec
async def test_the_budget_never_raises_on_bad_arguments_and_grows_with_the_script(isolated_env):
    async with hold_rig() as r:
        (spec,) = build_hold_tools(r.g.client, r.g.rig.console.calibration, lambda: COMBO)
        budget = spec.budget
        assert callable(budget)
        short, long = budget({"steps": [{"buttons": ["A"], "ms": 100}]}), budget({"steps": [{"buttons": ["A"], "ms": 9000}]})
        assert long.deadline_s - short.deadline_s >= 8.5
        for bad in ({}, {"steps": "x"}, {"steps": [None]}, {"steps": []}):
            assert budget(bad).deadline_s > 0
        assert spec.needs_gdb and spec.requires_flag == "gdb_attach" and spec.precheck is not None


async def test_the_budget_covers_the_worst_case_six_halting_reads_and_the_retry_pause(isolated_env):
    """The front proof twice (4 reads, the 0.5 s pause), the release proof (2 reads, 0.3 s), every read at its halt budget."""
    async with hold_rig() as r:
        (spec,) = build_hold_tools(r.g.client, r.g.rig.console.calibration, lambda: COMBO)
        cal = r.g.rig.console.calibration
        play = play_budget([1000]).deadline_s
        worst_reads = 6 * (cal.param("halt_budget_s") + cal.param("rsp_timeout_s"))
        pauses = 2 * holds.FRONT_GAP_S + holds.RETRY_GAP_S + holds.FRESH_GAP_S
        worst = play + holds._BOOT_TRIP_S + worst_reads + 2 * holds._LIST_TRIPS * cal.param("rsp_timeout_s") + pauses  # noqa: SLF001
        assert spec.budget({"steps": [{"buttons": ["A"], "ms": 1000}]}).deadline_s >= worst


# ---------------------------------------------------------------- settle is called only where the proof is complete
class _Session:
    """What ``prove_released`` asks of a gate session: a fresh neutral and ``settle``; both noted in order."""

    def __init__(self, log: list[str], acknowledges: bool = True) -> None:
        self.log, self.acknowledges = log, acknowledges
        self.settled: list[str] = []

    async def fresh_neutral(self) -> bool:
        self.log.append("fresh")
        return self.acknowledges

    def settle(self, reason: str) -> None:
        self.log.append("settle")
        self.settled.append(reason)


class _Client:
    def __init__(self, log: list[str], frames: list[int | None], lists: list[bool]) -> None:
        self.log, self.frames, self.lists = log, frames, lists

    async def processes(self) -> list[str]:
        self.log.append("list")
        if not self.lists.pop(0):
            raise GdbError("no list")
        return []


@pytest.mark.parametrize(
    "frames, lists, acks, verdict, settled",
    [
        ([5, 6], [], True, "ok", True),  # (c) the frames differ
        ([5, 5], [], True, "FAILED expect_failed", True),  # (d)
        ([None], [True, True], True, "FAILED gdb_unavailable", True),  # (e)
        ([5], [], False, "unknown", False),  # no acknowledgement
        ([5, None], [], True, "unknown", False),  # no second answer
        ([None], [False], True, "unknown", False),  # no answer at all
        ([None], [True], False, "unknown", False),  # (b) not acknowledged
        ([None], [True, False], True, "unknown", False),  # (b) no second list
    ],
)
async def test_settle_is_called_only_when_the_proof_is_complete(monkeypatch, frames, lists, acks, verdict, settled):
    from threeds_mcp.server.results import Unknown, ok

    log: list[str] = []
    session, client = _Session(log, acks), _Client(log, list(frames), list(lists))

    async def fake_read(_client, _app, _boot) -> int:
        value = client.frames.pop(0)
        log.append("read")
        if value is None:
            raise GdbError("no frame")
        return value

    monkeypatch.setattr(holds, "read_frame", fake_read)
    monkeypatch.setattr(holds, "FRESH_GAP_S", 0.0)
    outcome = type("Outcome", (), {"ok": True, "error": ""})()
    try:
        result = await holds.prove_released(session, client, "app", None, outcome, ok("done"), limit_s=1.0)
        text = "ok" if result.cls.value == "OK" else f"FAILED {result.reason.value}"
    except Unknown:
        text = "unknown"
    assert text == verdict and bool(session.settled) is settled
    if session.settled:  # the fresh neutral went out before the settle, and a good answer went before the fresh neutral
        assert log.index("fresh") < log.index("settle") and log.index("fresh") > 0


@pytest.mark.parametrize("then, want", [("stop", "FAILED expect_failed"), ("gone", "FAILED gdb_unavailable")])
async def test_after_an_expired_halt_the_second_proof_decides_the_answer(isolated_env, monkeypatch, then, want):
    """The resume proof saw frames; the app stands still, or cannot be read, by the time of the second release proof."""
    async with hold_rig() as r:
        real, seen = holds.read_frame, []

        async def read(client, app, boot):
            if "play" in r.order:
                seen.append(1)
                if len(seen) == 1:
                    raise holds.HaltExpired(1.0, True)
                if then == "gone":
                    raise GdbError("the app cannot be read")
                r.g.stub.frame_ticks = False
            return await real(client, app, boot)

        monkeypatch.setattr(holds, "read_frame", read)
        text = await r.h.text("n3ds_hold", app="HOLDAPP", steps=[{"buttons": ["A"], "ms": 900}])
        words = "frames stand still" if then == "stop" else "gone or unreadable"
        assert text.startswith(want) and words in text and "g_frame advancing" not in text, text
        assert not latched(r)
