"""R7 (review N6): a catch tool's reply never carries a hex run longer than 16 bytes.

K1-B's tools call `assert_no_raw_bytes` on every reply they build; the fixture
test shows the check itself fails on a 32-byte run.
"""
from __future__ import annotations

import re

import pytest

MAX_BYTES = 16
_RUN = re.compile(r"(?:[0-9a-fA-F]{2}[ :,]?){%d,}" % (MAX_BYTES + 1))


def longest_hex_run(text: str) -> int:
    best = 0
    for m in _RUN.finditer(text):
        best = max(best, len(re.findall(r"[0-9a-fA-F]{2}", m.group(0))))
    return best


def assert_no_raw_bytes(text: str) -> None:
    n = longest_hex_run(text)
    assert n <= MAX_BYTES, f"reply carries a {n}-byte hex run"


def test_a_short_reply_passes():
    assert_no_raw_bytes("pc=0x0010a2c4 sp=0x0fffff00 bytes 01 02 03 04")


def test_sixteen_bytes_pass():
    assert_no_raw_bytes(" ".join(["ab"] * 16))


def test_a_fixture_reply_with_a_32_byte_run_fails():
    with pytest.raises(AssertionError):
        assert_no_raw_bytes("stack: " + "ab" * 32)
