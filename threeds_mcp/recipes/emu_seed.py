"""The emulator half's SD seed for a K9b script (K13 follow-up F2, review B3).

The test app (``testapp/source/kitrun.c``) plays a script on the emulator when a flag file sits next to it in the SD seed:
it loads the script file through ``mcpprobe_script_from_file``. The script is a version-2 file with the ring-freeze flag, so
the emulator's frame ring stops at the script's last frame, as the console's does. Paths are relative to the SD root.
"""

from __future__ import annotations

import struct
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from threeds_mcp.appprobe.request import SCRIPT_FRAME_BYTES, SCRIPT_HEADER_BYTES, SCRIPT_HEADER_V2_BYTES, check_script, encode_script

SEED_SCRIPT_PATH = "3ds-mcp/testapp/kit-script.bin"  # the C reads sdmc:/3ds-mcp/testapp/kit-script.bin
SEED_FLAG_PATH = "3ds-mcp/testapp/kit-script.flag"  # its presence turns the load on
_FRAME = struct.Struct("<IHHhhI")
APP_SCRIPT_FRAMES = 36000  # MCPPROBE_SCRIPT_FRAMES (debugprobe/include/mcpprobe_cfg.h): the C refuses a longer script, only kit.log says so
SCRIPT_WAIT_FRAMES = 600  # KIT_SCRIPT_WAIT_FRAMES (testapp/core/kitcmd.h): the app loads the script this late when no plant came
BOOT_SLACK_FRAMES = 120  # the app's own start-up before its first frame loop (S4): the job runs this far past the script


def seed_files(script: bytes) -> dict[str, bytes]:
    """The seed's script file and flag file for a good K9b script file (v1 or v2); ``ValueError`` for a bad one.
    The script is re-encoded as v2 with the freeze flag and start tick 0 (start at the next scan)."""
    data = bytes(script)
    frames = check_script(data)
    head = SCRIPT_HEADER_BYTES if data[4:8] == b"\x01\x00\x00\x00" else SCRIPT_HEADER_V2_BYTES
    rows = [_FRAME.unpack_from(data, head + i * SCRIPT_FRAME_BYTES)[:5] for i in range(frames)]
    return {SEED_SCRIPT_PATH: encode_script(rows, freeze=True), SEED_FLAG_PATH: b"1\n"}


def script_frames(script: bytes) -> int:
    """The frame count of a good K9b script file; ``ValueError`` for a bad one or one the test app's script buffer cannot hold (N8)."""
    frames = check_script(bytes(script))
    if frames > APP_SCRIPT_FRAMES:
        raise ValueError(f"the script has {frames} frames; the test app holds {APP_SCRIPT_FRAMES}")
    return frames


def run_frames(seed: Mapping[str, bytes], plant_hold: int) -> int:
    """The least number of frames the emulator job must run so that it cannot end before the seeded script does (S5 a): the wait
    (or the plant's chord hold, when a plant is in the args), the app's start-up slack and the script's own frames. 0 = no script."""
    script = seed.get(SEED_SCRIPT_PATH)
    if script is None:
        return 0
    lead = plant_hold if plant_hold else SCRIPT_WAIT_FRAMES
    return lead + BOOT_SLACK_FRAMES + script_frames(script)


class UnresolvedRecipe(ValueError):
    """The recipe could not be resolved for the seed (an undeclared input, say): the caller's argument is wrong, not the emulator."""


def script_seed(resolve: Callable[[str, Mapping[str, str]], Any], read: Callable[[str], bytes] = lambda path: Path(path).read_bytes()
                ) -> Callable[[str, Mapping[str, str]], dict[str, bytes]]:
    """The adapter ``batch_factory(seed_files=...)`` wants (N8): ``(recipe, args)`` to the seed files of the recipe's ``script`` step.
    ``resolve`` is the K7-3 seam (a ``Plan``; anything else, a refusal, raises ``ValueError`` naming why: never a silent empty seed). ``read`` gets the same
    file path the console's ``n3ds_probe_script`` is sent. No script step gives ``{}``; a bad or oversize script raises ``ValueError``,
    an unreadable file ``OSError``."""

    def seed(recipe: str, args: Mapping[str, str]) -> dict[str, bytes]:
        plan = resolve(recipe, args)
        if not hasattr(plan, "steps"):  # B2: a recipe that could not be resolved is a named failure, never "no script"
            why = str(getattr(plan, "text", "") or "the recipe could not be resolved")
            raise UnresolvedRecipe(f"the recipe could not be resolved for the seed: {why[:100]}")
        for planned in getattr(plan, "steps", ()):
            for call in planned.calls:
                if call.tool == "n3ds_probe_script":
                    data = read(str(call.args["file"]))
                    script_frames(data)
                    return seed_files(data)
        return {}

    return seed
