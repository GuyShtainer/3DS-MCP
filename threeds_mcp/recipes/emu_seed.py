"""The emulator half's SD seed for a K9b script (K13 follow-up F2, review B3).

The test app (``testapp/source/kitrun.c``) plays a script on the emulator when a flag file sits next to it in the SD seed:
it loads the script file through ``mcpprobe_script_from_file``. The script is a version-2 file with the ring-freeze flag, so
the emulator's frame ring stops at the script's last frame, as the console's does. Paths are relative to the SD root.
"""

from __future__ import annotations

import struct

from threeds_mcp.appprobe.request import SCRIPT_FRAME_BYTES, SCRIPT_HEADER_BYTES, SCRIPT_HEADER_V2_BYTES, check_script, encode_script

SEED_SCRIPT_PATH = "3ds-mcp/testapp/kit-script.bin"  # the C reads sdmc:/3ds-mcp/testapp/kit-script.bin
SEED_FLAG_PATH = "3ds-mcp/testapp/kit-script.flag"  # its presence turns the load on
_FRAME = struct.Struct("<IHHhhI")


def seed_files(script: bytes) -> dict[str, bytes]:
    """The seed's script file and flag file for a good K9b script file (v1 or v2); ``ValueError`` for a bad one.
    The script is re-encoded as v2 with the freeze flag and start tick 0 (start at the next scan)."""
    data = bytes(script)
    frames = check_script(data)
    head = SCRIPT_HEADER_BYTES if data[4:8] == b"\x01\x00\x00\x00" else SCRIPT_HEADER_V2_BYTES
    rows = [_FRAME.unpack_from(data, head + i * SCRIPT_FRAME_BYTES)[:5] for i in range(frames)]
    return {SEED_SCRIPT_PATH: encode_script(rows, freeze=True), SEED_FLAG_PATH: b"1\n"}
