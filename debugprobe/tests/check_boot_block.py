# SPDX-License-Identifier: GPL-3.0-or-later
"""The boot block the C probe appends (build/boot_block.txt, written by test_core) must parse with the server's own
parser (threeds_mcp.manifests.boot), so that `_boot` accepts an app that lets the probe write its block (plan v3 3.8)."""
import pathlib
import sys

here = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent.parent))
from threeds_mcp.manifests.boot import parse_boot_text  # noqa: E402

text = (here / "build" / "boot_block.txt").read_text()
block = parse_boot_text(text)
assert block.build_id == "0123456789ab+probe", block
assert block.addresses["mcpprobe_build_id"] == 0x00300000, block
assert block.addresses["mcpprobe_mailbox"] == 0x00310000, block
print("    boot block parses with threeds_mcp.manifests.boot: build_id", block.build_id)
