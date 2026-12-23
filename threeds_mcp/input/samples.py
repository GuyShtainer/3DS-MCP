"""The samples of ``n3ds_hold`` (AT2): what to read or picture while the hold plays, and the sampler that does it.

``parse_samples`` and ``during`` are pure. ``run_samples`` gets its reads, pictures and clock as arguments, never raises
into its task group (except cancellation) and never cancels a read: ``stop`` is looked at between samples only. An
ordinary error stays in its sample; a hard one (``SampleRun.hard``) ends the sampling and is the caller's to judge.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import anyio

from threeds_mcp.gdb.client import GdbError, HaltExpired
from threeds_mcp.gdb.tools import PEEK_MAX_NAMES
from threeds_mcp.link.client import LinkError, LinkNotPaired
from threeds_mcp.screens.image import Pixels
from threeds_mcp.script import Step
from threeds_mcp.server.results import Reason, Refused

SAMPLE_MAX = 8
SHOT_MAX = 4
SAMPLE_EDGE_MS = 200  # a sample this close to either end of the hold does not count as "during" it
PICTURE_TAIL_S = 3.0  # how long after the hold's end a picture may still be arriving
SCREENS = ("top", "bottom")
HOLD_OVER = "the hold was over"
STOPPED = "not taken: an earlier sample stopped the sampler"
# Anything else a read or a picture raises is hard; ``HaltExpired`` (a ``GdbError``) is hard too.
_ORDINARY = (GdbError, Refused, OSError, TimeoutError, LinkError)


class ProcessGone(Exception):
    """The process list answered after a failed read, and the app is not in it."""


@dataclass(frozen=True)
class Sample:
    """One sample at ``ms`` after the start of the hold: either ``read`` (symbol names) or ``shot`` (a screen)."""

    ms: int
    read: tuple[str, ...] = ()
    shot: str = ""

    @property
    def kind(self) -> str:
        return "shot" if self.shot else "read"


def _bad(number: int, text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, f"sample {number}: {text}")


def _one(number: int, item: object, total_ms: int) -> Sample:
    if not isinstance(item, dict) or set(item) not in ({"ms", "read"}, {"ms", "shot"}):
        raise _bad(number, "give exactly {ms, read} or {ms, shot}")
    ms = item["ms"]
    if isinstance(ms, bool) or not isinstance(ms, int) or not 0 <= ms <= total_ms:
        raise _bad(number, f"ms is a whole number from 0 to {total_ms}")
    if "shot" in item:
        if item["shot"] not in SCREENS:
            raise _bad(number, "shot is top or bottom")
        return Sample(ms, shot=item["shot"])
    names = item["read"]
    if (
        not isinstance(names, (list, tuple))
        or not 1 <= len(names) <= PEEK_MAX_NAMES
        or not all(isinstance(name, str) for name in names)
        or len(set(names)) != len(names)
    ):
        raise _bad(number, f"read is 1 to {PEEK_MAX_NAMES} distinct symbol names")
    return Sample(ms, read=tuple(names))


def parse_samples(raw: object, total_ms: int) -> tuple[Sample, ...]:
    """The samples of ``raw`` for a script of ``total_ms`` (without the neutral tail); ``Refused(bad_argument)`` with the
    item's number (from 1) otherwise."""
    if not isinstance(raw, (list, tuple)):
        raise Refused(Reason.BAD_ARGUMENT, "samples is a list of {ms, read} or {ms, shot}")
    samples: list[Sample] = []
    for number, item in enumerate(raw, start=1):
        if number > SAMPLE_MAX:
            raise _bad(number, f"at most {SAMPLE_MAX} samples")
        sample = _one(number, item, total_ms)
        if samples and sample.ms < samples[-1].ms:
            raise _bad(number, "ms is not smaller than the sample before")
        if sample.shot and sum(1 for s in samples if s.shot) >= SHOT_MAX:
            raise _bad(number, f"at most {SHOT_MAX} pictures")
        samples.append(sample)
    return tuple(samples)


Spans = tuple[tuple[int, int], ...]


def _holds_input(step: Step) -> bool:
    """A button, a touch, or a stick away from its centre. A stick written as ``[0, 0]`` holds nothing."""
    return bool(step.buttons) or step.touch is not None or any(stick is not None and any(stick) for stick in (step.cpad, step.cstick))


def held_spans(steps: Sequence[Step]) -> Spans:
    """The stretches ``(start_ms, end_ms)`` of the script in which something is held; neighbouring steps are one stretch.
    The one rule of the tool, its samples and the recipe plan."""
    spans: list[tuple[int, int]] = []
    at = 0
    for step in steps:
        end = at + step.ms
        if _holds_input(step):
            if spans and spans[-1][1] == at:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((at, end))
        at = end
    return tuple(spans)


def during(start_ms: int, end_ms: int, spans: Spans) -> bool:
    """True only for a sample that lies wholly inside one held stretch, ``SAMPLE_EDGE_MS`` from both of its ends."""
    return any(start_ms >= first + SAMPLE_EDGE_MS and end_ms <= last - SAMPLE_EDGE_MS for first, last in spans)


@dataclass
class SampleRecord:
    """What became of one sample. ``started`` and ``ended`` are the sampler's clock; None when it never started."""

    sample: Sample
    started: float | None = None
    ended: float | None = None
    values: dict[str, Any] | None = None
    pixels: Pixels | None = None
    error: str = ""
    file: str = ""
    sha256: str = ""

    def row(self, anchor: float, spans: Spans) -> dict[str, Any]:
        """The record as answered, its times counted from ``anchor`` (the start of the hold on the sampler's clock)."""
        row: dict[str, Any] = {"ms": self.sample.ms, "kind": self.sample.kind, "start_ms": None, "end_ms": None, "during": False}
        if self.started is not None and self.ended is not None:
            start, end = round((self.started - anchor) * 1000), round((self.ended - anchor) * 1000)
            row.update(start_ms=start, end_ms=end, during=during(start, end, spans))
        for key, value in (("values", self.values), ("error", self.error), ("file", self.file), ("sha256", self.sha256)):
            if value:
                row[key] = value
        return row


@dataclass
class SampleRun:
    records: list[SampleRecord] = field(default_factory=list)
    hard: Exception | None = None


async def _wait(delay_s: float, sleep: Callable[[float], Awaitable[None]], stop: anyio.Event) -> None:
    """Sleep ``delay_s``, or less when ``stop`` is set."""
    if delay_s <= 0 or stop.is_set():
        return
    async with anyio.create_task_group() as group:

        async def nap() -> None:
            await sleep(delay_s)
            group.cancel_scope.cancel()

        group.start_soon(nap)
        await stop.wait()
        group.cancel_scope.cancel()


async def run_samples(
    samples: tuple[Sample, ...],
    *,
    read: Callable[[tuple[str, ...]], Awaitable[dict[str, Any]]],
    shot: Callable[[str, float], Awaitable[Pixels]],
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
    t0: float,
    total_ms: int,
    stop: anyio.Event,
) -> SampleRun:
    """Run ``samples`` in order, each at ``t0 + ms`` on ``clock``. ``shot(screen, deadline_s)`` gets the time to the hold's
    end plus ``PICTURE_TAIL_S``. After ``stop`` or a hard error the rest are recorded as not taken."""
    run = SampleRun([SampleRecord(sample) for sample in samples])
    for record in run.records:
        if run.hard is None:
            await _wait(t0 + record.sample.ms / 1000 - clock(), sleep, stop)
        if run.hard is not None or stop.is_set():
            record.error = STOPPED if run.hard is not None else HOLD_OVER
            continue
        record.started = clock()
        try:
            if record.sample.shot:
                left_s = max(t0 + total_ms / 1000 - record.started, 0.0)
                record.pixels = await shot(record.sample.shot, left_s + PICTURE_TAIL_S)
            else:
                record.values = await read(record.sample.read)
        except Exception as exc:  # noqa: BLE001 - sorted below; cancellation is not an Exception
            record.error = "link_not_paired" if isinstance(exc, LinkNotPaired) else str(exc) or type(exc).__name__
            if isinstance(exc, HaltExpired) or not isinstance(exc, _ORDINARY):
                run.hard = exc
        record.ended = clock()
    return run
