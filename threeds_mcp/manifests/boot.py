"""The test app's ``boot.txt``: the LAST COMPLETE block names the running build.

The app appends one block per start: ``key=value`` lines ended by a blank line. Only newline-terminated
lines count and a block counts only once its blank line is there. A torn NEWEST block (a write cut off by a
crash or read mid-append: a partial line, or lines with no blank line yet) means there is NO block: an older
build's addresses must never pair with a newer binary (W1-14; the same rule as lane G's G21).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_TAIL_BYTES = 64 * 1024
MAX_LINE = 200
_HEX = re.compile(r"(0[xX])?[0-9a-fA-F]{1,8}")
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")


NO_BLOCK = "boot.txt has no complete block (an incomplete newest block counts as none)"


class BootError(ValueError):
    """``boot.txt`` has no usable complete block; the text says why (fixed wording)."""


@dataclass(frozen=True)
class BootBlock:
    """One block: the build id and ``symbol -> runtime address`` (from the ``<symbol>_addr`` lines)."""

    build_id: str
    addresses: dict[str, int] = field(default_factory=dict)
    start_ms: int | None = None


def _printable(text: str) -> bool:
    return all(0x20 <= ord(char) < 0x7F for char in text)


def parse_boot_text(text: str) -> BootBlock:
    """Return the last complete block of ``text`` or raise :class:`BootError`."""
    if len(text) > MAX_TAIL_BYTES:
        text = text[-MAX_TAIL_BYTES:]
        text = text[text.find("\n") + 1 :]  # drop the cut-off first line
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")  # the last element is "" when the text ends with a newline, else a partial line
    if lines[-1] != "":
        raise BootError(NO_BLOCK)  # a partial line: the newest block is torn
    groups: list[list[str]] = [[]]
    for line in lines[:-1]:
        if line.strip() == "":
            if groups[-1]:
                groups.append([])
        else:
            groups[-1].append(line)
    if groups[-1]:
        raise BootError(NO_BLOCK)  # lines with no blank line after them yet: the newest block is torn
    groups.pop()
    if not groups:
        raise BootError(NO_BLOCK)
    return _block(groups[-1])


def _block(lines: list[str]) -> BootBlock:
    build_id = ""
    start_ms: int | None = None
    addresses: dict[str, int] = {}
    seen: set[str] = set()
    for line in lines:
        if len(line) > MAX_LINE:
            raise BootError("boot.txt block has an over-long line")
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not _KEY.fullmatch(key) or not _printable(value):
            raise BootError("boot.txt block has a malformed line")
        if key in seen:
            raise BootError("boot.txt block repeats a key")
        seen.add(key)
        if key == "build_id":
            if not 1 <= len(value) <= 64 or " " in value:
                raise BootError("boot.txt build_id is not 1 to 64 characters without spaces")
            build_id = value
        elif key == "start_ms":
            if not value.isdigit() or len(value) > 18:
                raise BootError("boot.txt start_ms is not a number")
            start_ms = int(value)
        elif key.endswith("_addr"):
            if not _HEX.fullmatch(value):
                raise BootError("boot.txt has an address that is not hex")
            addresses[key[: -len("_addr")]] = int(value, 16)
    if not build_id:
        raise BootError("boot.txt block has no build_id")
    return BootBlock(build_id, addresses, start_ms)
