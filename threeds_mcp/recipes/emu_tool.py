"""``n3ds_emu_vs_hw``: one recipe run on the console and on the emulator, then compared (KIT-PLAN section 2.K13, Part A).

The tool holds the Mac's heavy lock (K24's ``heavy_lock``, no second lock) for the whole of it, runs the console half with the
recipe's ``inputs`` only, runs the emulator half with ``inputs`` plus ``emu_only`` (for example a ``plant`` that exists only on
the emulator side), and files K8's run diff under three heads: differences, timing not judged on the emulator (R9), and steps
the emulator could not do (skipped, never passed).

The recipe tools that resolve a recipe into a plan and run it on the console (K7-3) are separate work: they come in as the
``Seams`` below. Until they are bound the tool answers REFUSED ``recipe_hidden``.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
import wave
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread

from threeds_mcp.config import state_dir
from threeds_mcp.recipes import audiocmp
from threeds_mcp.recipes.backend_emu import (
    EMULATOR_TAG,
    AudioClip,
    SKIP_WHY,
    EmulatorUnavailable,
    Harness,
    HarnessFactory,
    emu_host,
    run_emulator,
    unavailable_factory,
)
from threeds_mcp.appprobe.abi import ProbeDecodeError
from threeds_mcp.appprobe.ring import RingDump, RingMismatch
from threeds_mcp.recipes.backend_emu_batch import BatchHarness, run_emulator_batch
from threeds_mcp.recipes.plan import Plan
from threeds_mcp.recipes.tools import END_REASONS, NEXT_REASONS, START_REASONS
from threeds_mcp.recipes.ring_compare import (
    RingReadError,
    RingWhere,
    compare_rings,
    read_emulator_ring,
    ring_differences,
    ring_prefetch,
)
from threeds_mcp.run.diff import diff_runs
from threeds_mcp.run.evidence import EvidenceRefused, evidence_path
from threeds_mcp.run.results import _SHOT_FILE, ResultsError, read_results
from threeds_mcp.run.tags import Tag
from threeds_mcp.screens import audio as console_audio
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.deadlines import RECIPE_RUN_MAX_S, ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

MAX_ARGS = 16
MAX_TEXT = 200
TIMING_PREFIXES = ("frame_", "span", "mem_")  # counters the emulator's clock cannot judge
BUSY_SCRIPTS = ("public_check.sh",)  # a merged gate's script, seen in the arguments of a shell
_SHELLS = frozenset({"zsh", "bash", "sh", "dash"})
_PYTHON = re.compile(r"python[0-9.]*(\.exe)?\Z", re.IGNORECASE)

Resolve = Callable[[str, Mapping[str, str]], Plan | ToolResult]
"""``(recipe, inputs)`` to the plan, or the refusal that says why it cannot be made."""
Hardware = Callable[[GateSession, str, Mapping[str, str]], Awaitable[ToolResult]]
"""The console half: runs the recipe on the console and returns OK with ``run`` (the run folder's name) in its data."""


@dataclass(frozen=True)
class Seams:
    """What K7-3 supplies. ``resolve`` makes the plan for the emulator half; ``hardware`` runs the console half."""

    resolve: Resolve
    hardware: Hardware


async def _hidden_hardware(session: GateSession, recipe: str, inputs: Mapping[str, str]) -> ToolResult:  # noqa: ARG001
    return refused(Reason.RECIPE_HIDDEN, "the recipe tools are not registered on this server yet")


def _hidden_resolve(recipe: str, inputs: Mapping[str, str]) -> ToolResult:  # noqa: ARG001
    return refused(Reason.RECIPE_HIDDEN, "the recipe tools are not registered on this server yet")


HIDDEN = Seams(_hidden_resolve, _hidden_hardware)


def _ps_rows() -> str:
    """``ps`` rows of ``pid ppid args`` (the whole command line: ``comm`` alone shows the framework's Python for a pytest)."""
    return subprocess.run(["ps", "-axo", "pid=,ppid=,args="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", timeout=5, check=False).stdout  # noqa: S603, S607


def _holder(args: str) -> str | None:
    """What a command line is, when it is a test run or a gate script (``None`` for anything else, shells and their pytest text included)."""
    words = args.split()
    if not words:
        return None
    first = Path(words[0]).name
    if first in _SHELLS:
        return next((f"{name} is running" for name in BUSY_SCRIPTS if any(Path(w).name == name for w in words[1:3])), None)
    if _PYTHON.match(first) and any(a == "-m" and b == "pytest" for a, b in zip(words[1:], words[2:])):
        return "pytest is running"
    if (_PYTHON.match(first) and len(words) > 1 and Path(words[1]).name == "pytest") or first == "pytest":
        return "pytest is running"
    return None


def process_busy(ps: Callable[[], str] = _ps_rows) -> str | None:
    """The first running pytest or merged-gate script (by command line, not one of our own ancestors), as text; None when none.
    ``ps`` returns the rows ``pid ppid args`` (a test passes its own)."""
    try:
        out = ps()
    except (OSError, subprocess.SubprocessError):
        return None
    rows: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows[int(parts[0])] = (int(parts[1]), parts[2])
    ours: set[int] = set()
    pid = os.getpid()
    while pid in rows and pid not in ours:
        ours.add(pid)
        pid = rows[pid][0]
    for pid, (_parent, args) in sorted(rows.items()):
        if pid not in ours and (what := _holder(args)):
            return what
    return None


def _clean_map(value: Any, what: str) -> dict[str, str] | str:
    """``value`` as a small mapping of text to text, or the reason it is not one."""
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_ARGS:
        return f"{what} is a small mapping of names to values"
    out: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or len(key) > 40 or isinstance(item, (dict, list)) or item is None:
            return f"{what} holds names and plain values only"
        text = str(item)
        if len(text) > MAX_TEXT:
            return f"{what}[{key!r}] is longer than {MAX_TEXT} characters"
        out[key] = text
    return out


TIMING_NOTE = "timing, not judged on the emulator"
NOT_MEASURED_NOTE = "not measured on the emulator"  # a counter that is not a clock (the emulator writes no counters at all)


def _is_timing(counter: str) -> bool:
    return counter.startswith(TIMING_PREFIXES) or counter.startswith("span:")


def sort_diff(data: Mapping[str, Any], emu_skipped: tuple[str, ...]) -> dict[str, Any]:
    """K8's diff data filed under the three heads. A timing counter is never a difference. A step the emulator skipped is listed apart
    (its console verdict against SKIPPED is not a difference and not a pass). The emulator's own tag is expected."""
    timing = [{**c, "note": TIMING_NOTE if _is_timing(str(c.get("counter", ""))) else NOT_MEASURED_NOTE} for c in data.get("counters_past", [])]
    timing += [{"counter": name, "note": "in one run only"} for name in data.get("counters_missing_in_one_run", [])]
    skipped_ids = set(emu_skipped)
    verdicts = [v for v in data.get("verdicts_changed", []) if v.get("step") not in skipped_ids and v.get("step") != "(run)"]
    run_row = [v for v in data.get("verdicts_changed", []) if v.get("step") == "(run)"]
    tags = data.get("tags_changed", {}) or {}
    tag_added = [t for t in tags.get("added", []) if t != Tag.EMULATOR.value]
    tag_removed = list(tags.get("removed", []))
    return {
        "differences": {
            "shots": list(data.get("shots_past_noise", [])), "steps": verdicts,
            "tags_added": tag_added, "tags_removed": tag_removed,
        },
        "timing_not_judged": timing,
        "skipped_on_emulator": [{"step": s, "why": SKIP_WHY} for s in emu_skipped],
        "run_verdicts": run_row,
        "shots_unmatched": list(data.get("shots_unmatched", [])),
    }


def align_console_run(root: Path, hw_run: str, shot_steps: Mapping[str, str], skipped: tuple[str, ...], name: str) -> tuple[str, list[dict[str, str]]]:
    """K8 pairs shots by their order (``<key>-<n>``), so a console shot taken in a step the emulator skipped would shift every later
    pair (S4). When ``shot_steps`` (the console run's shot file to step id, from K7-3's seam) puts shots in skipped steps, copy the
    console run's results to a folder ``name`` without them and with the rest numbered again; return ``(folder to diff, dropped
    shots)``. Without such shots the console run itself is returned. Raises ``ResultsError`` or ``OSError``."""
    src = root / hw_run
    doc = read_results(src)
    gone = set(skipped)
    keep = [s for s in doc.get("shots", []) if shot_steps.get(s["path"]) not in gone]
    dropped = [{"shot": s["name"], "step": shot_steps[s["path"]], "why": SKIP_WHY} for s in doc.get("shots", []) if s not in keep]
    if not dropped:
        return hw_run, []
    counts: dict[str, int] = {}
    shots = []
    for shot in sorted(keep, key=lambda x: (x["name"].rsplit("-", 1)[0], int((m := _SHOT_FILE.fullmatch(Path(x["path"]).stem)) and m.group(1) or 0))):
        match = _SHOT_FILE.fullmatch(Path(shot["path"]).stem)
        if match:
            key = shot["name"].rsplit("-", 1)[0]
            counts[key] = counts.get(key, 0) + 1
            shot = {**shot, "name": f"{key}-{counts[key]}"}
        shots.append(shot)
    dest = root / name
    dest.mkdir(mode=0o700)
    for shot in shots:
        shutil.copyfile(src / shot["path"], dest / shot["path"])
    (dest / "results.json").write_text(json.dumps({**doc, "shots": shots}), encoding="utf-8")
    return name, dropped


def _ring_report(hardware_ring: Callable[[str], RingDump | None] | None, hw_run: str, emu: Any, plant: bool = False) -> dict[str, Any]:
    """The ring compare's part of the reply: the per-slot counts, or why there is none (never a pass without it)."""
    if isinstance(emu, str):
        return {"state": "not compared", "why": emu}
    try:
        hw = hardware_ring(hw_run) if hardware_ring is not None else None
    except (RingMismatch, ProbeDecodeError) as exc:  # N6
        return {"state": "not compared", "why": f"the console ring was not read: {str(exc)[:120]}"}
    if hw is None:
        return {"state": "not compared", "why": "the console run left no frame ring"}
    return compare_rings(hw, emu, plant=plant)


EMU_CLIP_NAME = "emu-audio.wav"
CONSOLE_CLIP_GLOB = "audio-*.wav"  # the name ``n3ds_audio_capture`` gives a clip


def _save_emulator_clip(folder: Path, clip: AudioClip) -> tuple[str, str]:
    """The emulator's clip as a WAV in its run folder (private, never through a link): ``(file name, "")``, or ``("", why)`` (N4)."""
    try:
        target = evidence_path(folder, "audio", EMU_CLIP_NAME)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)  # private, never through a link
        with os.fdopen(fd, "wb") as raw, wave.open(raw, "wb") as handle:
            handle.setnchannels(clip.channels)
            handle.setsampwidth(2)
            handle.setframerate(clip.rate)
            handle.writeframes(array_bytes(clip.samples))
    except (EvidenceRefused, OSError, wave.Error) as exc:
        return "", f"{type(exc).__name__}: {str(exc)[:80]}"
    return target.name, ""


def array_bytes(samples: Any) -> bytes:
    import array as _array  # noqa: PLC0415

    return samples.tobytes() if hasattr(samples, "tobytes") else _array.array("h", samples).tobytes()


def audio_report(root: Path, hw_run: str, emu_run: str, emu_clip: Any, audio_steps: Any = None, spans: Mapping[str, tuple[int, int]] | None = None
                 ) -> dict[str, Any]:
    """The audio compare of a console run against an emulator run (K13b): ``{"audio_state": ..., ...}``. Only matching spans are
    compared (B1): the console's clip of an ``audio`` step (``audio_steps``: step id to the clip's file, from the console run) against the
    emulator's clip cut to the frames that same step ran (``spans``). With several such steps the longest console clip is compared (N2: by
    step, never by file size alone). The compared emulator window stays in the emulator's run folder (R7). Anything missing is "not
    compared" with the reason, never a pass."""
    def skip(why: str) -> dict[str, Any]:
        return {"audio_state": f"not compared: {why}"}

    folder = root / hw_run / "audio"
    files = audio_steps if isinstance(audio_steps, Mapping) else {}
    pairs = []
    for step, name in files.items():
        path = folder / str(name)
        if step in (spans or {}) and path.parent == folder and fnmatch.fnmatch(path.name, CONSOLE_CLIP_GLOB) and path.is_file() and not path.is_symlink():
            pairs.append((path.stat().st_size, str(step), path))
    if not pairs:
        if not files:
            return skip('the console run holds no audio step clip (the recipe needs a step do = "audio" with input = "cable" or "link")')
        return skip("no audio step of the console run has a frame span on the emulator (the emulator skipped it or could not mark it)")
    if not isinstance(emu_clip, AudioClip):
        return skip("the emulator captured no audio" if emu_clip is None else str(emu_clip)[:120])
    _size, step, clip_path = max(pairs)
    around = emu_clip.window_around(*(spans or {})[step])  # B1: the step's frames and the run's audio about 60 s either side
    if around is None:
        return skip(f"the emulator's clip does not cover step {step}'s frames")
    window, lead_s = around
    try:
        try:
            samples, rate = console_audio.read_wav(clip_path, console_audio.MAX_CABLE_SECONDS)
            link = False
        except console_audio.AudioRateError:  # SW-2c (n1: only the rate refusal retries; any other cable error stays the answer): a link clip is at the tap's own rate (16,364 or 32,728 Hz), which the cable's reader refuses
            samples, rate = console_audio.read_wav(clip_path, console_audio.MAX_CABLE_SECONDS, header=True)
            link = True
        console_mono = audiocmp.to_mono(samples)
        if audiocmp.is_silent(console_mono):  # N1: nothing was heard (cable not plugged, a denied input): not a difference of the emulator
            return skip(f"the console clip of step {step} is silent")
        light_console, console_rate = audiocmp.decimate(console_mono, rate)
        light_emu, emu_rate = audiocmp.decimate(audiocmp.to_mono(window.samples, window.channels), window.rate)
        compared = audiocmp.compare_audio(light_console, console_rate, light_emu, emu_rate, origin_s=lead_s, link=link)
    except (console_audio.AudioError, audiocmp.AudioCompareError, OSError) as exc:
        return skip(f"{type(exc).__name__}: {str(exc)[:100]}")
    if compared.unmeasured:
        return skip(f"offset {compared.unmeasured} (step {step})")
    saved, why = _save_emulator_clip(root / emu_run, window)
    out = {"audio_state": "compared", "audio_text": audiocmp.describe(compared), "audio_step": step, "audio_console_clip": clip_path.name,
           "audio_emulator_clip": saved, "audio_seconds": round(compared.seconds, 1), **audiocmp.as_data(compared)}
    if why:
        out["audio_emulator_clip_note"] = f"emulator clip not saved: {why}"
        out["audio_text"] += f"; emulator clip not saved: {why}"
    return out


def _start_text(start: Mapping[str, Any] | None) -> str:
    """The reply's words on how the emulator began (empty when the recipe named no start state): a state's boot is not proof of the boot."""
    if not start:
        return ""
    if start.get("from") == "state" and start.get("state_failed"):  # the state was refused and no walk followed
        return f"; emulator state {start.get('name')} failed, no run: {start['state_failed']}"
    if start.get("from") == "state":
        return f"; emulator started from state {start.get('name')} (made {start.get('made')}), its boot not run"
    failed = f"; the state failed: {start['state_failed']}" if start.get("state_failed") else ""
    return f"; emulator walked from boot ({start.get('why')}){failed}"


def _count(differences: Mapping[str, Any]) -> int:
    return sum(len(v) for v in differences.values())


def build_emu_tools(
    *,
    runs_root: Callable[[], Path],
    seams: Seams = HIDDEN,
    harness_factory: HarnessFactory = unavailable_factory,
    directory: Callable[[], Path] = state_dir,
    environ: Mapping[str, str] | None = None,
    also_busy: Callable[[], str | None] | None = process_busy,
    clock: Callable[[], float] = time.time,
    calibrated_noise: Callable[[], float | None] = lambda: None,
    ring_where: Callable[[], RingWhere | None] | None = None,
    hardware_ring: Callable[[str], RingDump | None] | None = None,
) -> list[ToolSpec]:
    """The ``n3ds_emu_vs_hw`` spec. Everything outside this module is a seam: the recipe tools (``seams``), the emulator harness
    (``harness_factory``, told the host), the run folders' home (``runs_root``), the lock's home (``directory``)."""

    def _host() -> str:
        return emu_host(os.environ if environ is None else environ)

    async def n3ds_emu_vs_hw(session: GateSession, recipe: str, inputs: dict[str, str] | None = None,
                             emu_only: dict[str, str] | None = None, audio: bool = False) -> ToolResult:
        """Run one recipe on the console and on the headless emulator, then compare the two runs. `inputs` go to both sides;
        `emu_only` (for example a plant: a deliberate change only the emulator side has) goes to the emulator side alone.
        The reply files K8's diff under three heads: differences (shots past the noise, step verdicts, tags), timing counters
        (listed, never judged: the emulator has no real clock), and steps the emulator cannot do (skipped, never passed;
        the emulator run then ends UNPROVEN). The emulator runs on the PC worker unless EMU_HOST=mac is set. It holds the
        Mac's heavy lock for the whole tool (REFUSED mac_busy while another heavy job holds it) and is REFUSED
        emulator_unavailable where no harness is installed. Every emulator result is tagged EMULATOR.
        With audio=True the emulator keeps its audio out and the reply adds audio_offset_ms (positive: the console's sound is
        later; a console clip that starts late reads negative), audio_corr, audio_drift_ppm (not measured under 120 s; it mixes the console's DAC, the Mac's audio input and the
        emulator's clocks, so it is timing, not judged on the emulator) and audio_level_diff_db (console minus emulator). The
        console clip is the recipe's own audio step (input cable, up to 300 s); a coefficient under 0.5 is "audio differs".
        A recipe that names a start state (header emu_start) has its emulator half started from that saved state when a fresh one
        exists for this build: the app's boot is then not run, so such a run is not proof of the boot (argv, the seed-flag sample,
        the first SD writes, the boot's crashes and hangs, anything before the save frame), and its frame counts are from the state, never
        timing. `emu_only={"emu_start": "walk"}` replays the state's own recipe from boot instead (use it to prove a start-up change).
        A state the emulator refuses is walked once in the same call, when the time left covers a whole job; the reply says which start was used
        (emulator_start)."""
        if not isinstance(audio, bool):
            return refused(Reason.BAD_ARGUMENT, "audio is true or false")
        if not isinstance(recipe, str) or not recipe or len(recipe) > MAX_TEXT:
            return refused(Reason.BAD_ARGUMENT, "recipe is the recipe's name")
        both = _clean_map(inputs, "inputs")
        emu = _clean_map(emu_only, "emu_only")
        for got in (both, emu):
            if isinstance(got, str):
                return refused(Reason.BAD_ARGUMENT, got)
        assert isinstance(both, dict) and isinstance(emu, dict)  # noqa: S101 - narrowed above
        try:
            host = _host()
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        try:
            other = await anyio.to_thread.run_sync(also_busy) if also_busy is not None else None  # S1: ps off the event loop
            with heavy_lock(directory(), "n3ds_emu_vs_hw", also_busy=lambda: other):
                return await _both(session, recipe, both, emu, host, audio)
        except Refused as exc:
            return refused(exc.reason, exc.text)

    async def _both(session: GateSession, recipe: str, both: dict[str, str], emu: dict[str, str], host: str, audio: bool) -> ToolResult:
        planned = seams.resolve(recipe, both)
        if isinstance(planned, ToolResult):
            return planned
        if planned.recipe.max_run_s > RECIPE_RUN_MAX_S:  # S3: the tool's deadline holds two runs of at most RECIPE_RUN_MAX_S
            return refused(Reason.BAD_ARGUMENT, f"the recipe's max_run_s {planned.recipe.max_run_s:g} is over the {RECIPE_RUN_MAX_S:g} s this tool can run twice")
        # The emulator half is checked first: a missing harness is known before the console is touched.
        args = {**both, **emu, **({"audio": "1"} if audio else {})}
        try:
            probe = await anyio.to_thread.run_sync(harness_factory, host, recipe, args)  # a real boot takes minutes: not on the event loop
        except EmulatorUnavailable as exc:
            return refused(exc.reason, str(exc))
        used: list[Harness] = [probe]
        try:  # B1: from here to the end, whatever instance is left is closed
            hardware = await seams.hardware(session, recipe, both)
            if hardware.cls is not ResultClass.OK:
                return hardware  # REFUSED, FAILED or UNKNOWN as it came (an UNKNOWN keeps its latch)
            return await _emulator_half(planned, hardware, host, recipe, args, used, audio, session.time_left_s if session is not None else None)
        finally:
            with anyio.CancelScope(shield=True):
                for left in used:  # the instance was never launched by the recipe, or the console half did not end OK
                    await anyio.to_thread.run_sync(left.close)

    async def _emulator_half(planned: Plan, hardware: ToolResult, host: str, recipe: str, args: dict[str, str], used: list[Harness],
                             audio: bool = False, time_left: Callable[[], float] | None = None) -> ToolResult:
        hw_run = str(hardware.data.get("run", ""))
        root = runs_root()
        stamp = int(clock() * 1000)
        name = f"emu-{stamp}"

        def open_harness() -> Harness:
            return used.pop() if used else harness_factory(host, recipe, args)

        emu_ring: list[Any] = []  # the emulator's ring or the text of why it was not read, filled before the instance closes

        def read_ring(harness: Harness | None) -> None:
            emu_ring.clear()  # the batch runner calls this in both of its passes: the last call is the answer
            where = ring_where() if ring_where is not None else None
            if where is None or hardware_ring is None:
                emu_ring.append("no ring locator is bound for this build")
            elif harness is None:
                emu_ring.append("the recipe closed the emulator before the ring could be read")
            else:
                try:
                    emu_ring.append(read_emulator_ring(harness.read_memory, where))
                except Exception as exc:  # noqa: BLE001 - any read error is "not read" (S2): the library's errors are not RuntimeErrors
                    emu_ring.append(f"the emulator's ring was not read: {type(exc).__name__}: {str(exc)[:120]}")

        emu_audio: list[Any] = []  # the emulator's clip or the text of why there is none, filled before the instance closes

        def read_audio(harness: Harness | None) -> None:
            emu_audio.clear()  # as the ring: the last call (the batch's second pass) is the answer
            clip = getattr(harness, "audio_clip", None)
            if harness is None:
                emu_audio.append("the recipe closed the emulator before its audio could be read")
            elif not callable(clip):
                emu_audio.append("this emulator harness cannot capture audio")
            else:
                try:
                    emu_audio.append(clip())
                except Exception as exc:  # noqa: BLE001 - any error is "not read": the library's errors are not RuntimeErrors
                    emu_audio.append(f"the emulator's audio was not read: {type(exc).__name__}: {str(exc)[:120]}")

        def before_close(harness: Harness | None) -> None:
            read_ring(harness)
            if audio:
                read_audio(harness)

        job = used[0] if used and isinstance(used[0], BatchHarness) else None  # the factory's PC job: two passes and one wrapper call
        if job is not None:
            where = ring_where() if ring_where is not None else None
            def walk(_why: str) -> Harness:  # S1: one more job, from boot, with the state's own recipe as its lead-in
                return harness_factory(host, recipe, {**args, "emu_start": "walk"})

            result = await run_emulator_batch(planned, root / name, open_harness, run_id=name, max_run_s=float(planned.recipe.max_run_s),
                                              before_close=before_close, prefetch=ring_prefetch(where) if where is not None else (), audio=audio,
                                              time_left=time_left, retry=walk)
        else:
            result = await run_emulator(planned, root / name, open_harness, run_id=name, max_run_s=float(planned.recipe.max_run_s),
                                        before_close=before_close, audio=audio)
        shot_steps = hardware.data.get("shot_steps")
        shown_run, dropped_shots = hw_run, []
        align = f"align-{stamp}"
        if isinstance(shot_steps, Mapping) and result.skipped:
            try:
                shown_run, dropped_shots = await anyio.to_thread.run_sync(align_console_run, root, hw_run, shot_steps, result.skipped, align)
            except (ResultsError, OSError, KeyError, TypeError) as exc:
                return failed(Reason.INTERNAL, f"the console run's shots could not be lined up: {str(exc)[:100]}")
        try:
            diff = await anyio.to_thread.run_sync(diff_runs, root, shown_run, name, 10.0, None, calibrated_noise())
        finally:
            if shown_run == align:
                shutil.rmtree(root / align, ignore_errors=True)
        if diff.cls is not ResultClass.OK:
            return diff
        sorted_ = sort_diff(diff.data, result.skipped)
        sorted_["skipped_on_emulator"] += [{"step": d["step"], "shot": d["shot"], "why": d["why"]} for d in dropped_shots]
        plant = args.get("plant", "").strip() == "1"
        ring = _ring_report(hardware_ring, hw_run, emu_ring[0] if emu_ring else "the emulator run did not reach its end", plant)
        if plant and ring_where is not None and hardware_ring is not None:  # S4 + S5: the plant is proven by its constant slot 0 delta
            if not ring.get("plant_frames_seen"):
                return refused(Reason.EMULATOR_UNAVAILABLE, "the plant was not seen: no ring frame differs in slot 0 by the plant's constant")
            if next((s for s in ring["slots"] if s["slot"] == 0), {}).get("frames_differing"):
                return failed(Reason.INTERNAL, "slot 0 differs on frames other than by the plant's constant: a real held-input mismatch", ring_compare=ring)
        if ring.get("state") == "compared":
            sorted_["differences"]["ring"] = ring_differences(ring)
        audio_part: dict[str, Any] = {}
        if audio:
            audio_part = await anyio.to_thread.run_sync(audio_report, root, hw_run, name, emu_audio[0] if emu_audio else "the emulator run did not reach its end",
                                                       hardware.data.get("audio_steps"), result.audio_spans)
            if audio_part.get("audio_differs"):
                sorted_["differences"]["audio"] = [{"audio_corr": audio_part["audio_corr"], "weak_windows_s": audio_part.get("audio_weak_windows_s", "")}]
            if audio_part.get("audio_drift_ppm") is not None:  # R9: a drift is timing, not judged on the emulator
                sorted_["timing_not_judged"].append({"counter": "audio_drift_ppm", "value": audio_part["audio_drift_ppm"], "note": TIMING_NOTE})
        found = _count(sorted_["differences"])
        text = (
            f"{found} difference(s) between the console run {hw_run} and the emulator run {name}; "
            f"{len(sorted_['timing_not_judged'])} counter(s) not judged on the emulator; "
            f"{len(result.skipped)} step(s) skipped on the emulator (the emulator run is {result.verdict}); ring compare {ring['state']}"
        ) + (f"; {audio_part.get('audio_text') or audio_part['audio_state']}" if audio else "") + _start_text(result.start)
        extra = {} if result.start is None else {"emulator_start": dict(result.start)}
        return ok(text, hardware_run=hw_run, emulator_run=name, host=host, emulator_verdict=result.verdict, emulator_reason=result.reason,
                  emulator_host=(result.host or (job.ran_host if job is not None and job.ran_host else host)), tag=EMULATOR_TAG, ring_compare=ring,
                  **extra, **audio_part, **sorted_)

    return [ToolSpec("n3ds_emu_vs_hw", n3ds_emu_vs_hw, Kind.CONSOLE, n3ds_emu_vs_hw.__doc__ or "", ToolBudget(2 * RECIPE_RUN_MAX_S + 120.0, 0.0),  # two runs; lease 0: the console half checks its own lease at each step (K7-3)
                     read_only=False,
                     reasons=frozenset({Reason.EMULATOR_UNAVAILABLE, Reason.MAC_BUSY, Reason.RECIPE_HIDDEN, Reason.BAD_ARGUMENT, Reason.INTERNAL}) | START_REASONS | NEXT_REASONS | END_REASONS)]  # the console half is a recipe run (K7-3)


__all__ = ["HIDDEN", "Seams", "build_emu_tools", "process_busy", "sort_diff"]
