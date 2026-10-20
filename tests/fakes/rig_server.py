"""``python -m tests.fakes.rig_server``: lane V's Rosalina menu model (``make_screen_rig``) served over stdio.

The real gate, the real ``Screens`` and the real registry run in this process; the guard, GDB and SD card are the
menu model's fakes on a virtual clock (tests/fakes/screens.py). The state dir comes from ``THREEDS_MCP_STATE_DIR``.

One extra LOCAL tool, ``n3ds_t_world(knob)``, turns the model's test knobs from the client:

* ``freeze``: the shot file never appears and the app stops counting from the first combo packet (the macro
  ends UNKNOWN and latches);
* ``slow``: every guard play takes 0.4 s of real time (so a second call can queue behind a macro);
* ``lease5``: the guard reports 5 s of lease left;
* ``count``: changes nothing; every answer reports the plays and latch calls so far.

``THREEDS_MCP_RIG_FULL_SIZE=1`` gives the model full-size noisy screens (400x240 top, 320x240 bottom, the 3D
slider up) for the reply-size measurement.
"""

from __future__ import annotations

import logging
import os
import random
import sys

import anyio

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.screens.image import make_test_bmp
from threeds_mcp.server.results import Reason, ToolResult, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

FULL_SIZE_ENV = "THREEDS_MCP_RIG_FULL_SIZE"


def noise(width: int, height: int, seed: int) -> bytes:
    """A BMP of random pixels: the worst case for PNG compression."""
    rng = random.Random(seed)
    return make_test_bmp(width, height, lambda x, y: (rng.randrange(256), rng.randrange(256), rng.randrange(256)))


def build() -> object:
    """The served registry's MCP server, with the knob tool added."""
    full = os.environ.get(FULL_SIZE_ENV) == "1"
    rig = make_screen_rig(state_dir(), slider_up=full)
    if full:
        rig.world.top_img = noise(400, 240, 1)
        rig.world.bot_img = noise(320, 240, 2)

    async def freeze(guard: object, number: int) -> None:
        if number == 1:
            rig.world.app_in_front = False

    async def n3ds_t_world(knob: str) -> ToolResult:
        """Test only: turn a knob of the menu model (freeze, slow, lease5, count)."""
        if knob == "freeze":
            rig.world.visible = lambda path: None  # type: ignore[method-assign]
            rig.guard.on_play = freeze
        elif knob == "slow":
            rig.guard.play_s = 0.4
        elif knob == "lease5":
            rig.guard.lease_s = 5.0
        elif knob != "count":
            return refused(Reason.BAD_ARGUMENT, f"unknown knob {knob}")
        return ok(knob, plays=len(rig.guard.plays), latch_calls=list(rig.guard.latch_calls))

    registry = rig.harness.registry  # type: ignore[attr-defined]
    registry.add(ToolSpec("n3ds_t_world", n3ds_t_world, Kind.LOCAL, n3ds_t_world.__doc__ or ""))
    return registry.build_mcp()


def main() -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="rig-server: %(levelname)s %(message)s")
    server = build()
    anyio.run(server.run_stdio_async)  # type: ignore[attr-defined]
    return 0


if __name__ == "__main__":
    sys.exit(main())
