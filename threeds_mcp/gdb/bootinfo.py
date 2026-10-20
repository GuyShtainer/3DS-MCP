"""The test app's ``boot.txt``: the LAST block carries the running build's id and symbol addresses.

The app appends one block per start (``build_id=...``, ``start_ms=...``, ``g_frame_addr=...`` ... then a blank line);
the last block is the running build. The older fake format ``build-id: X`` is accepted too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HEX = re.compile(r"^(0x)?[0-9a-fA-F]+$")


@dataclass(frozen=True)
class BootBlock:
    """One ``boot.txt`` block: the build id (or "") and ``symbol -> address``."""

    build_id: str = ""
    addresses: dict[str, int] = field(default_factory=dict)


def complete_lines(text: str) -> str:
    """``text`` cut after its last newline: a last line the app was still writing (torn) is dropped.

    When the dropped line began a new block (a blank line before it), that new block has no complete
    line yet, so the result ends in a blank line and :func:`parse_last_block` returns an empty block
    rather than the previous run's stale one.
    """
    return text[: text.rfind("\n") + 1]


def parse_last_block(text: str) -> BootBlock:
    """Parse the last non-empty block of ``text``, trusting only newline-terminated lines."""
    torn = bool(text) and not text.endswith("\n")
    text = complete_lines(text.replace("\r\n", "\n"))
    if torn and (not text.strip() or text.endswith("\n\n")):
        return BootBlock()
    blocks = [b for b in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if b.strip()]
    if not blocks:
        return BootBlock()
    build_id = ""
    addresses: dict[str, int] = {}
    for line in blocks[-1].splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if key in ("build_id", "build-id"):
            build_id = value
        elif key.endswith("_addr") and _HEX.match(value):
            addresses[key[: -len("_addr")]] = int(value, 16)
    return BootBlock(build_id, addresses)
