"""KIT-PLAN K1-B: ``gdb/unwind.py``: CFI from ``.debug_frame``, the frame-pointer walk, the 32-frame cap, loops, the guessed frames."""

from __future__ import annotations

import struct

from tests.fakes.elfgen import TEXT_ADDR, Frame, build_elf
from threeds_mcp.gdb.unwind import MAX_FRAMES, CfiIndex, frame_hook, unwind

SP = 0x0FFFF000
F0, F1, F2 = TEXT_ADDR + 0x00, TEXT_ADDR + 0x40, TEXT_ADDR + 0x80
CODE = lambda a: TEXT_ADDR <= a < TEXT_ADDR + 0x400  # noqa: E731


def words(*ws: int) -> bytes:
    return struct.pack(f"<{len(ws)}I", *ws)


def fp_stack(depth: int, base: int = SP) -> tuple[dict[str, int], bytes]:
    """``depth`` chained ARM frames (push {fp, lr}; add fp, sp, #4): frame i at base+8*i holds [saved fp, saved lr]."""
    ws: list[int] = []
    for i in range(depth):
        nxt = base + 8 * (i + 1) + 4 if i + 1 < depth else 0
        ws += [nxt, TEXT_ADDR + 0x10 * (i + 1) + 4]
    regs = {"pc": F0 + 8, "sp": base, "r11": base + 4, "cpsr": 0x10}
    return regs, words(*ws)


def test_fp_walk_follows_the_chain_and_ends_at_a_null_fp():
    regs, stack = fp_stack(3)
    frames = unwind(regs, stack, is_code=CODE)
    assert [f.how for f in frames] == ["pc", "fp", "fp", "fp"]
    assert [f.pc for f in frames[1:]] == [TEXT_ADDR + 0x14, TEXT_ADDR + 0x24, TEXT_ADDR + 0x34]


def test_fp_layout_is_eabi_return_at_fp_and_saved_fp_below():
    # ARM state, devkitARM: push {fp, lr}; add fp, sp, #4 -> [fp] = lr, [fp-4] = saved fp
    regs = {"pc": F0, "sp": SP, "r11": SP + 4, "cpsr": 0x10}
    frames = unwind(regs, words(0, F1 + 4), is_code=CODE)
    assert frames[1].pc == F1 + 4


def test_thumb_has_no_fp_walk():
    # GCC Thumb: push {r7, lr}; sub sp, #N; add r7, sp, #0 -> r7 points at the locals, so reading it as a frame record is wrong
    regs = {"pc": F0 | 1, "sp": SP, "r7": SP, "cpsr": 0x30}
    frames = unwind(regs, words(0, F1 + 5), is_code=CODE)
    assert [f.how for f in frames] == ["pc", "guessed"]  # nothing but the stack scan


def test_a_leaf_without_cfi_takes_its_caller_from_lr_then_walks_on():
    # leaf_plain: no frame at all. lr holds the return address; r11 is the CALLER's fp, whose frame is [saved fp, saved lr]
    regs = {"pc": F0, "sp": SP, "lr": F1 + 4, "r11": SP + 4, "cpsr": 0x10}
    frames = unwind(regs, words(0, F2 + 4), is_code=CODE)
    assert [(f.how, f.pc) for f in frames] == [("pc", F0), ("lr", F1 + 4), ("fp", F2 + 4)]


def test_a_leafs_own_fp_does_not_invent_a_caller():
    # leaf_locals under -fno-omit-frame-pointer: fp points at ITS frame, [fp] = the caller's fp (a stack address, not code)
    regs = {"pc": F0, "sp": SP, "lr": F1 + 4, "r11": SP + 4, "cpsr": 0x10}
    frames = unwind(regs, words(0, SP + 0x100), is_code=CODE)
    assert [f.how for f in frames] == ["pc", "lr"]


def test_sp_must_increase_on_every_step():
    # frame 0's saved fp points BELOW its own frame (SP+4): that step would move sp down to SP+8, so the walk stops after frame 1
    regs = {"pc": F0, "sp": SP, "r11": SP + 0x14, "cpsr": 0x10}
    stack = words(0, F2 + 4, 0, 0, SP + 4, F1 + 4)
    frames = unwind(regs, stack, is_code=CODE)
    assert [(f.how, f.pc) for f in frames] == [("pc", F0), ("fp", F1 + 4)]


def test_the_walk_is_capped_at_32_frames():
    regs, stack = fp_stack(100)
    assert len(unwind(regs, stack, is_code=CODE)) == MAX_FRAMES
    assert len(unwind(regs, stack, is_code=CODE, max_frames=5)) == 5


def test_a_loop_in_the_chain_stops_the_walk():
    # the saved fp points back at the frame itself
    regs = {"pc": F0, "sp": SP, "r11": SP + 4, "cpsr": 0x10}
    frames = unwind(regs, words(SP + 4, F1 + 4), is_code=CODE)
    assert len(frames) == 2


def test_a_word_outside_the_buffer_ends_the_walk_and_is_never_read():
    regs = {"pc": F0, "sp": SP, "r11": SP + 0x4000, "cpsr": 0x10}  # fp far above what was read
    assert [f.how for f in unwind(regs, words(0, F1 + 4))] == ["pc"]


def test_a_return_address_outside_the_text_ends_the_chain():
    regs = {"pc": F0, "sp": SP, "r11": SP + 4, "cpsr": 0x10}
    assert len(unwind(regs, words(0, 0x12345678), is_code=CODE)) == 1


def test_guessed_frames_when_nothing_else_works():
    regs = {"pc": F0, "sp": SP, "r11": 0, "cpsr": 0x10}
    frames = unwind(regs, words(5, F1 + 4, 7, F2 + 8), is_code=CODE)
    assert [f.how for f in frames] == ["pc", "guessed", "guessed"]
    assert [f.pc for f in frames[1:]] == [F1 + 4, F2 + 8]


def cfi_elf() -> bytes:
    return build_elf(text=b"\x00" * 0x400, frames=[Frame(F0, 0x40), Frame(F1, 0x40)])


def test_cfi_index_decodes_the_fdes():
    index = CfiIndex.from_elf(cfi_elf())
    assert len(index) == 2
    assert index.row(F0 + 2).cfa_offset == 0  # before the push
    row = index.row(F0 + 8)
    assert (row.cfa_reg, row.cfa_offset) == (13, 8) and row.saved == {11: -8, 14: -4}
    assert index.row(F2) is None


def test_cfi_unwinds_a_frame_with_no_frame_pointer():
    # in F1 after its push: CFA = sp + 8, saved fp at CFA-8 = sp, saved lr at CFA-4 = sp+4; r11 is garbage
    cfi = CfiIndex.from_elf(cfi_elf())
    regs = {"pc": F1 + 8, "sp": SP, "r11": 0xDEAD, "cpsr": 0x10}
    stack = words(0, F0 + 0x14)  # saved fp, saved lr
    frames = unwind(regs, stack, cfi=cfi, is_code=CODE)
    assert [f.how for f in frames] == ["pc", "cfi"] and frames[1].pc == F0 + 0x14


def test_cfi_chain_of_two_then_a_plain_end():
    cfi = CfiIndex.from_elf(cfi_elf())
    regs = {"pc": F1 + 8, "sp": SP, "cpsr": 0x10}
    # F1's frame (CFA SP+8) returns into F0+0x14 whose frame (CFA SP+16) returns to a non-code word
    stack = words(0, F0 + 0x14, 0, 0x7)
    frames = unwind(regs, stack, cfi=cfi, is_code=CODE)
    assert [f.pc for f in frames] == [F1 + 8, F0 + 0x14]


def test_garbage_elf_is_an_empty_index():
    assert len(CfiIndex.from_elf(b"not an elf")) == 0


def test_frame_hook_describes_the_stop_thread():
    regs, stack = fp_stack(2)

    class Stop:
        thread = "p1.2"

    hook = frame_hook(lambda a: f"{a:#x}", is_code=CODE)
    lines = hook(Stop(), [{"id": "p1.2", "registers": regs, "stack": stack.hex()}])
    assert lines[0] == f"{regs['pc']:#x}" and len(lines) == 3
    assert lines[1].endswith(" [fp]") and not lines[0].endswith("]")


def test_a_frameless_leaf_at_frame_0_keeps_its_caller():
    # pc = F0+2: CFA = sp+0 (before the push), so the step keeps sp; the caller in lr must still be shown
    cfi = CfiIndex.from_elf(cfi_elf())
    regs = {"pc": F0 + 2, "sp": SP, "lr": F1 + 0x14, "cpsr": 0x10}
    frames = unwind(regs, words(0, 0, 0, 0), cfi=cfi, is_code=CODE)
    assert [f.pc for f in frames][:2] == [F0 + 2, F1 + 0x14] and frames[1].how == "cfi"


def test_a_cfi_frame_after_an_lr_step_is_not_marked_cfi():
    # the stop is in F2 (no FDE) and sp is not corrected by the [lr] step: F1's row then reads the stop's own saved r5 as a return address
    cfi = CfiIndex.from_elf(cfi_elf())
    regs = {"pc": F2 + 8, "sp": SP, "lr": F1 + 0x14, "cpsr": 0x10}
    frames = unwind(regs, words(0, F0 + 0x14, 0, 0), cfi=cfi, is_code=CODE)
    assert frames[1].how == "lr"
    assert len(frames) >= 3 and frames[2].pc == F0 + 0x14 and frames[2].how != "cfi"
