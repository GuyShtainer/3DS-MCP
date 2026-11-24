"""The step-over decoder (KIT-PLAN 2.K6, SO2): the next address after one instruction, or a refusal. Pure; the encodings are the contract."""

from __future__ import annotations

import pytest

from threeds_mcp.gdb.armnext import Next, Refuse, next_after

PC = 0x100000
THUMB = 0x20  # CPSR T bit
ARM_CPSR = 0x60000010


def arm(word: int) -> Next | Refuse:
    return next_after(PC, ARM_CPSR, word.to_bytes(4, "little"))


def thumb(hw1: int, hw2: int | None = None, cpsr: int = 0x60000030) -> Next | Refuse:
    raw = hw1.to_bytes(2, "little") + (hw2 if hw2 is not None else 0).to_bytes(2, "little")
    return next_after(PC, cpsr, raw)


@pytest.mark.parametrize("word", [0xE92D4010, 0xE3A00001, 0xE59F0008, 0x03A00001])  # push, mov, ldr r0,[pc,#8], moveq (plain either way)
def test_arm_plain_next_is_pc_plus_4(word) -> None:
    assert arm(word) == Next(PC + 4, False)


def test_arm_b_bl_target() -> None:
    assert arm(0xEB000000) == Next(PC + 8, False)
    assert arm(0xEA000001) == Next(PC + 12, False)
    assert arm(0xEBFFFFFD) == Next(PC + 8 - 12, False)


def test_arm_blx_imm_target_is_thumb() -> None:
    assert arm(0xFA000000) == Next(PC + 8, True)
    assert arm(0xFB000000) == Next(PC + 8 + 2, True)  # H set


@pytest.mark.parametrize("word", [0xE8BD8010, 0xE49DF004, 0xE12FFF1E, 0xE12FFF33, 0xE1A0F00E, 0xE08FF100, 0x0A000000, 0xEF000000,
                                  0xE1200070, 0xE7F000F0, 0xF57FF05F, 0xE590F000, 0xE0F0F000])
def test_arm_pc_writers_refused(word) -> None:
    assert isinstance(arm(word), Refuse)


def test_arm_short_read_refused() -> None:
    assert isinstance(next_after(PC, ARM_CPSR, b"\x00\x00"), Refuse)


def test_thumb_width_16_and_32() -> None:
    assert thumb(0xB510) == Next(PC + 2, True)  # push {r4, lr}
    assert thumb(0xF000, 0xF800) == Next(PC + 4, True)  # bl, a prefix and its suffix
    assert thumb(0x2001) == Next(PC + 2, True)  # movs r0, #1


def test_thumb_branch_targets() -> None:
    assert thumb(0xF000, 0xF800) == Next(PC + 4, True)  # bl
    assert thumb(0xF000, 0xE800) == Next(PC + 4, False)  # blx: Align(pc+4, 4), ARM
    assert thumb(0xE001) == Next(PC + 6, True)  # b


def test_thumb_blx_aligns_pc() -> None:
    # at a pc that is 2 mod 4, Align(pc+4, 4) rounds down
    assert next_after(PC + 2, 0x30, (0xF000).to_bytes(2, "little") + (0xE800).to_bytes(2, "little")) == Next(PC + 4, False)


@pytest.mark.parametrize(("hw1", "hw2"), [(0xBD10, None), (0x4770, None), (0x4798, None), (0x46F7, None), (0x4487, None), (0xB100, None),
                                          (0xD000, None), (0xDF00, None), (0xBF08, None), (0xF000, 0x8000), (0xF85D, 0xFB04), (0xE8BD, 0x8010),
                                          (0xE8DF, 0xF000), (0xBE00, None), (0xEA4F, 0x0F00),
                                          (0xF000, 0xB800), (0xF000, 0x0000), (0xF000, 0xE801)])
def test_thumb_pc_writers_refused(hw1, hw2) -> None:
    assert isinstance(thumb(hw1, hw2), Refuse)


def test_inside_it_block_refused() -> None:
    assert isinstance(thumb(0x2001, cpsr=0x60000030 | (1 << 25)), Refuse)
    assert isinstance(thumb(0x2001, cpsr=0x60000030 | (1 << 12)), Refuse)
    assert thumb(0x2001) == Next(PC + 2, True)


def test_branch_to_self_refused() -> None:
    assert isinstance(arm(0xEAFFFFFE), Refuse)
    assert isinstance(thumb(0xE7FE), Refuse)
    assert isinstance(thumb(0xF7FF, 0xFFFE), Refuse)  # bl . (offset -4)


def test_thumb_short_read_refused() -> None:
    assert isinstance(next_after(PC, 0x30, b"\x00"), Refuse)
    assert isinstance(next_after(PC, 0x30, (0xE92D).to_bytes(2, "little")), Refuse)  # 32-bit with 2 bytes left


@pytest.mark.parametrize(("hw1", "hw2"), [(0xF800, 0x0000), (0xFA00, 0x1234), (0xFC00, 0x0000), (0xFFFF, 0xFFFF),  # a lone BL suffix (S2)
                                          (0xE800, 0x0000), (0xEA00, 0x0000), (0xEC00, 0x0000), (0xEFFF, 0x0000),  # a lone BLX suffix
                                          (0xE92D, 0x4FF0)])  # no Thumb-2 on ARMv6K: push.w is not an instruction here
def test_thumb_lone_suffix_refused(hw1, hw2) -> None:
    assert isinstance(thumb(hw1, hw2), Refuse)


def test_thumb_blx_suffix_with_h_set_refused() -> None:  # T12: bit 0 of a BLX suffix must be 0
    assert isinstance(thumb(0xF000, 0xE801), Refuse)


def test_thumb_prefix_short_read_refused() -> None:
    assert isinstance(next_after(PC, 0x30, (0xF000).to_bytes(2, "little")), Refuse)


def test_thumb_hi_register_add_to_a_low_register_is_plain() -> None:  # T9b: add r7, r0 (0x4407) writes r7, not the PC
    assert thumb(0x4407) == Next(PC + 2, True)


@pytest.mark.parametrize("word", [0xE00F0190, 0xE0CF0190, 0xE70F0113, 0xE1C0E0D0, 0xE49F0004, 0xE8BF0001, 0xE1FF00B2, 0xE0DF00B2,
                                  0xE53F0004, 0xE5BF0004])
def test_arm_more_pc_writers_refused(word) -> None:
    """A9 mul with Rd = PC; smull-class; A10 smlad with Rd = PC; A12 ldrd lr; N4 writeback with Rn = PC (ldr post-index, ldm !, ldrh ! , ldrh post, ldr ! with a negative offset, ldr !)."""
    assert isinstance(arm(word), Refuse)


@pytest.mark.parametrize("word", [0xE6EF0070, 0xE6BF0F30, 0xE6FF0070, 0xE59F0008, 0xE1DF00B4])
def test_arm_extend_and_pc_relative_loads_are_plain(word) -> None:
    """N5: uxtb, rev, uxth (Rn = 1111 means no add) and a PC-relative load without writeback are not PC writers. 0xE1DF00B4 is ldrh r0, [pc, #4]."""
    assert arm(word) == Next(PC + 4, False)
