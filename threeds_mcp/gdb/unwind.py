"""Our own ARM unwinder for a stopped catch thread (KIT-PLAN 2.K1, R2.2).

Input is what ``CatchSession.collect`` already read: the thread's registers and its stack bytes from ``sp`` upward (at most 16 KiB,
clamped to the mapping that holds ``sp``). The unwinder reads nothing else: every stack word comes from that buffer, so the stack
fence of R2.2 holds by construction (a word outside it is "not read" and ends the walk). At most ``MAX_FRAMES`` frames, and a loop in
the frame chain stops the walk.

Three methods, in this order for each frame:

1. **CFI** from the ELF's ``.debug_frame`` through pyelftools' ``CallFrameInfo`` (``CfiIndex``): the CFA rule and the saved-register
   rules of the row that holds the frame's pc give the caller's sp, lr and fp exactly.
2. **Frame-pointer walk** (ARM state only) when no FDE covers the pc. Read on 2026-11-24 from ``arm-none-eabi-gcc -S`` output of the
   devkitARM compiler (armv6k, ``-O2 -fno-omit-frame-pointer``; the ``.s`` files are in the lane notes): a non-leaf frame is
   ``push {r4, fp, lr}; add fp, sp, #8``, so ``fp`` points at the saved lr: the return address is ``[fp]``, the caller's fp is
   ``[fp-4]`` and the caller's sp is ``fp+4``. A leaf frame is only ``str fp, [sp, #-4]!; add fp, sp, #0``: ``[fp]`` is the caller's fp
   and there is no saved lr. **Thumb has no walk**: GCC's Thumb code is ``push {r4, r7, lr}; sub sp, #N; add r7, sp, #0``, so ``r7``
   points at the locals, not at a chain; a Thumb frame without CFI gives its lr and nothing deeper. (The plan's "``[fp-4]`` = LR" is
   the older APCS layout.) Frames from this walk are marked ``[fp]``. ``sp`` must strictly increase on every step or the walk stops.
   When the stop frame itself has no CFI row, the frame above it is taken from the ``lr`` register (right for a leaf, whose lr still
   holds its return address; it is marked ``[lr]``), then the walk goes on; a stale fp from a leaf's own frame makes the next ``[fp]``
   a stack address, which ``is_code`` rejects, so the chain ends instead of lying.
3. **Guessed**: words of the stack that look like return addresses (``is_code`` says they fall in the app's text), the K2 candidate
   list, each frame marked ``guessed``.

Frames carry how they were found, so a reader knows which ones to trust.
"""

from __future__ import annotations

import io
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass

MAX_FRAMES = 32
GUESS_MAX = 8
_SP, _LR, _PC, _FP_ARM = 13, 14, 15, 11
_REG_NAMES = [*(f"r{i}" for i in range(13)), "sp", "lr", "pc"]


@dataclass(frozen=True)
class UFrame:
    pc: int  # for a caller frame, the return address (Thumb bit kept)
    how: str  # "pc" (the stop itself), "cfi", "fp", "lr" or "guessed"


class StackView:
    """A read-only window on the bytes read from ``sp`` upward; a word outside it is None (never read)."""

    def __init__(self, base: int, data: bytes) -> None:
        self.base, self.data = base, data

    def word(self, address: int) -> int | None:
        offset = address - self.base
        if address % 4 or offset < 0 or offset + 4 > len(self.data):
            return None
        return struct.unpack_from("<I", self.data, offset)[0]


# ---- CFI ------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class CfiRow:
    pc: int
    cfa_reg: int
    cfa_offset: int
    saved: Mapping[int, int]  # dwarf register -> offset from the CFA where it was saved


class CfiIndex:
    """FDEs of ``.debug_frame``, decoded once: ``rows(pc)`` is the row in force at ``pc`` or None."""

    def __init__(self, fdes: list[tuple[int, int, list[CfiRow]]]) -> None:
        self._fdes = sorted(fdes, key=lambda f: f[0])

    def __len__(self) -> int:
        return len(self._fdes)

    def row(self, pc: int) -> CfiRow | None:
        probe = pc & ~1
        for start, end, rows in self._fdes:
            if start <= probe < end:
                best = None
                for row in rows:
                    if row.pc <= probe:
                        best = row
                return best
            if start > probe:
                break
        return None

    @classmethod
    def from_elf(cls, data: bytes) -> CfiIndex:
        """Decode every FDE. Any pyelftools error (odd DWARF raises many types) means "no CFI": an empty index."""
        fdes: list[tuple[int, int, list[CfiRow]]] = []
        try:
            from elftools.dwarf.callframe import FDE  # noqa: PLC0415 - a missing package costs the CFI and nothing else
            from elftools.elf.elffile import ELFFile  # noqa: PLC0415

            elf = ELFFile(io.BytesIO(data))
            if not elf.has_dwarf_info():
                return cls([])
            for entry in elf.get_dwarf_info().CFI_entries():
                if not isinstance(entry, FDE):
                    continue
                start = int(entry["initial_location"])
                end = start + int(entry["address_range"])
                rows: list[CfiRow] = []
                for raw in entry.get_decoded().table:
                    cfa = raw["cfa"]
                    if cfa is None or cfa.reg is None:
                        continue  # a CFA expression: not used by GCC's ARM output; the fp walk takes over
                    saved = {r: rule.arg for r, rule in raw.items() if isinstance(r, int) and rule.type == "OFFSET"}
                    rows.append(CfiRow(int(raw["pc"]), int(cfa.reg), int(cfa.offset), saved))
                fdes.append((start, end, rows))
        except Exception:  # noqa: BLE001 - struct.error, construct errors, RecursionError, KeyError...: all are "no CFI"
            return cls([])
        return cls(fdes)


# ---- the walk -------------------------------------------------------------------------------------------------------------
def _registers(regs: Mapping[str, int]) -> list[int]:
    return [regs.get(name, 0) & 0xFFFFFFFF for name in _REG_NAMES]


def _step_cfi(row: CfiRow, regs: list[int], stack: StackView) -> list[int] | None:
    if row.cfa_reg > _PC:
        return None
    cfa = (regs[row.cfa_reg] + row.cfa_offset) & 0xFFFFFFFF
    out = list(regs)
    for reg, offset in row.saved.items():
        if reg > _PC:
            continue
        value = stack.word((cfa + offset) & 0xFFFFFFFF)
        if value is None:
            return None  # the saved word is outside what was read: stop here
        out[reg] = value
    out[_SP] = cfa
    out[_PC] = out[_LR]  # the caller resumes at the return address
    return out


def _step_fp(regs: list[int], thumb: bool, stack: StackView) -> list[int] | None:
    if thumb:
        return None  # GCC's Thumb r7 points at the locals, not at a frame record
    fp = regs[_FP_ARM]
    if fp == 0 or fp % 4:
        return None
    previous, ret = stack.word(fp - 4), stack.word(fp)
    if previous is None or ret is None:
        return None
    out = list(regs)
    out[_FP_ARM] = previous
    out[_SP] = fp + 4
    out[_LR] = out[_PC] = ret
    return out


def _guess(stack: StackView, is_code: Callable[[int], bool], skip: set[int]) -> list[UFrame]:
    found: list[UFrame] = []
    for offset in range(0, len(stack.data) - 3, 4):
        word = struct.unpack_from("<I", stack.data, offset)[0]
        if word not in skip and is_code(word & ~1):
            found.append(UFrame(word, "guessed"))
            if len(found) >= GUESS_MAX:
                break
    return found


def unwind(
    registers: Mapping[str, int],
    stack: bytes,
    *,
    cfi: CfiIndex | None = None,
    is_code: Callable[[int], bool] | None = None,
    max_frames: int = MAX_FRAMES,
) -> list[UFrame]:
    """Frames of one stopped thread, innermost first. ``stack`` starts at the thread's ``sp``. Never reads outside ``stack``."""
    regs = _registers(registers)
    view = StackView(regs[_SP], stack)
    first_thumb = bool(registers.get("cpsr", 0) & 0x20)
    frames = [UFrame(regs[_PC], "pc")]
    seen = {(regs[_PC], regs[_SP])}
    thumb = first_thumb
    first = True
    weak: str | None = None  # the first mark that was not CFI: sp is unproven from there on, so deeper CFI frames carry it
    while len(frames) < min(max_frames, MAX_FRAMES):
        lookup_pc = regs[_PC] if first else (regs[_PC] & ~1) - 1  # a return address is one past the call
        row = cfi.row(lookup_pc) if cfi is not None else None
        nxt = _step_cfi(row, regs, view) if row is not None else None
        how = "cfi"
        if nxt is None and first and row is None and regs[_LR] & ~1 and (is_code is None or is_code(regs[_LR] & ~1)):
            nxt = list(regs)  # a stop frame with no CFI: the caller is wherever lr points (a leaf), sp and fp stay
            nxt[_PC] = regs[_LR]
            how = "lr"
        elif nxt is None:
            nxt = _step_fp(regs, thumb, view)
            how = "fp"
        if nxt is None:
            break
        if not (nxt[_PC] & ~1) or (is_code is not None and not is_code(nxt[_PC] & ~1)):
            break  # a return address outside the app's text ends the chain (a clean end, or garbage)
        if how != "lr" and (nxt[_SP] < regs[_SP] or (nxt[_SP] == regs[_SP] and not first)):
            break  # sp must grow on every step (frame 0 may keep it: a leaf or a first prologue instruction has CFA = sp+0)
        key = (nxt[_PC], nxt[_SP])
        if key in seen:
            break  # a loop in the frame chain
        seen.add(key)
        if how != "cfi" and weak is None:
            weak = how
        frames.append(UFrame(nxt[_PC], (weak or how) if how == "cfi" else how))
        regs, thumb, first = nxt, bool(nxt[_PC] & 1), False
    if len(frames) == 1 and is_code is not None:
        frames += _guess(view, is_code, {regs[_PC]})[: max_frames - 1]
    return frames[:max_frames]


def frame_hook(
    describe: Callable[[int], str],
    *,
    cfi: CfiIndex | None = None,
    is_code: Callable[[int], bool] | None = None,
) -> Callable[[object, list[dict[str, object]]], list[str]]:
    """The ``CatchSession`` ``symbolize`` hook: the stop thread's frames as text lines ``<describe(pc)>`` (a ``[guessed]``, ``[fp]`` or ``[lr]`` suffix
    marks a frame that CFI did not give). ``describe`` is ``lambda a: Symbolizer.lookup(a).describe()``. Threads without a stack contribute their pc."""

    def hook(stop: object, threads: list[dict[str, object]]) -> list[str]:
        wanted = getattr(stop, "thread", "")
        out: list[str] = []
        for entry in threads:
            if entry.get("id") != wanted and len(threads) > 1:
                continue
            regs = entry.get("registers")
            if not isinstance(regs, dict):
                continue
            try:
                raw = bytes.fromhex(str(entry.get("stack", "")))
            except ValueError:
                raw = b""
            for frame in unwind(regs, raw, cfi=cfi, is_code=is_code):
                out.append(describe(frame.pc) + (f" [{frame.how}]" if frame.how in ("guessed", "fp", "lr") else ""))
            break
        return out

    return hook
