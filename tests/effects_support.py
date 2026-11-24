"""Helpers the effect tests share (R15): a test module never imports another test module's helper."""

from __future__ import annotations

import re

HEX_RUN = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{33,}(?![0-9a-fA-F])")
LABELLED_HASH = re.compile(r"sha256:[0-9a-fA-F]{64}")


def assert_reply_minimal(text: str) -> None:
    """IP8's helper (N5): a reply of an effect tool has no hex run over 32 hex digits, except a labelled ``sha256:`` and 64 digits.
    K19 and K11-L call it on their tools' replies at the largest arguments."""
    stripped = LABELLED_HASH.sub("", text)
    found = HEX_RUN.search(stripped.replace(" ", "").replace("0x", "").replace(":", ""))
    assert found is None, f"a hex run of {len(found.group(0))} digits in a reply"
