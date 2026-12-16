"""The profile model: stack samples in, flat tables and collapsed stacks out (B3 plan sections 3.1-3.4).

Pure: no I/O, no gdb, no anyio, and nothing about verdicts. A profile ranks code; it is never a timing result (C9), so
it carries no pass or fail judgement anywhere. Addresses are named by a callable the caller passes in.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol

OWN_WAITS = frozenset({"svcSendSyncRequest", "svcReplyAndReceive"})  # IPC waits (B2's list does not hold them)
PROBE_IDLE = frozenset({"idle_main"})  # the probe's per-core idle thread
PERTURBED = "PERTURBED"  # the first frame of every collapsed stack
WAIT_LEAF = "_[wait]"
IDLE_LEAF = "_[idle]"
RUNNING_ROOT = "stop-thread"
MIN_SAMPLES = 30  # under this the reply lists counts, never percentages
Z_95 = 1.96
TOP_DEFAULT = 15
RUNNING_NOTE = (
    "stop-thread samples are Luma's pick: a runnable thread on a core first, then by priority; with no app thread on a "
    "core, any runnable thread; with all waiting, the last pick. A second thread running at the same time is "
    "under-counted. Use threads=all for a per-thread picture."
)
_WHITESPACE = re.compile(r"\s+")


class FrameLike(Protocol):
    """What the unwinder gives: an address and how it was found (``pc``, ``cfi``, ``fp``, ``lr`` or ``guessed``)."""

    pc: int
    how: str


@dataclass(frozen=True)
class Name:
    """What an address is called: the function, and the file and line when DWARF has them."""

    function: str
    file: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class Sample:
    """One stack of one thread at one halt. ``frames`` run from the innermost (the leaf) outward."""

    thread: str
    frames: tuple[FrameLike, ...]


@dataclass(frozen=True)
class Row:
    """One flat-profile line. Percentages are shares of all samples of the table's scope."""

    function: str
    file: str | None
    line: int | None
    self_count: int
    total_count: int
    self_pct: float
    total_pct: float
    error_pct: float | None  # None under MIN_SAMPLES


def sanitize(name: str) -> str:
    """Make a frame name safe for the folded format: ``;`` becomes ``:``, runs of whitespace become ``_``."""
    return _WHITESPACE.sub("_", name.replace(";", ":")) or "_"


def short_file(path: str | None) -> str | None:
    """The basename only (either slash), so no directory of the build machine is ever shown or written."""
    if not path:
        return None
    return re.split(r"[\\/]", path)[-1] or None


def error_bar(p: float, n: int) -> float:
    """Half-width of the 95% interval for a share ``p`` (0 to 1) of ``n`` samples, in percentage points, 1 decimal."""
    if n <= 0:
        raise ValueError("error_bar needs at least one sample")
    return round(Z_95 * math.sqrt(p * (1 - p) / n) * 100, 1)


@dataclass
class _Scope:
    """Counts for one table: all threads, or one thread."""

    samples: int = 0
    self_counts: Counter[str] = field(default_factory=Counter)
    total_counts: Counter[str] = field(default_factory=Counter)
    where: dict[str, tuple[str | None, int | None]] = field(default_factory=dict)  # function -> (file, lowest line)


class Profile:
    """Accumulates samples; renders the flat table, the folded lines and the flat text.

    ``name_of(address)`` returns a :class:`Name` or None. ``is_wait`` and ``is_idle`` take a function name.
    ``mode`` is ``running`` (root ``stop-thread``) or ``all`` (root ``thread <tid>``).
    """

    def __init__(
        self,
        name_of: Callable[[int], Name | None],
        is_wait: Callable[[str], bool] = OWN_WAITS.__contains__,
        is_idle: Callable[[str], bool] = PROBE_IDLE.__contains__,
        mode: str = "running",
    ) -> None:
        if mode not in ("running", "all"):
            raise ValueError(f"mode must be running or all, not {mode!r}")
        self._name_of, self._is_wait, self._is_idle, self.mode = name_of, is_wait, is_idle, mode
        self._overall = _Scope()
        self._threads: dict[str, _Scope] = {}
        self._stacks: Counter[tuple[str, ...]] = Counter()
        self._names: dict[int, Name] = {}
        self.truncated = 0  # samples whose stack lost guessed frames
        self.fp_stacks = 0  # samples with a frame found through the frame pointer (weak)
        self.wait_samples = 0
        self.idle_samples = 0

    @property
    def samples(self) -> int:
        """How many stacks were added."""
        return self._overall.samples

    @property
    def too_few(self) -> bool:
        """True while there are too few samples to rank (no percentages then)."""
        return self.samples < MIN_SAMPLES

    def thread_ids(self) -> list[str]:
        """The threads seen, sorted."""
        return sorted(self._threads)

    def _name(self, address: int) -> Name:
        if address not in self._names:
            found = self._name_of(address)
            self._names[address] = found if found is not None else Name(f"0x{address & 0xFFFFFFFF:08x}")
        return self._names[address]

    def add(self, sample: Sample) -> None:
        """Count one stack: guessed frames are dropped (and counted in ``truncated``), fp stacks are counted."""
        kept = [frame for frame in sample.frames if frame.how != "guessed"]
        if len(kept) != len(sample.frames):
            self.truncated += 1
        if any(frame.how == "fp" for frame in kept):
            self.fp_stacks += 1
        names = [self._name(frame.pc) for frame in kept]
        leaf = names[0].function if names else None
        tail: list[str] = []
        if leaf is not None and self._is_idle(leaf):
            self.idle_samples += 1
            tail = [IDLE_LEAF]
        elif leaf is not None and self._is_wait(leaf):
            self.wait_samples += 1
            tail = [WAIT_LEAF]
        root = RUNNING_ROOT if self.mode == "running" else f"thread_{sample.thread}"
        stack = (PERTURBED, root, *(sanitize(n.function) for n in reversed(names)), *tail)
        self._stacks[stack] += 1
        for scope in (self._overall, self._threads.setdefault(sample.thread, _Scope())):
            self._count(scope, names)

    @staticmethod
    def _count(scope: _Scope, names: list[Name]) -> None:
        scope.samples += 1
        if names:
            scope.self_counts[names[0].function] += 1
        for function in {n.function for n in names}:  # once per sample, so recursion counts once
            scope.total_counts[function] += 1
        for name in names:
            file, line = short_file(name.file), name.line
            old = scope.where.get(name.function)
            if old is None or (line is not None and (old[1] is None or line < old[1])):
                scope.where[name.function] = (file, line)

    def flat(self, top: int = TOP_DEFAULT, thread: str | None = None) -> list[Row]:
        """The top ``top`` functions by self, then total, then name; for one thread when ``thread`` is given."""
        scope = self._overall if thread is None else self._threads.get(thread, _Scope())
        if top < 0:
            raise ValueError("top must not be negative")
        order = sorted(scope.total_counts, key=lambda f: (-scope.self_counts[f], -scope.total_counts[f], f))
        rows = []
        for function in order[:top]:
            own, total = scope.self_counts[function], scope.total_counts[function]
            file, line = scope.where.get(function, (None, None))
            rows.append(
                Row(
                    function, file, line, own, total,
                    round(100 * own / scope.samples, 1), round(100 * total / scope.samples, 1),
                    None if scope.samples < MIN_SAMPLES else error_bar(own / scope.samples, scope.samples),
                )
            )
        return rows

    def folded(self) -> list[str]:
        """One sorted line per distinct stack: ``PERTURBED;root;outer;...;leaf count``."""
        return sorted(f"{';'.join(stack)} {count}" for stack, count in self._stacks.items())

    def _table(self, rows: list[Row], indent: str = "  ") -> list[str]:
        lines = []
        for row in rows:
            where = f" ({row.file}:{row.line})" if row.file and row.line is not None else (f" ({row.file})" if row.file else "")
            counts = f"[self {row.self_count}, total {row.total_count}]"
            if row.error_pct is None:
                lines.append(f"{indent}{row.function}{where}  {counts}")
            else:
                lines.append(f"{indent}{row.self_pct:5.1f}% ±{row.error_pct:.1f}  {row.function}{where}  {counts}")
        return lines

    def flat_text(self, header: str, top: int = TOP_DEFAULT) -> str:
        """The header line, the running-mode note, the tables, the wait and idle shares and the cut counts."""
        out = [header]
        if self.mode == "running":
            out.append(RUNNING_NOTE)
        if self.too_few:
            out.append(f"too few samples to rank ({self.samples}, need {MIN_SAMPLES}): counts only, no percentages")
        out += self._table(self.flat(top))
        for tid in self.thread_ids() if self.mode == "all" else []:
            out.append(f"thread {tid}:")
            out += self._table(self.flat(top, tid))
        out += self._share("(all threads waiting)", self.wait_samples)
        out += self._share("(idle)", self.idle_samples)
        out.append(f"stacks cut short {self.truncated}, with fp frames {self.fp_stacks}")
        return "\n".join(out) + "\n"

    def _share(self, label: str, count: int) -> list[str]:
        if not count or not self.samples:
            return []
        if self.too_few:
            return [f"{label} {count} of {self.samples} samples"]
        return [f"{label} {100 * count / self.samples:.1f}%"]


def merge_names(*tables: Iterable[str]) -> frozenset[str]:
    """Union of wait or idle name sets (B2's lists join OWN_WAITS here)."""
    return frozenset(name for table in tables for name in table)
