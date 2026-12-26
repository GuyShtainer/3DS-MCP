"""The emulator back end of the recipe runner (KIT-PLAN section 2.K13, KIT-PORT-AMENDMENT A4).

A second back end with the same step interface as the console's: the ``Runner`` takes an ``Executor`` (a call of a planned
step in, a ``StepOutcome`` out), and ``EmuExecutor`` answers the same tool calls by driving a headless emulator harness.
It uses libazahar-py's public API only (buttons, touch, shots, memory reads; see ``LazpyHarness``), and the tests pass a fake
``Harness``: nothing here starts an emulator by itself.

* A step the emulator cannot do (a catch, the kit, the link's files, the probe, a human question) is **skipped: not on the
  emulator**, never PASS: ``skip_unsupported`` marks it on the plan, and the run ends UNPROVEN while any main step is skipped.
* Every result carries the tag ``EMULATOR`` (the run's ``results.json`` too: the runner is started with ``emulator=True``).
* ``EMU_HOST`` picks where the emulator runs: unset or ``auto`` means the PC worker; the Mac only when ``EMU_HOST=mac`` is set
  by hand (KIT-PLAN S11). The harness factory is told the host; this module never decides to run on the Mac by itself.
* Timing is not judged on the emulator (R9): ``results.json`` of an emulator run carries no timing counters, and the tool that
  compares the two sides files any timing difference under "timing, not judged on the emulator".
"""

from __future__ import annotations

import array
import dataclasses
import re
import types
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import anyio
import anyio.to_thread

from threeds_mcp.recipes.plan import NET_LOCAL, NET_TOOL, Plan, PlannedCall, PlannedStep
from threeds_mcp.recipes.runner import Runner, StepRecord, TaintWatch, start_run
from threeds_mcp.recipes.steps import INPUT_STEPS
from threeds_mcp.run.evidence import write_evidence
from threeds_mcp.run.results import ResultsContext
from threeds_mcp.server.gate import StepOutcome, StepTag
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused

EMU_HOST_ENV = "EMU_HOST"
HOST_PC = "pc"
HOST_MAC = "mac"
EMULATOR_TAG = "EMULATOR"
ROUTE = "emulator"  # results.json's ``route`` (run/claims.py: never a hardware route)
SKIP_WHY = "not on the emulator"
FPS = 60  # guest frames per second
DEFAULT_HOLD_MS = 100
SETTLE_FRAMES = 2  # frames run after an input so the screen shows its effect
MAX_QUIET_S = 600  # a quiet window longer than this is refused (it would run 36000 frames)

# The step kinds this back end runs. Everything else is skipped. ``sleep`` has no tool call in the plan: ``skip_unsupported`` gives
# it one (``emu_sleep``, guest frames). ``context`` is skipped: on the console it verifies the app runs, and the emulator would
# only note a name and report OK for a check it never made (B4). ``home`` is left out on purpose (no HOME button on the harness).
SUPPORTED_DO = frozenset({"launch", "close", "press", "sequence", "touch", "swipe", "screenshot", "sleep", "audio", "net_fixture", "expect_net"})
SLEEP_TOOL = "emu_sleep"
# B5: the steps that run guest time. The app may send requests in any of them, so a check is late only after the last one.
GUEST_TIME_STEPS = INPUT_STEPS | {"launch", "sleep", "audio"}
AUDIO_TOOL = "emu_audio"  # K13b ruling 2: an ``audio`` step with input "cable" runs ``seconds`` x 60 frames with the audio kept
AUDIO_MARGIN_S = 60.0  # B1: the emulator keeps about this much audio each side of an audio step (the console's clip starts later than the step)
EMU_CLIP_MAX_S = 600.0  # S2: a run's audio past this is not kept (the cable capture is 300 s; the rest is boot and slack)
PAD_BUTTONS = frozenset({"A", "B", "X", "Y", "L", "R", "ZL", "ZR", "START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT"})
_PLAIN_KEY = re.compile(r"[a-z][a-z0-9_]{0,19}")


@dataclass(frozen=True)
class NetRun:
    """B5: the stub that ran inside the emulator job. ``counters`` are its final ones; None with an empty ``why`` is the recording
    pass (the job has not run yet), and a ``why`` says the job's files cannot be judged."""

    counters: Mapping[str, Any] | None = None
    why: str = ""


def _net_skip(item: PlannedStep, late: bool, net: NetRun | None) -> str:
    """Why a net step is not run here, or "". The stub's counters are read once, after the job: only a check of the whole run
    (``since`` "start") placed after the last step that runs guest time can be judged on them, and nothing can switch a phase while the job runs."""
    if net is None:
        return SKIP_WHY
    if item.step.do == "net_fixture":
        return "" if "script" in item.step.params else SKIP_WHY
    if not late or item.step.params.get("since", "start") != "start":
        return SKIP_WHY
    return f"the stub's result {net.why}" if net.why else ""


def judge_net(check: Mapping[str, Any], counters: Mapping[str, Any]) -> ToolResult:
    """``n3ds_net_fixture``'s check of one ``expect_net`` step (netfix/tools.py, ``since`` "start") on the job's final counters."""
    service, routes = check.get("service"), counters["routes"]
    keys = [key for key in routes if key.startswith(f"{service}/")]
    item = check.get("route", check.get("exchange"))
    if not keys or (item is not None and f"{service}/{item}" not in keys):
        return refused(Reason.BAD_ARGUMENT, "the script has no such service, route or exchange")
    keys = keys if item is None else [f"{service}/{item}"]
    counts = {name: sum(routes[key][name] for key in keys) for name in ("requests", "faults_served")}
    counts.update(unexpected=counters["unexpected"], rejected=counters["rejected"])
    wanted = {"requests": check.get("count", {"op": "ge", "value": 1})}
    if "faults_served" in check:
        wanted["faults_served"] = check["faults_served"]
    misses = []
    for name, want in wanted.items():
        got, op, value = counts[name], want["op"], want["value"]
        if not (got == value if op == "eq" else got >= value if op == "ge" else got <= value):
            misses.append(f"{name} is {got}, wanted {op} {value}")
    if counts["unexpected"] and not check.get("unexpected_ok", False):
        misses.append(f"{counts['unexpected']} request(s) were off the script")
    if misses:
        return failed(Reason.NET_CHECK_FAILED, f"{EMULATOR_TAG}: {'; '.join(misses)}", **counts)
    return _tagged("the check is met", **counts)


class HarnessError(RuntimeError):
    """A libazahar-py error after the instance started, as a RuntimeError (the library's errors derive from Exception alone)."""


class EmulatorUnavailable(RuntimeError):
    """The harness is not installed, or the host it was asked for cannot run it. The tool answers REFUSED ``emulator_unavailable``
    (or the ``reason`` given: a recipe that cannot be resolved for the seed is ``bad_argument``)."""

    def __init__(self, message: str = "", reason: Reason = Reason.EMULATOR_UNAVAILABLE) -> None:
        super().__init__(message)
        self.reason = reason


def emu_host(env: Mapping[str, str]) -> str:
    """Where the emulator runs: ``pc`` for an unset value, ``auto`` and ``pc``, ``mac`` only when ``EMU_HOST=mac`` is set by hand.
    ``pcn`` is the toolkit's native-route name (``tools/pc/lazpy-py``) and also means the PC. Raises ``ValueError`` for any other value
    (a typo never means the Mac)."""
    value = (env.get(EMU_HOST_ENV) or "auto").strip().lower()
    if value in ("auto", "pc", "pcn"):
        return HOST_PC
    if value == HOST_MAC:
        return HOST_MAC
    raise ValueError(f"{EMU_HOST_ENV} is auto, pc or mac, not {value[:20]!r}")


# ---------------------------------------------------------------------------------------------------- the harness
class Harness(Protocol):
    """What the back end needs from a headless emulator instance. ``LazpyHarness`` implements it over libazahar-py's public
    API; a test passes a fake. Every call is blocking (the executor runs it in a worker thread)."""

    def advance(self, frames: int) -> None:
        """Run ``frames`` guest frames with the input as it stands."""

    def hold(self, buttons: Sequence[str], frames: int) -> None:
        """Hold the pad buttons named (a subset of ``PAD_BUTTONS``) for ``frames`` frames, then release them."""

    def touch(self, points: Sequence[tuple[int, int]], frames_each: int) -> None:
        """Touch each point in turn for ``frames_each`` frames, then lift."""

    def screens(self) -> Mapping[str, bytes]:
        """The current screens as PNG bytes, keyed ``top`` and ``bottom``."""

    def read_memory(self, address: int, length: int) -> bytes:
        """Guest memory of the running app (our core only; the ring compare reads ``mcpprobe_frame_ring`` this way)."""

    def close(self) -> None:
        """End the instance."""

    # Optional, K13b: ``audio_clip() -> AudioClip | None`` is the whole run's audio out when the harness was asked to capture it
    # (``args["audio"] == "1"``); a harness without it, or one that captured nothing, gives no audio compare. ``position() -> int``
    # is the number of guest frames run so far (the span of an ``audio`` step is read from it).


@dataclass(frozen=True)
class AudioClip:
    """The emulator's audio out for a whole run: 16-bit samples, interleaved by channel, at ``rate`` Hz (K13b)."""

    samples: Sequence[int]
    channels: int
    rate: int
    frames: int = 0  # guest frames the run took (0 = not known): the clip's samples per frame is ``len / channels / frames``

    def window(self, start_frame: int, end_frame: int) -> AudioClip | None:
        """The part of the clip that the guest frames ``start_frame`` to ``end_frame`` made (B1), cut by the clip's own samples per
        frame, not by 60 fps; None when the frames of the run are not known or the span is empty."""
        if self.frames <= 0 or end_frame <= start_frame or end_frame > self.frames + 1:  # a span past the run's frames is not covered
            return None
        per_frame = len(self.samples) / self.channels / self.frames
        first = max(0, round(start_frame * per_frame)) * self.channels
        last = min(len(self.samples), round(end_frame * per_frame) * self.channels)
        if last - first < self.channels:
            return None
        return AudioClip(self.samples[first:last], self.channels, self.rate, end_frame - start_frame)


    def window_around(self, start_frame: int, end_frame: int, margin_s: float = AUDIO_MARGIN_S) -> tuple[AudioClip, float] | None:
        """B1: ``(clip, lead_s)``: the step's frames with up to ``margin_s`` of the run's audio either side (as far as the run has any), and
        the seconds of that clip before the step starts. None when the step's own span is not covered (see ``window``)."""
        if self.window(start_frame, end_frame) is None:
            return None
        margin = round(margin_s * FPS)
        first, last = max(0, start_frame - margin), min(self.frames, end_frame + margin)
        wide = self.window(first, last)
        if wide is None:
            return None
        per_frame = len(self.samples) / self.channels / self.frames
        return wide, (start_frame - first) * per_frame / self.rate


class ClipTooLong(ValueError):
    """The emulator's audio is longer than ``EMU_CLIP_MAX_S`` (S2): it is not kept, and the audio compare says so."""


def _chunk_bytes(chunk: Any) -> bytes:
    """Little-endian 16-bit bytes of one ``run(..., audio=True)`` chunk: a numpy array or an ``array('h')``."""
    return bytes(chunk.tobytes())


HarnessFactory = Callable[[str, str, Mapping[str, str]], Harness]
"""``(host, recipe name, args)`` to a started harness; raises ``EmulatorUnavailable``. ``args`` are the emulator-side recipe
arguments (``emu_only``, for example ``plant``) the app is started with."""


class LazpyHarness:
    """``Harness`` over libazahar-py's public API: ``Emulator``, ``Buttons``, ``Touch``, ``run`` and ``shot``, ``memory.read``.
    The package is imported when the object is made, never at import of this module."""

    def __init__(self, app: Path, workdir: Path, *, sd_seed: Path | None = None, audio: bool = False, lead_frames: int = 0,
                 lead_inputs: Sequence[Sequence[Any]] = (), start_info: Mapping[str, Any] | None = None) -> None:
        self.start_info = None if start_info is None else dict(start_info)  # EMU-STATES: how this run began (a walk, on the Mac)
        self._audio_on = audio
        self._audio_bytes = bytearray()
        self._audio_rate = 0
        self._audio_over = False
        self._frames = 0
        try:
            import libazahar  # noqa: PLC0415 - optional dependency: its absence is REFUSED emulator_unavailable
        except ImportError as exc:
            raise EmulatorUnavailable("libazahar-py is not installed in this Python") from exc
        self._lib = libazahar
        self._workdir = Path(workdir)
        try:
            self._emu = libazahar.Emulator(app, workdir, sd_seed=sd_seed)
        except libazahar.LibAzaharError as exc:
            raise EmulatorUnavailable(f"the emulator did not start: {str(exc)[:120]}") from exc
        if lead_frames:  # EMU-STATES: the named state's own recipe (its inputs at their frames), before anything the plan does
            self._run(int(lead_frames), inputs=self._lead(lead_inputs))

    def _lead(self, rows: Sequence[Sequence[Any]]) -> list[tuple[int, Any]]:
        out: list[tuple[int, Any]] = []
        for row in rows:
            kind = row[1]
            if kind == "b":
                out.append((int(row[0]), self._mask(row[2])))
            elif kind == "t":
                out.append((int(row[0]), self._lib.Touch(int(row[2]), int(row[3]))))
            else:
                out.append((int(row[0]), self._lib.Touch.up))
        return out

    def _guard(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        try:
            return fn(*args, **kw)
        except self._lib.LibAzaharError as exc:
            raise HarnessError(f"{type(exc).__name__}: {str(exc)[:100]}") from exc

    def _run(self, frames: int, **kw: Any) -> None:
        """Every ``run`` of this harness: with ``audio=True`` the batch's audio is kept, in order, for ``audio_clip``."""
        self._frames += int(frames)
        if not self._audio_on:
            self._guard(self._emu.run, frames, **kw)
            return
        result = self._guard(self._emu.run, frames, audio=True, **kw)
        chunk = getattr(result, "audio", None)
        if chunk is not None and len(chunk) and not self._audio_over:
            self._audio_bytes += _chunk_bytes(chunk)
            self._audio_rate = int(getattr(result, "audio_rate", 0) or self._audio_rate)
            if len(self._audio_bytes) > EMU_CLIP_MAX_S * max(self._audio_rate, 1) * 4:  # S2: stop keeping a clip nobody can compare
                self._audio_over = True
                self._audio_bytes = bytearray()

    def position(self) -> int:
        """Guest frames run so far."""
        return self._frames

    def audio_status(self) -> str:
        """"" when the run's audio is being kept, else why not (New 1)."""
        if self._audio_over:
            return f"the emulator's audio is longer than {EMU_CLIP_MAX_S:g} s: it is not kept"
        if not self._audio_on:
            return "the run was not asked to keep audio (audio=true)"
        return "" if self._audio_bytes else "the emulator produced no audio"

    def audio_clip(self) -> AudioClip | None:
        """The audio of every frame run so far (stereo), or None when it was not asked for or nothing came out."""
        if self._audio_over:
            raise ClipTooLong(f"the emulator's audio is longer than {EMU_CLIP_MAX_S:g} s: it is not kept")
        if not self._audio_on or not self._audio_bytes or self._audio_rate <= 0:
            return None
        samples = array.array("h")
        samples.frombytes(bytes(self._audio_bytes[: len(self._audio_bytes) // 4 * 4]))
        return AudioClip(samples, 2, self._audio_rate, self._frames)

    def advance(self, frames: int) -> None:
        self._run(frames)

    def _mask(self, buttons: Sequence[str]) -> Any:
        mask = self._lib.Buttons(0)
        for name in buttons:
            mask |= self._lib.Buttons[name]
        return mask

    def hold(self, buttons: Sequence[str], frames: int) -> None:
        mask = self._mask(buttons)
        self._run(frames + SETTLE_FRAMES, inputs=[(1, mask), (1 + frames, self._lib.Buttons(0))])

    def touch(self, points: Sequence[tuple[int, int]], frames_each: int) -> None:
        inputs: list[tuple[int, Any]] = [(1 + i * frames_each, self._lib.Touch(x, y)) for i, (x, y) in enumerate(points)]
        end = 1 + len(points) * frames_each
        inputs.append((end, self._lib.Touch.up))
        self._run(len(points) * frames_each + SETTLE_FRAMES, inputs=inputs)

    def screens(self) -> Mapping[str, bytes]:
        prefix = self._workdir / "shots" / "backend"
        top, bottom = self._guard(self._emu.shot, prefix)
        return {"top": Path(top).read_bytes(), "bottom": Path(bottom).read_bytes()}

    def read_memory(self, address: int, length: int) -> bytes:
        return bytes(self._guard(self._emu.memory.read, address, length))

    def close(self) -> None:
        self._guard(self._emu.close)


def unavailable_factory(host: str, recipe: str, args: Mapping[str, str]) -> Harness:  # noqa: ARG001
    """The factory wired until a real one is bound: nothing starts, the tool says why (REFUSED ``emulator_unavailable``)."""
    raise EmulatorUnavailable(f"no emulator harness is bound for the {host} host in this server")


# ---------------------------------------------------------------------------------------------------- the plan
def skip_unsupported(plan: Plan, audio: bool = True, net: NetRun | None = None) -> tuple[Plan, tuple[str, ...]]:
    """The plan with every step the emulator cannot do marked ``skipped`` (no call is made), and the ids of those steps.
    A ``launch`` that asks for a catch is skipped too: nothing on the emulator is a catch. With ``audio`` False (the tool was not asked for
    audio) an ``audio`` step runs as a plain sleep of the same frames, so the later steps stay in lockstep, and is listed as skipped.
    ``net`` is the job's stub (None: this back end has none, so every net step is skipped)."""
    skipped: list[str] = []
    steps = []
    last_run = max((i for i, item in enumerate(plan.steps) if item.step.do in GUEST_TIME_STEPS), default=-1)
    for index, item in enumerate(plan.steps):
        do = item.step.do
        if do in ("net_fixture", "expect_net") and not item.skipped and (why := _net_skip(item, index > last_run, net)):
            skipped.append(item.step.id)
            steps.append(dataclasses.replace(item, calls=(), skipped=why))
            continue
        wants_catch = do == "launch" and any(bool(c.args.get("catch")) for c in item.calls)
        room = do == "audio" and item.step.params.get("input", "cable") not in ("cable", "link")  # no room on the emulator; the link is the cable there (SW-2c)
        if item.skipped or (do in SUPPORTED_DO and not wants_catch and not room):
            if do == "sleep" and not item.calls and not item.skipped:  # N2: the emulator's app runs on during a sleep, as the console's does
                item = dataclasses.replace(item, calls=(PlannedCall(SLEEP_TOOL, {"seconds": float(item.step.params["seconds"])}, 0.0),))
            if do == "audio" and not item.skipped and not audio:  # not asked for audio: the same frames as a sleep, listed as skipped (the run ends UNPROVEN)
                item = dataclasses.replace(item, calls=(PlannedCall(SLEEP_TOOL, {"seconds": float(item.step.params["seconds"])}, 0.0),))
                skipped.append(item.step.id)
            elif do == "audio" and not item.skipped:  # ruling 2: the frames run with the audio kept; the span is the clip that is compared
                item = dataclasses.replace(item, calls=(PlannedCall(AUDIO_TOOL, {"seconds": float(item.step.params["seconds"]), "step": item.step.id}, 0.0),))
            steps.append(item)
            continue
        skipped.append(item.step.id)
        steps.append(dataclasses.replace(item, calls=(), skipped=SKIP_WHY))
    return dataclasses.replace(plan, steps=tuple(steps)), tuple(skipped)


# ---------------------------------------------------------------------------------------------------- the executor
def _frames(ms: float) -> int:
    return max(1, round(ms * FPS / 1000.0))


def _window_numbers(harness: Harness, start: int, end: int) -> dict[str, Any]:
    """``analyse`` of the emulator's own audio over frames ``start`` to ``end`` (mono), as reply keys; {} when the harness has no audio
    yet (the batch's first pass) or the window is empty."""
    from threeds_mcp.recipes import audiocmp  # noqa: PLC0415
    from threeds_mcp.screens import audio as console_audio  # noqa: PLC0415

    clip_of = getattr(harness, "audio_clip", None)
    try:
        clip = clip_of() if callable(clip_of) else None
        window = clip.window(start, end) if isinstance(clip, AudioClip) else None
        if window is None:
            return {}
        light, rate = audiocmp.decimate(audiocmp.to_mono(window.samples, window.channels), window.rate)  # New 2: 16 kHz, not 32 kHz, into analyse
        found = console_audio.analyse(array.array("h", (int(v) for v in light)), round(rate))
    except (ClipTooLong, HarnessError, console_audio.AudioError, audiocmp.AudioCompareError, ValueError):
        return {}
    return {"window_seconds": round(found.seconds, 2), "peak_dbfs": round(found.peak_db, 1), "rms_dbfs": round(found.rms_db, 1),
            "silent": found.silent, "frequency_hz": found.frequency_hz}


def _tagged(text: str, **data: Any) -> ToolResult:
    return ok(f"{EMULATOR_TAG}: {text}", tag=EMULATOR_TAG, **data)


class EmuExecutor:
    """The runner's ``Executor`` for the emulator. ``open_harness`` starts the instance at the first ``n3ds_launch`` call and is
    never called again until a ``n3ds_kill`` has closed it. Shots are written into ``folder`` as
    ``shot-emu-<n>_<top|bottom>.png``, the names ``run/results.py`` lines up between two runs."""

    def __init__(self, open_harness: Callable[[], Harness], folder: Path, net: NetRun | None = None) -> None:
        self._open = open_harness
        self._net = net
        self._folder = Path(folder)
        self._harness: Harness | None = None
        self._calls = 0
        self._shots = 0
        self.tools_called: list[str] = []
        self.audio_spans: dict[str, tuple[int, int]] = {}  # step id to the guest frames its audio window ran
        self.start_info: Mapping[str, Any] | None = None  # EMU-STATES: how the launched harness began (set at the launch)
        self._table: dict[str, Callable[[Mapping[str, Any]], Awaitable[ToolResult]]] = {
            "n3ds_launch": self._launch, "n3ds_kill": self._kill, "n3ds_press": self._press, "n3ds_sequence": self._sequence,
            "n3ds_touch": self._touch, "n3ds_swipe": self._swipe, SLEEP_TOOL: self._sleep, AUDIO_TOOL: self._audio,
            "n3ds_screenshot": self._screenshot, "n3ds_quiet": self._quiet, NET_TOOL: self._net_fixture, "n3ds_put": self._net_address,
        }

    async def __call__(self, parent: Any, call: PlannedCall, tag: StepTag) -> StepOutcome:  # noqa: ARG002
        self._calls += 1
        self.tools_called.append(call.tool)
        handler = self._table.get(call.tool)
        if handler is None:
            res: ToolResult = refused(Reason.INTERNAL, f"{call.tool} is {SKIP_WHY}")
        else:
            try:
                res = await handler(call.args)
            except EmulatorUnavailable as exc:
                res = refused(Reason.EMULATOR_UNAVAILABLE, str(exc))
            except (OSError, RuntimeError, ValueError) as exc:  # the harness failed after the run began: the state is known (nothing real was sent)
                res = failed(Reason.INTERNAL, f"{EMULATOR_TAG}: the harness failed: {type(exc).__name__}: {str(exc)[:100]}")
        return StepOutcome(res, f"emu-{self._calls}", False, False)

    def close(self) -> None:
        """Close the instance if it is open (the tool calls this in its ``finally``)."""
        harness, self._harness = self._harness, None
        if harness is not None:
            harness.close()

    @property
    def harness(self) -> Harness | None:
        return self._harness

    def _need(self) -> Harness:
        if self._harness is None:
            raise EmulatorUnavailable("the app was not launched on the emulator")
        return self._harness

    async def _run(self, fn: Callable[..., Any], *args: Any) -> Any:
        return await anyio.to_thread.run_sync(lambda: fn(*args))

    # ---- one handler per tool -------------------------------------------------------------------------------
    async def _net_fixture(self, args: Mapping[str, Any]) -> ToolResult:
        if args.get("action") == "start":
            return _tagged("the stub runs inside the emulator job")
        if args.get("action") != "check" or self._net is None:
            return refused(Reason.INTERNAL, f"this fixture action is {SKIP_WHY}")
        if self._net.counters is None:  # the recording pass: the job has not run, the replay judges
            return _tagged("the check is judged after the job")
        return judge_net(args["check"], self._net.counters)

    async def _net_address(self, args: Mapping[str, Any]) -> ToolResult:
        """The one ``n3ds_put`` this back end answers: the fixture step's address file, which the job's boot script writes."""
        if Path(str(args.get("local", ""))).parts[-2:] != Path(NET_LOCAL).parts:
            return refused(Reason.INTERNAL, f"a file copy is {SKIP_WHY}")
        return _tagged("the job writes the address file")

    async def _launch(self, args: Mapping[str, Any]) -> ToolResult:
        if args.get("catch"):
            return refused(Reason.INTERNAL, f"a catch is {SKIP_WHY}")
        if self._harness is None:
            self._harness = await self._run(self._open)
            start = getattr(self._harness, "start_info", None)
            self.start_info = dict(start) if isinstance(start, Mapping) else None
            if self.start_info is not None and self.start_info.get("from") == "state":
                return _tagged(f"loaded state {self.start_info['name']} on the emulator (its boot was not run)", launched=True)
        return _tagged("launched on the emulator", launched=True)

    async def _kill(self, args: Mapping[str, Any]) -> ToolResult:  # noqa: ARG002
        had = self._harness is not None
        await self._run(self.close)
        return _tagged("the emulator instance closed", killed=had)

    async def _press(self, args: Mapping[str, Any]) -> ToolResult:
        names = list(args.get("buttons", []))
        bad = [n for n in names if n not in PAD_BUTTONS]
        if bad:
            return refused(Reason.BAD_ARGUMENT, f"{bad[0]} is {SKIP_WHY} (only the pad buttons are driven)")
        hold = args.get("hold_ms")
        frames = _frames(DEFAULT_HOLD_MS if hold is None else hold)
        await self._run(self._need().hold, names, frames)
        return _tagged(f"pressed {'+'.join(names)} for {frames} frames", frames=frames)

    async def _sequence(self, args: Mapping[str, Any]) -> ToolResult:
        total = 0
        harness = self._need()
        for step in args.get("steps", []):
            names = list(step.get("buttons", []))
            if "touch" in step or "cpad" in step or "cstick" in step or any(n not in PAD_BUTTONS for n in names):
                return refused(Reason.BAD_ARGUMENT, f"a sequence step with touch or sticks is {SKIP_WHY}")
            frames = _frames(step["ms"])
            await self._run(harness.hold, names, frames)
            total += frames
        return _tagged(f"played {len(args.get('steps', []))} sequence steps", frames=total)

    async def _touch(self, args: Mapping[str, Any]) -> ToolResult:
        hold = args.get("hold_ms")
        frames = _frames(DEFAULT_HOLD_MS if hold is None else hold)
        await self._run(self._need().touch, [(int(args["x"]), int(args["y"]))], frames)
        return _tagged(f"touched ({args['x']}, {args['y']}) for {frames} frames", frames=frames)

    async def _swipe(self, args: Mapping[str, Any]) -> ToolResult:
        frames = _frames(args["ms"])
        n = max(2, min(frames, 30))
        x0, y0, x1, y1 = (int(args[k]) for k in ("x0", "y0", "x1", "y1"))
        points = [(round(x0 + (x1 - x0) * i / (n - 1)), round(y0 + (y1 - y0) * i / (n - 1))) for i in range(n)]
        await self._run(self._need().touch, points, max(1, frames // n))
        return _tagged(f"swiped over {n} points", frames=frames)

    async def _sleep(self, args: Mapping[str, Any]) -> ToolResult:
        frames = max(1, round(float(args["seconds"]) * FPS))
        await self._run(self._need().advance, frames)
        return _tagged(f"ran {frames} frames of guest time", frames=frames)

    async def _audio(self, args: Mapping[str, Any]) -> ToolResult:
        """An ``audio`` step on the emulator: ``seconds`` x 60 frames run with the audio kept, and the frame span is marked so only that
        span is compared with the console's clip of the same step. The reply carries the window's own numbers when the harness has the audio."""
        frames = max(1, round(float(args["seconds"]) * FPS))
        harness = self._need()
        where = getattr(harness, "position", None)
        status_of = getattr(harness, "audio_status", None)
        start = int(where()) if callable(where) else None
        await self._run(harness.advance, frames)
        data: dict[str, Any] = {"frames": frames}
        numbers: dict[str, Any] = {}
        if start is not None:
            end = int(where())
            self.audio_spans[str(args.get("step", ""))] = (start, end)
            data.update(start_frame=start, end_frame=end)
            numbers = await self._run(_window_numbers, harness, start, end)
            data.update(numbers)
        why = str(await self._run(status_of)) if callable(status_of) else ("" if numbers else "the emulator harness has no audio for this step")
        if why:  # New 1: the step is OK only when audio was kept; otherwise the run ends UNPROVEN here, with the reason
            return refused(Reason.EMULATOR_UNAVAILABLE, f"{EMULATOR_TAG}: ran {frames} frames but the audio was not kept: {why}")
        if callable(status_of) and start is not None:  # B1: run on, so the audio after the step is kept for the compare's search
            await self._run(harness.advance, round(AUDIO_MARGIN_S * FPS))
        return _tagged(f"ran {frames} frames of guest time with the audio kept", **data)

    async def _screenshot(self, args: Mapping[str, Any]) -> ToolResult:
        which = args.get("which", "top")
        keys = ("top", "bottom") if which == "both" else (which,)
        pngs = await self._run(self._need().screens)
        saved: list[str] = []
        for key in keys:
            self._shots += 1
            name = f"shot-emu-{self._shots:03d}_{key}.png"
            write_evidence(self._folder / name, bytes(pngs[key]))
            saved.append(name)
        return _tagged(f"shot {', '.join(keys)}", files=saved, right_eye=False)

    async def _quiet(self, args: Mapping[str, Any]) -> ToolResult:
        seconds = int(args.get("seconds", 1))
        if not 0 <= seconds <= MAX_QUIET_S:
            return refused(Reason.BAD_ARGUMENT, f"a quiet window of {seconds} s is over the emulator's {MAX_QUIET_S} s")
        await self._run(self._need().advance, seconds * FPS)
        return _tagged(f"ran {seconds} s of guest time", frames=seconds * FPS)


# ---------------------------------------------------------------------------------------------------- the run
class EmuParent:
    """What the runner reads of a ``GateSession``: a boundary flag, a lease that never runs short and a time that never runs out
    (the emulator holds no console and no guard lease; the run's own ``max_run_s`` still ends it)."""

    def __init__(self) -> None:
        self.at_boundary = True

    async def recheck(self, required: float | None = None) -> Any:  # noqa: ARG002
        return types.SimpleNamespace(lease_s=1.0e9)

    def time_left_s(self) -> float:
        return 1.0e9


@dataclass(frozen=True)
class EmuRun:
    """What one emulator run left behind."""

    folder: Path
    verdict: str
    reason: str
    skipped: tuple[str, ...]
    records: tuple[StepRecord, ...]
    audio_spans: Mapping[str, tuple[int, int]] = dataclasses.field(default_factory=dict)  # K13b: step id to the frames its audio window ran
    start: Mapping[str, Any] | None = None  # EMU-STATES: how the emulator began (``from`` "state" or "walk"); None when the recipe named no start state
    host: str = ""  # the host the batch job reported (the last job's, after a walk)


async def _no_catch() -> str:
    return "none"


async def run_emulator(
    plan: Plan,
    folder: Path,
    open_harness: Callable[[], Harness],
    *,
    run_id: str,
    build_id: str = "",
    max_run_s: float | None = None,
    before_close: Callable[[Harness | None], None] | None = None,
    audio: bool = True,
    net: NetRun | None = None,
) -> EmuRun:
    """Run ``plan`` on the emulator back end and write its ``results.json`` (route ``emulator``, tag ``EMULATOR``) into ``folder``.

    Steps the emulator cannot do are skipped, and a PASS is never returned while one is: the run ends UNPROVEN naming them.
    The instance is closed on every path. Raises nothing for a failed step (that is the verdict); an ``EmulatorUnavailable`` from
    the factory becomes a REFUSED step, so the run ends UNPROVEN there. ``before_close`` is called once with the open harness (None
    when the recipe already closed it) before the instance is closed, in a worker thread: the ring compare reads memory there."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    skipped_plan, skipped = skip_unsupported(plan, audio, net)
    executor = EmuExecutor(open_harness, folder, net)
    kw: dict[str, Any] = {
        "digest_now": lambda: skipped_plan.digest, "catch_state": _no_catch, "left_on": lambda: (), "overrides_left": lambda: (),
        "state_check": lambda: None, "ledger_tags": lambda: (), "emulator": True, "folder": folder, "console_id": ROUTE,
        "results_context": lambda: ResultsContext(build_id=build_id, route=ROUTE, emulator_start=executor.start_info),
    }
    if max_run_s is not None:
        kw["max_run_s"] = max_run_s
    runner = start_run(
        skipped_plan, run_id=run_id, executor=executor, taint=TaintWatch(generation=lambda: 0, faults=lambda: 0),
        in_flight=0, open_run=lambda: None, catch_live=lambda: "none", **kw,
    )
    parent = EmuParent()
    try:
        for _ in range(len(skipped_plan.steps) + 4):
            outcome = await runner.next(parent)  # type: ignore[arg-type] - EmuParent has what the runner reads
            if outcome.done or outcome.cls.name != "OK":
                break
        for step_id in skipped:
            item = next(i for i in skipped_plan.steps if i.step.id == step_id)
            if not item.step.final:
                runner.unproven.append(f"step {step_id} skipped: {item.skipped}")
        with anyio.CancelScope(shield=True):
            ended = await runner.end(in_flight=0, end_run=lambda verdict, note: None, pass_refusal=lambda: None)
    finally:
        with anyio.CancelScope(shield=True):
            try:
                if before_close is not None:
                    await anyio.to_thread.run_sync(before_close, executor.harness)
            finally:  # a raising before_close never leaves the instance open (S2)
                await anyio.to_thread.run_sync(executor.close)
    return EmuRun(folder, ended.verdict, ended.reason, skipped, tuple(runner.records), dict(executor.audio_spans), executor.start_info)


__all__ = [
    "AUDIO_TOOL", "EMULATOR_TAG", "EMU_CLIP_MAX_S", "AudioClip", "ClipTooLong", "EmuExecutor", "EmuParent", "EmuRun", "EmulatorUnavailable", "Harness", "HarnessError", "HarnessFactory", "LazpyHarness", "NetRun", "judge_net",
    "SKIP_WHY", "SLEEP_TOOL", "SUPPORTED_DO", "emu_host", "run_emulator", "skip_unsupported", "unavailable_factory",
]
