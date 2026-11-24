"""The reply filter of R7: a catch tool's reply never carries a hex run longer than 16 bytes (KIT-PLAN R7, review K1-A N7).

K1-B's tools call ``check_no_raw_bytes`` on every reply text they build. A run is hex words joined by whitespace, colons, commas, quotes or brackets;
a word may carry a ``0x`` prefix (``0x01020304 0x05060708 ...``), and the prefix is not a byte. Bytes are counted as hex digits
over two, so a run of ``0x`` words is measured by its digits, not by how many words it has.
"""

from __future__ import annotations

import re

MAX_BYTES = 16
_WORD = r"(?:0[xX])?[0-9a-fA-F]{2,}"
_SEP = r"[\s:,\"'\[\]]+"  # N-K1-1: spaces, newlines, colons, commas, quotes and brackets (a JSON list or a joined text) all join words
_RUN = re.compile(rf"{_WORD}(?:{_SEP}{_WORD})*")
_DIGITS = re.compile(r"(?<![0-9a-zA-Z])0[xX]|[0-9a-fA-F]")


class RawBytesInReply(ValueError):
    """A reply text holds a hex run longer than ``MAX_BYTES`` bytes."""


def longest_hex_run(text: str) -> int:
    """The most bytes in one run of hex words in ``text`` (digits over two, ``0x`` prefixes not counted)."""
    best = 0
    for match in _RUN.finditer(text):
        digits = sum(1 for token in _DIGITS.findall(match.group(0)) if len(token) == 1)
        best = max(best, digits // 2)
    return best


def check_no_raw_bytes(text: str) -> None:
    """Raise ``RawBytesInReply`` when ``text`` holds a hex run over ``MAX_BYTES`` bytes."""
    n = longest_hex_run(text)
    if n > MAX_BYTES:
        raise RawBytesInReply(f"a reply carries a {n}-byte hex run")
