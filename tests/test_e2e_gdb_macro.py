"""PLAN 3.10: lane V's screenshot macro on lane G's REAL ``GdbClient``, against the socket-level fake of Luma's GDB
stub. The stub's memory follows the Rosalina menu model (``g_frame`` stops while the menu is open, ``g_shot`` counts
finished shots), so the macro's closed check runs over real RSP packets: attach, ``m``, detach."""

from __future__ import annotations

import struct

import pytest

from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import FakeRspStub
from tests.fakes.manifests import boot_text
from tests.fakes.screens import MenuConsole, ModelClock, make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.client import GdbClient

pytestmark = pytest.mark.anyio

FRAME, SHOT, BUILD = 0x100000, 0x100010, 0x110000
PARAMS = "[params]\nhalt_budget_s = 0.5\nrsp_rtt_p99_s = 0.05\nrsp_timeout_s = 1.0\n"  # loopback round trips


class MenuStub(FakeRspStub):
    """Luma's stub whose ``g_frame`` / ``g_ms`` / ``g_shot`` words come from the menu model at the model's time."""

    def __init__(self, world: MenuConsole, clock: ModelClock) -> None:
        super().__init__()
        self.world, self.clock = world, clock
        self.memory[BUILD] = b"TESTBUILD1\0"
        self.memory[FRAME] = bytes(0x40)  # the area exists; its words are computed below

    def _read(self, address: int, length: int) -> bytes:
        if not FRAME <= address < FRAME + 0x40:
            return super()._read(address, length)
        now = self.clock.mono()
        count, name = self.world.last_shot(now)
        area = bytearray(0x40)
        area[0:8] = struct.pack("<II", self.world.g_frame(now), int(now * 1000) & 0xFFFFFFFF)
        area[0x10:0x14] = struct.pack("<I", 2 * count)
        area[0x14:0x3C] = name.encode().ljust(40, b"\0")[:40]
        offset = address - FRAME
        if offset + length > len(area):
            return b"E14"
        return bytes(area[offset : offset + length]).hex().encode()


async def wired(stub: MenuStub, rig) -> GdbClient:
    rig.files.files[BOOT_PATH] = boot_text("TESTBUILD1", g_frame=FRAME, g_ms=FRAME + 4, g_shot=SHOT,
                                           g_build_id=BUILD).encode()  # fmt: skip
    client = GdbClient(host="127.0.0.1", port=stub.port, calibration=rig.rig.console.calibration,
                       manifests=rig.rig.manifests, files=rig.files, clock=rig.clock, run=rig.rig.run)  # fmt: skip
    rig.rig.console.gdb = client
    return client


async def test_the_screenshot_macro_runs_on_the_real_gdb_client(isolated_env):
    rig = make_screen_rig(state_dir(), calibration_extra=PARAMS)
    stub = MenuStub(rig.world, rig.clock)
    async with stub.serving():
        await wired(stub, rig)
        context = await rig.text("n3ds_context", name="test_app")
        shot = await rig.text("n3ds_screenshot", which="both")
    assert context.startswith("OK") and "g_frame" in context, context
    assert shot.startswith("OK"), shot
    assert rig.world.state == "closed" and rig.guard.latch_calls == []
    assert stub.sent("vAttach") and stub.sent("m") and stub.count("detach") >= 1  # real RSP traffic
    assert stub.attached is None  # nothing left halted


async def test_a_frozen_app_on_the_real_gdb_client_latches(isolated_env):
    rig = make_screen_rig(state_dir(), calibration_extra=PARAMS)
    stub = MenuStub(rig.world, rig.clock)
    async with stub.serving():
        await wired(stub, rig)
        assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
        rig.world.visible = lambda path: None  # type: ignore[method-assign]  # the shot never appears

        async def freeze(guard, number):
            if number == 1:
                rig.world.app_in_front = False  # g_frame stays at 0 from the first combo packet on

        rig.guard.on_play = freeze
        shot = await rig.text("n3ds_screenshot")
    assert shot.startswith("LATCH SET"), shot
    assert rig.guard.latch_calls and stub.attached is None
