"""C1-B (bug 6): the stopped-app latch texts name the power button, not only Luma's crash screen (row 8w was a power-off)."""

from __future__ import annotations

import anyio
import pytest

from threeds_mcp.server.fixlines import FIX_LINES, MAX_LINE_CHARS
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio


async def test_loss_text_names_power_and_not_rosalina_reboot(tmp_path) -> None:
    from tests.catch_support import catch_rig

    async with catch_rig(tmp_path) as rig:  # stopped at entry
        await rig.stub.drop_socket()
        with anyio.fail_after(4):
            while not rig.latches:
                await anyio.sleep(0.02)
        text = rig.latches[0][1]
        assert "crash screen" in text and "power" in text and "not Rosalina's Reboot" in text


def test_lost_stopped_fix_line_names_the_power_button() -> None:
    line = FIX_LINES[Reason.CATCH_LOST_STOPPED][0]
    assert "power" in line and "Rosalina" in line and "crash screen" in line
    assert len(line) <= MAX_LINE_CHARS and line.endswith(".")


def test_stopped_fix_line_names_each_exit() -> None:
    line = FIX_LINES[Reason.CATCH_STOPPED][0]
    assert "svcBreak" in line and "n3ds_continue" in line and "n3ds_catch_end" in line
    assert "n3ds_step_over_break" in line and "kill_if_stopped" in line and "power" in line
    assert len(line) <= MAX_LINE_CHARS and line.endswith(".")
