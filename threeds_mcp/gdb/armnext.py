"""Where the next instruction is: the decoder behind the software step-over (KIT-PLAN 2.K6, "Step-over", SO2).

The pinned Luma has no single step, so step-over puts a temporary breakpoint at the instruction that runs after the one under our
own breakpoint. ``next_after(pc, cpsr, raw)`` answers with that address, or refuses. It is pure: bytes and the CPSR in, an
address or a refusal out; no I/O, no session.

It is an allow-list. An instruction that is not classed as plain (it goes to the next address) or as one of the unconditional
immediate branches B, BL and BLX is refused ("refuse when unsure"; the way on is to clear the breakpoint and continue). Anything
that can write the PC in another way is refused: ``mov pc``, ``ldr pc``, ``pop {.., pc}``, ``bx``/``blx`` register, conditional
branches, ``cbz``, ``tbb``, ``svc``, an instruction inside an IT block, and a branch to itself.

Sources: ARM Architecture Reference Manual ARMv7-A/R (DDI 0406C), A5 (the ARM encodings), A6 (the Thumb encodings) and
A8.8.18 to A8.8.25 (B, BL, BLX). The PC reads as ``pc + 8`` in ARM and ``pc + 4`` in Thumb.
"""

from __future__ import annotations

from dataclasses import dataclass

_WORD = 0xFFFFFFFF
_T_BIT = 1 << 5
_IT_MASK = (0x3F << 10) | (3 << 25)  # CPSR.IT[7:2] and IT[1:0]


@dataclass(frozen=True)
class Next:
    """The address that runs next and its instruction set."""

    address: int
    thumb: bool


@dataclass(frozen=True)
class Refuse:
    """The instruction cannot be stepped over by a temporary breakpoint; ``why`` names it for the reply."""

    why: str


def _sext(value: int, bits: int) -> int:
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def next_after(pc: int, cpsr: int, raw: bytes) -> Next | Refuse:
    """The next address after the instruction at ``pc``. ``raw`` is the bytes there (4 are enough for either mode; a Thumb
    16-bit instruction needs 2). The mode is the CPSR T bit, never a symbol."""
    result = _thumb(pc, cpsr, raw) if cpsr & _T_BIT else _arm(pc, raw)
    if isinstance(result, Next) and result.address == pc:
        return Refuse("a branch to itself: a temporary breakpoint at the same address cannot be set twice")
    return result


# ---------------------------------------------------------------------------------------------------- ARM
def _arm(pc: int, raw: bytes) -> Next | Refuse:
    if len(raw) < 4:
        return Refuse("fewer than 4 bytes of the instruction could be read")
    w = int.from_bytes(raw[:4], "little")
    cond = w >> 28
    branch = (w >> 25) & 7 == 0b101
    if cond == 0xF:
        if branch:  # BLX immediate: to Thumb, H is bit 24
            return Next((pc + 8 + _sext(w & 0xFFFFFF, 24) * 4 + ((w >> 24) & 1) * 2) & _WORD, True)
        return Refuse("an unconditional-space instruction (cond 0xF) other than blx immediate")
    if branch:
        if cond != 0xE:
            return Refuse("a conditional branch (it may or may not be taken)")
        return Next((pc + 8 + _sext(w & 0xFFFFFF, 24) * 4) & _WORD, False)
    if (w & 0x0FFFFF00) == 0x012FFF00:
        return Refuse("a bx, bxj or blx register branch")
    if (w >> 24) & 0xF == 0xF:
        return Refuse("svc")
    if (w & 0x0FF000F0) == 0x01200070:
        return Refuse("bkpt")
    if (w & 0x0FF000F0) == 0x07F000F0:
        return Refuse("udf")
    top = (w >> 26) & 3
    if top in (0, 1) and (w >> 12) & 0xF == 15:
        return Refuse("an instruction with the PC as its destination register (mov pc, add pc, ldr pc, subs pc, lr ...)")
    if (w >> 25) & 7 == 0 and (w >> 7) & 1:  # multiplies and the extra load/stores
        if ((w >> 4) & 1 and (w >> 5) & 3 == 0 or (w >> 4) & 1 == 0 and (w >> 23) & 3 == 2) and (w >> 16) & 0xF == 15:
            return Refuse("a multiply with the PC as its destination register")
    if (w >> 25) & 7 == 3 and (w >> 4) & 1 and (w >> 16) & 0xF == 15:
        return Refuse("a media instruction with the PC as its destination register")
    if (w >> 25) & 7 == 0b100 and (w >> 20) & 1 and (w >> 15) & 1:
        return Refuse("a load multiple with the PC in the list (pop {.., pc})")
    if (w >> 25) & 7 == 0 and (w >> 4) & 0xF == 0xD and not (w >> 20) & 1 and (w >> 12) & 0xF == 14:
        return Refuse("ldrd into lr and the PC")
    return Next((pc + 4) & _WORD, False)


# ---------------------------------------------------------------------------------------------------- Thumb
def _thumb(pc: int, cpsr: int, raw: bytes) -> Next | Refuse:
    if cpsr & _IT_MASK:
        return Refuse("an instruction inside an IT block (it may be skipped)")
    if len(raw) < 2:
        return Refuse("fewer than 2 bytes of the instruction could be read")
    hw1 = int.from_bytes(raw[:2], "little")
    if hw1 >> 11 not in (0b11101, 0b11110, 0b11111):
        return _thumb16(pc, hw1)
    if len(raw) < 4:
        return Refuse("fewer than 4 bytes of the 32-bit instruction could be read")
    return _thumb32(pc, hw1, int.from_bytes(raw[2:4], "little"))


def _thumb16(pc: int, hw: int) -> Next | Refuse:
    if (hw & 0xF800) == 0xE000:  # B (T2)
        return Next((pc + 4 + _sext(hw & 0x7FF, 11) * 2) & _WORD, True)
    if hw >> 12 == 0xD:
        return Refuse("a conditional branch, svc or udf")
    if (hw & 0xFF00) == 0xBF00 and hw & 0xF:
        return Refuse("it (an if-then block)")
    if (hw & 0xF500) == 0xB100:
        return Refuse("cbz or cbnz")
    if (hw & 0xFF00) == 0x4700:
        return Refuse("a bx or blx register branch")
    if (hw & 0xFF00) == 0xBD00:
        return Refuse("pop with the PC in the list")
    if (hw & 0xFF00) == 0xBE00:
        return Refuse("bkpt")
    if (hw & 0xFC00) == 0x4400 and (hw & 0x0300) != 0x0100 and ((hw & 7) | ((hw >> 4) & 8)) == 15:
        return Refuse("add or mov with the PC as its destination register")
    return Next((pc + 2) & _WORD, True)


def _thumb32(pc: int, hw1: int, hw2: int) -> Next | Refuse:
    plain = Next((pc + 4) & _WORD, True)
    group = hw1 >> 11
    rd = (hw2 >> 8) & 0xF
    if group == 0b11110:
        if hw2 >> 15:  # branches and miscellaneous control
            if hw2 & 0x1000 == 0 and hw2 >> 14 == 0b10:
                return Refuse("a conditional branch, msr, mrs or hint")
            s, j1, j2 = (hw1 >> 10) & 1, (hw2 >> 13) & 1, (hw2 >> 11) & 1
            i1, i2 = 1 - (j1 ^ s), 1 - (j2 ^ s)
            if hw2 & 0x1000:  # B.W (T4) and BL (T1)
                imm = _sext((s << 24) | (i1 << 23) | (i2 << 22) | ((hw1 & 0x3FF) << 12) | ((hw2 & 0x7FF) << 1), 25)
                return Next((pc + 4 + imm) & _WORD, True)
            if hw2 & 1:
                return Refuse("an undefined branch encoding")
            imm = _sext((s << 24) | (i1 << 23) | (i2 << 22) | ((hw1 & 0x3FF) << 12) | (((hw2 >> 1) & 0x3FF) << 2), 25)
            return Next(((pc + 4) & ~3) + imm & _WORD, False)  # BLX immediate (T2): to ARM, Align(pc+4, 4)
        return Refuse("the PC as the destination of a data-processing instruction") if rd == 15 else plain
    if group == 0b11101:
        if hw1 >> 9 == 0b1110100:
            if hw1 & 0x40:  # load/store dual, exclusive, table branch
                if hw1 & 0x10 and (hw2 >> 12 == 15 or rd == 15):
                    return Refuse("ldrd, ldrex or tbb with the PC as a destination")
                return plain
            op = (hw1 >> 7) & 3
            if op in (0, 3):
                return Refuse("srs or rfe")
            if hw1 & 0x10 and hw2 >> 15:
                return Refuse("a load multiple with the PC in the list (pop.w {.., pc})")
            return plain
        if hw1 >> 9 == 0b1110101:
            return Refuse("the PC as the destination of a data-processing instruction") if rd == 15 else plain
        return plain  # coprocessor
    # 0b11111
    kind = (hw1 >> 9) & 3
    if kind == 0:  # load and store single data item, memory hints
        if hw1 & 0x10 and hw2 >> 12 == 15:
            return Refuse("a load into the PC (ldr pc, or a preload hint)")
        return plain
    if kind == 1:  # data processing (register), multiplies
        if rd == 15:
            return Refuse("the PC as the destination register")
        if (hw1 >> 8) & 1 and hw1 & 0x80 and hw2 >> 12 == 15:
            return Refuse("a long multiply or divide with the PC as a destination")
        return plain
    return plain  # coprocessor, advanced SIMD and floating point
