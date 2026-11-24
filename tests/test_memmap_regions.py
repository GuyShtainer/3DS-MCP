"""K6 (rev3, R2.5a): Luma's ``getmemregions`` text is parsed, kept with its permissions and state, marked partial at 477 bytes, and
the catch session's stack clamp uses it where the stub has no ``qXfer:memory-map``."""

from __future__ import annotations

import pytest

from tests.catch_support import STACK_BASE, catch_rig, run_session
from threeds_mcp.gdb.rsp import MEMREGIONS_CUT, MapRegion, RspError, parse_memregions

LINES = "00100000 - 00180000 r-x Code\n00180000 - 001c0000 r-- Code\n001f0000 - 00204000 rw- Private\n"


def test_luma_line_form_parsed() -> None:
    regions, partial = parse_memregions(LINES)
    assert regions[0] == MapRegion("region", 0x100000, 0x80000, "r-x", "Code")
    assert [r.perms for r in regions] == ["r-x", "r--", "rw-"]  # rwx kept
    assert [r.state for r in regions] == ["Code", "Code", "Private"]
    assert regions[2].start + regions[2].length == 0x204000  # the end is exclusive
    assert partial is False


def test_477_byte_reply_is_partial() -> None:
    row = "00100000 - 00180000 r-x Code\n"
    text = row * (MEMREGIONS_CUT // len(row) + 1)
    assert len(text) >= MEMREGIONS_CUT
    regions, partial = parse_memregions(text[:MEMREGIONS_CUT])  # cut inside a row: the half row is dropped, what parsed is kept
    assert partial is True and regions and all(r.state == "Code" for r in regions)
    _, short = parse_memregions(row * 3)
    assert short is False


@pytest.mark.parametrize("text", ["junk\n", "00100000 - 00180000 r-x\n", "0010 - 0018 r-x Code\n", "00200000 - 00100000 r-x Code\n",
                                  "00100000 - 00180000 rwz Code\n"])
def test_other_shapes_raise(text: str) -> None:
    with pytest.raises(RspError):
        parse_memregions(text)


@pytest.mark.anyio
async def test_stack_clamp_uses_parsed_end(tmp_path) -> None:
    """With no qXfer map the stack end is the parsed mapping's end; the first answer is cached for the stop."""
    async with catch_rig(tmp_path) as rig:
        rig.stub.regions_text = "001f0000 - 00200800 rw- Private\n"
        await run_session(rig)
        end = await rig.session.mapping_end(STACK_BASE)
        assert end == 0x200800
        found = await rig.session.memory_regions()
        assert found is not None and found[1] is False
        before = len(rig.stub.log)
        await rig.session.memory_regions()
        assert len(rig.stub.log) == before  # cached until the next stop


@pytest.mark.anyio
async def test_no_answer_is_none(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        assert await rig.session.mapping_end(STACK_BASE) is None
        assert await rig.session.memory_regions() is None


def test_unknown_perms_row_kept() -> None:
    """N2: Luma prints ``???`` for a permission it does not know; the row is kept, not dropped."""
    regions, _ = parse_memregions("00100000 - 00180000 ??? Code\n")
    assert [(r.start, r.perms) for r in regions] == [(0x100000, "???")]


def test_fake_cut_is_whole_lines() -> None:
    """N1: Luma stops between whole lines once the text holds 477 bytes, so a reply is whole lines of at most 511 bytes."""
    import asyncio

    from tests.fakes.gdb import FakeRspStub

    stub = FakeRspStub()
    row = "00100000 - 00180000 r-x Code\n"
    stub.regions_text, stub.regions_cut = row * 30, True
    reply, _held = asyncio.run(stub._answer(None, b"qRcmd,6765746d656d726567696f6e73", None))  # noqa: SLF001 - the fake's own answer
    text = bytes.fromhex(reply.decode()).decode()
    assert text.endswith("\n") and len(text) % len(row) == 0 and MEMREGIONS_CUT <= len(text) <= 511
    regions, partial = parse_memregions(text)
    assert len(regions) == len(text) // len(row) and partial is True
