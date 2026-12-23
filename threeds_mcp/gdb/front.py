"""The front proof: is the app in front and its frame counter moving? (AT1a; used by the hold tool and the app tests.)

Three small steps over a connected ``GdbClient``: read the boot file once (``boot_and_start``), read the manifest's frame
word (``read_frame``), and compare two reads a short gap apart (``advancing``). Errors from the client pass through
unchanged: a caller decides what an unreadable counter means (the UNKNOWN latch is never weakened here).
"""

from __future__ import annotations

import anyio

from threeds_mcp.gdb.bootinfo import BootBlock
from threeds_mcp.gdb.client import GdbClient
from threeds_mcp.gdb.proof import G_FRAME_GAP_S
from threeds_mcp.manifests.boot import BootError, parse_boot_text
from threeds_mcp.server.results import Reason, Refused

FRAME_WORD_BYTES = 4  # the frame counter is a little-endian u32


async def boot_and_start(client: GdbClient, app: str) -> tuple[BootBlock, int | None]:
    """The last boot block of ``app`` and its ``start_ms`` (None when the block has none): one read of the boot file.

    ``BootBlock`` of the gdb layer carries no ``start_ms``, so the text is parsed again by the manifests parser; a
    ``BootError`` there gives None, not an exception. Two parsers read one text, so a torn newest block, a doubled key or a line
    without ``=`` can give a block from one and ``None`` from the other: a caller treats ``None`` as "not proven", never as
    "unchanged".
    """
    boot, text = await client.read_boot(app)
    try:
        start_ms = parse_boot_text(text).start_ms
    except BootError:
        start_ms = None
    return boot, start_ms


async def read_frame(client: GdbClient, app: str, boot: BootBlock) -> int:
    """The app's frame counter (4 bytes at its manifest ``frame_symbol``, little-endian).

    Raises ``Refused(BAD_ARGUMENT)`` naming the missing key when the manifest has no ``frame_symbol`` or declares no
    size for it; other errors come from ``client.read_symbol_span`` unchanged.
    """
    manifest = client.resolve_target(app)
    symbol = manifest.frame_symbol
    if not symbol:
        raise Refused(Reason.BAD_ARGUMENT, f"{app}: the manifest has no frame_symbol, so the frame counter cannot be read")
    declared = next((spec for spec in getattr(manifest, "symbols", ()) if spec.name == symbol), None)
    if declared is None or not declared.size:
        raise Refused(Reason.BAD_ARGUMENT, f"{app}: frame_symbol {symbol!r} has no declared size in the manifest's symbols")
    data = await client.read_symbol_span(app, symbol, 0, FRAME_WORD_BYTES, boot=boot)
    return int.from_bytes(data, "little")


async def advancing(client: GdbClient, app: str, boot: BootBlock, gap_s: float = G_FRAME_GAP_S) -> bool:
    """True when two frame reads ``gap_s`` seconds apart differ.

    False means only "no new frame within about ``gap_s``": a loading pause gives it too, so one False is not proof that the app is
    gone. True is also given when the app restarted between the two reads: a caller that needs the same run compares the process id
    and ``start_ms`` as well.
    """
    first = await read_frame(client, app, boot)
    await anyio.sleep(gap_s)
    return first != await read_frame(client, app, boot)
