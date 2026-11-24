"""Where the next instruction is: the decoder behind the software step-over (KIT-PLAN 2.K6, "Step-over", SO2).

The pinned Luma has no single step, so step-over puts a temporary breakpoint at the instruction that runs after the one under our
own breakpoint. ``next_after(pc, cpsr, raw)`` answers with that address, or refuses. It is pure: bytes and the CPSR in, an
address or a refusal out; no I/O, no session.

It is an allow-list. An instruction that is not classed as plain (it goes to the next address) or as one of the unconditional
immediate branches B, BL and BLX is refused ("refuse when unsure"; the way on is to clear the breakpoint and continue). Anything
that can write the PC in another way is refused: ``mov pc``, ``ldr pc``, ``pop {.., pc}``, ``bx``/``blx`` register, conditional
branches, ``cbz``, ``tbb``, ``svc``, an instruction inside an IT block, and a branch to itself. ARMv6K has no Thumb-2, so a lone BL/BLX suffix is refused.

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
    if (w >> 25) & 7 == 3 and (w >> 4) & 1 and (w >> 16) & 0xF == 15 and ((w >> 23) & 3 == 2 or (w >> 20) & 0x1F == 0b11000):
        return Refuse("a signed multiply, divide or usad8 with the PC as its destination register (Rd is bits 19:16 there)")
    if _writeback_to_pc(w):
        return Refuse("a load or store with writeback to the PC (unpredictable)")
    if (w >> 25) & 7 == 0b100 and (w >> 20) & 1 and (w >> 15) & 1:
        return Refuse("a load multiple with the PC in the list (pop {.., pc})")
    if (w >> 25) & 7 == 0 and (w >> 4) & 0xF == 0xD and not (w >> 20) & 1 and (w >> 12) & 0xF == 14:
        return Refuse("ldrd into lr and the PC")
    return Next((pc + 4) & _WORD, False)


def _writeback_to_pc(w: int) -> bool:
    """N4: Rn = PC with writeback (UNPREDICTABLE): post-indexed or ``!`` single and extra load/stores, and ldm/stm with ``!``."""
    if (w >> 16) & 0xF != 15:
        return False
    group = (w >> 25) & 7
    indexed_writeback = not (w >> 24) & 1 or bool((w >> 21) & 1)
    if group == 0b100:
        return bool((w >> 21) & 1)
    if group == 0b010 or (group == 0b011 and not (w >> 4) & 1):  # ldr/str immediate and register offset (not media)
        return indexed_writeback
    return group == 0 and bool((w >> 7) & 1) and bool((w >> 4) & 1) and (w >> 5) & 3 != 0 and indexed_writeback  # ldrh, ldrd ...


# ---------------------------------------------------------------------------------------------------- Thumb
def _thumb(pc: int, cpsr: int, raw: bytes) -> Next | Refuse:
    if cpsr & _IT_MASK:
        return Refuse("an instruction inside an IT block (it may be skipped)")
    if len(raw) < 2:
        return Refuse("fewer than 2 bytes of the instruction could be read")
    hw1 = int.from_bytes(raw[:2], "little")
    top = hw1 >> 11
    if top not in (0b11101, 0b11110, 0b11111):
        return _thumb16(pc, hw1)
    # S2: the ARM11 MPCore is ARMv6K and has no Thumb-2. Each half of a BL/BLX pair is a 16-bit instruction of its own, and the
    # suffix (F800-FFFF for BL, E800-EFFF for BLX) writes the PC from LR. A lone suffix is refused; a prefix (F000-F7FF) is taken
    # with its suffix as the pair, and refused when no suffix follows.
    if top != 0b11110:
        return Refuse("a Thumb branch suffix (the second half of bl or blx), or a Thumb-2 encoding, which this ARMv6K core has none of")
    if len(raw) < 4:
        return Refuse("fewer than 4 bytes of the bl or blx pair could be read")
    hw2 = int.from_bytes(raw[2:4], "little")
    if hw2 >> 11 not in (0b11111, 0b11101):
        return Refuse("a bl or blx prefix not followed by its suffix")
    return _thumb_bl(pc, hw1, hw2)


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


def _thumb_bl(pc: int, hw1: int, hw2: int) -> Next | Refuse:
    """The BL (suffix 0b11111) or BLX (suffix 0b11101) pair: an unconditional branch with a 23-bit signed offset (the Thumb-2 J1/J2
    form agrees with it here because both suffix bits J1 and J2 are 1)."""
    s, j1, j2 = (hw1 >> 10) & 1, (hw2 >> 13) & 1, (hw2 >> 11) & 1
    i1, i2 = 1 - (j1 ^ s), 1 - (j2 ^ s)
    if hw2 & 0x1000:  # BL
        imm = _sext((s << 24) | (i1 << 23) | (i2 << 22) | ((hw1 & 0x3FF) << 12) | ((hw2 & 0x7FF) << 1), 25)
        return Next((pc + 4 + imm) & _WORD, True)
    if hw2 & 1:
        return Refuse("an undefined blx suffix (H = 1)")
    imm = _sext((s << 24) | (i1 << 23) | (i2 << 22) | ((hw1 & 0x3FF) << 12) | (((hw2 >> 1) & 0x3FF) << 2), 25)
    return Next((((pc + 4) & ~3) + imm) & _WORD, False)  # BLX: to ARM, Align(pc+4, 4)
