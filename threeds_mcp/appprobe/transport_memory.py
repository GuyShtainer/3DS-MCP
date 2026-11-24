"""The memory source (PLAN 3.5): the mailbox read through ``GdbClient.read_symbol_span`` (every ``read`` check, per chunk).

It adds no address and no packet of its own. It reads the 0x100-byte header (the section offsets come from the header,
never from constants), then ``pub`` (the republished snapshot, bracketed by ``pub_done`` / ``pub_begin``; one retry, then
PROBE_TORN) or the log ring (head, data, head again; the ring rule keeps ``[h2 - size + MAX_LINE, h1)`` and drops a
partial first line). The boot block must carry the same boot nonce and ABI as the mailbox (PROBE_NONCE, PROBE_ABI).
"""

from __future__ import annotations

import re
import struct
from typing import Any, Protocol

from threeds_mcp.appprobe.abi import (
    ABI_MAJOR,
    HEADER_BYTES,
    REASON_TORN,
    RING_HEADER_BYTES,
    Header,
    Pub,
    ProbeDecodeError,
    parse_header,
    parse_pub,
    parse_ring_header,
    ring_window,
)
from threeds_mcp.appprobe.service import summarise_counters, summarise_header
from threeds_mcp.appprobe.transport_files import ProbeFailed, decode_failure
from threeds_mcp.server.results import Reason, Refused

MAILBOX = "mcpprobe_mailbox"
_HEX = re.compile(r"(0[xX])?[0-9a-fA-F]{1,8}")


class SpanReader(Protocol):
    """What the memory source needs of ``GdbClient``."""

    def resolve_target(self, target: str) -> Any: ...
    async def read_boot(self, target: str) -> tuple[Any, str]: ...
    async def read_symbol_span(self, target: str, symbol: str, offset: int, length: int, *, boot: Any = None) -> bytes: ...


def boot_fields(text: str) -> dict[str, str]:
    """``key -> value`` of the LAST complete block of a boot file (blocks end with a blank line)."""
    text = text.replace("\r\n", "\n")
    complete = text[: text.rfind("\n\n") + 2] if "\n\n" in text else ""  # a torn newest block counts as none
    blocks = [b for b in re.split(r"\n\s*\n", complete) if b.strip()]
    fields: dict[str, str] = {}
    for line in (blocks[-1].splitlines() if blocks else ()):
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


class MemoryTransport:
    """One call = one boot read, one header read, then the snapshot or the ring."""

    def __init__(self, client: SpanReader) -> None:
        self._client = client
        self._cursors: dict[tuple[str, int], int] = {}  # (target, boot nonce) -> log cursor

    async def _span(self, target: str, boot: Any, offset: int, length: int) -> bytes:
        try:
            return await self._client.read_symbol_span(target, MAILBOX, offset, length, boot=boot)
        except Refused as exc:
            if exc.reason is Reason.BAD_ARGUMENT:  # not declared, outside the regions, or past the symbol: not an accepted region
                raise Refused(Reason.PROBE_ABSENT, f"{MAILBOX} is not an accepted region: {exc.text}") from exc
            raise

    async def _open(self, target: str) -> tuple[Any, Header]:
        """The boot block and the live header, checked against each other (size, nonce, ABI)."""
        boot, text = await self._client.read_boot(target)
        if MAILBOX not in boot.addresses:
            raise Refused(Reason.PROBE_ABSENT, f"the boot block has no {MAILBOX}_addr: the app has no probe in this build")
        fields = boot_fields(text)
        declared = next((d for d in getattr(self._client.resolve_target(target), "symbols", ()) if d.name == MAILBOX), None)
        try:
            header = parse_header(await self._span(target, boot, 0, HEADER_BYTES), expected_total=getattr(declared, "size", None))
        except ProbeDecodeError as exc:
            raise decode_failure(exc, "the mailbox header is unusable") from exc
        abi = fields.get("mcpprobe_abi", "")
        if abi and abi.split(".", 1)[0].isdigit() and int(abi.split(".", 1)[0]) != header.abi_major:
            raise Refused(Reason.PROBE_ABI, f"the boot block says ABI {abi}, the mailbox says {header.abi_major}.{header.abi_minor}")
        nonce = fields.get("mcpprobe_nonce", "")
        if not _HEX.fullmatch(nonce) or int(nonce, 16) != header.boot_nonce:
            raise Refused(Reason.PROBE_NONCE, f"the boot block's mcpprobe_nonce ({nonce or 'absent'}) differs from the mailbox's ({header.boot_nonce:08x}): another boot")
        return boot, header

    async def read_pub(self, target: str) -> Pub:
        """The ``pub`` snapshot, untorn: exactly one retry on TORN (and on nothing else), then PROBE_TORN. A copy whose
        ``step_seq`` is odd (the app is writing the step name) is read once more as well: the same one retry, so the read count
        does not change; if the second copy is odd too it is returned, and the summary reports the name as None (O7)."""
        boot, header = await self._open(target)
        for attempt in (1, 2):
            raw = await self._span(target, boot, header.pub_off, header.pub_bytes)
            try:
                pub = parse_pub(raw, expected_total=header.total_bytes, nonce=header.boot_nonce)
                if attempt == 1 and pub.counters.step_seq is not None and pub.counters.step_seq % 2 == 1:
                    continue
                return pub
            except ProbeDecodeError as exc:
                if exc.reason == REASON_TORN and attempt == 1:
                    continue
                raise decode_failure(exc, "the pub snapshot is unusable") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def status(self, target: str) -> dict[str, Any]:
        """The status fields from the snapshot."""
        pub = await self.read_pub(target)
        return {**summarise_header(pub.header), "source": "memory", "pub_uptime_ms": pub.pub_uptime_ms}

    async def counters(self, target: str) -> dict[str, Any]:
        """The counters from the snapshot."""
        pub = await self.read_pub(target)
        return {**summarise_counters(pub.counters, pub.header, pub.pub_uptime_ms), "source": "memory", "pub_uptime_ms": pub.pub_uptime_ms}

    async def log(self, target: str, max_lines: int = 200) -> dict[str, Any]:
        """The log ring by the ring rule (head, data, head again), from this source's own cursor. One retry on TORN; a retry
        drops the cursor only after a "cursor ahead" TORN (it then reads from the start)."""
        boot, header = await self._open(target)
        key = (target, header.boot_nonce)
        cursor = self._cursors.get(key)
        for attempt in (1, 2):
            first = parse_ring_header(await self._span(target, boot, header.log_off, RING_HEADER_BYTES), log_bytes=header.log_bytes)
            data = await self._span(target, boot, header.log_off + RING_HEADER_BYTES, first.size)
            second = parse_ring_header(await self._span(target, boot, header.log_off, RING_HEADER_BYTES), log_bytes=header.log_bytes)
            try:
                window = ring_window(first, second, data, cursor)
                break
            except ProbeDecodeError as exc:
                if exc.reason == REASON_TORN and attempt == 1:
                    if cursor is not None and (first.head - cursor + (1 << 31)) % (1 << 32) - (1 << 31) < 0:
                        cursor = None  # ONLY a cursor ahead of the ring head is dropped (review m12); any other tear reads again
                    continue
                raise decode_failure(exc, "the log window is unusable") from exc
        self._cursors[key] = window.next_cursor
        lines = list(window.lines)
        return {"lines": lines[-max_lines:], "omitted_older": max(0, len(lines) - max_lines), "lost_to_wrap": window.lost_bytes,
                "lost_to_wrap_unit": "bytes", "cursor": window.next_cursor, "dropped": window.dropped, "source": "memory"}  # fmt: skip
