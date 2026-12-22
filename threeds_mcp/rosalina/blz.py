"""Bottom-LZ ("BLZ") packer and unpackers for the `.code` file inside a `.cxi` (item mcp-350, lane PACK-1).

Pure Python, standard library only (the build host runs it under Python 3.10).

The console's kernel unpacks `.code` at boot, so a wrong byte means no boot. This module therefore holds two unpackers
that share no code, and `pack` refuses to return a stream until both gave back exactly the input.

THE FORMAT, with its sources
============================
Sources: (M) makerom's packer, `makerom/deps/libblz/src/blz.c` (Project_CTR, commit d52c2b0e, an MIT-licensed tool; its
file header is "blz.c - Bottom LZ coding for Nintendo GBA/DS, Copyright (C) 2011 CUE", GPLv3-or-later) and the same
folder's `blz.h`; (L) Luma3DS v13.4 (commit b3282131), `arm9/source/firm.c:317-387` and
`sysmodules/loader/source/loader.c:56-126`, function `lzss_decompress` (Luma's own copy of the routine; firm.c's copy runs
only for the stock TwlBg and the loader's for titles, neither for an external rosalina.cxi, which the ARM11 kernel unpacks;
the kernel's code was not read, so this matches Luma's routine and is not proof of the kernel's; Luma3DS is GPLv3, as this
project is); (3) 3dbrew pages "ExeFS" and "NCCH" and "NCCH/Extended Header". `unpack_in_place`
is a port of (L); `unpack_reference` follows the disabled `BLZ_Decode` in (M) (not in place, forward over a reversed
copy); `pack` is a new optimal-parse packer that writes what `BLZ_Code` in (M) writes.

The stream (M `BLZ_Code`, L `lzss_decompress`):

  [ head: the first `head` bytes of the file, stored uncompressed ]
  [ body: tokens, written back to front ]
  [ pad: 0 to 3 bytes of 0xFF, so that the whole file is a multiple of 4 bytes ]
  [ footer, 8 bytes ]

  * Footer word 1 (u32 LE, at end-8): bits 31..24 = `header_len` (the pad plus the 8 footer bytes, so 8 to 11), bits
    23..0 = `packed_len` (body + header_len). Footer word 2 (u32 LE, at end-4): `extra` = (total output length) minus
    (the file length), as a wrapping 32-bit number (it is negative when the output is shorter than the file, which only
    happens for a stream with no tokens). (M: `*(uint32_t*)pak = enc_len + hdr_len; ... = hdr_len; ... = inc_len - hdr_len`;
    L: `v1 = *(end-8); v2 = end + *(end-4); v3 = end - (v1 >> 24); v4 = end - (v1 & 0xFFFFFF)`.)
  * `head = file length - packed_len`. The unpacked output has `total = file length + extra` bytes: the head, then the
    unpacked body.
  * Word 2 equal to 0 is makerom's mark for "stored, not packed" (M `*(uint32_t*)pak = 0` branch and the commented
    `BLZ_Decode`: `if (!inc_len)`). A real stream never writes 0 there; `pack` refuses a cut that would.
  * Unpacking runs from the END of the file towards the start, writing the output from the end of the output towards its
    start, both pointers moving down (L). It starts with `src = end - header_len`, `stop = end - packed_len`,
    `dst = total`, and runs while `src > stop`:
      - read one flag byte at `src - 1`, `src -= 1`; it holds eight flags, bit 7 first;
      - for each flag (and after each token, quit when `src <= stop`):
          flag 0, a literal: `dst -= 1; out[dst] = in[src - 1]; src -= 1`;
          flag 1, a match: two bytes `hi = in[src-1]`, `lo = in[src-2]`, `src -= 2`;
                length = (hi >> 4) + 3, so 3 to 18 (M `BLZ_F` = 0x12; L: `v16 = v12 + 32`, one copy per -16 step);
                distance = (((hi & 0x0F) << 8) | lo) + 3, so 3 to 4098 (M `BLZ_N` = 0x1002; L: `& 0xFFFF0FFF) + 2`);
                copy `length` bytes one at a time: `dst -= 1; out[dst] = out[dst + distance]`.
  * The input and the output are the SAME buffer (as Luma's routine and makerom's packer assume; that the kernel
    does the same was not read: it is [inferred], the boot is the proof; the output ends `extra` bytes after the file's end). So at the end of every token `dst >= src` must hold, or a
    write lands on a byte not yet read. M's packer keeps this by choosing where to stop packing (`pak_tmp`, `raw_tmp`);
    the unpackers here check it and refuse a stream that breaks it.
  * makerom's packer never writes a match longer than its distance (`if (len >= pos) break;` in `SEARCH`), so it never
    overlaps the bytes it copies. `pack` does the same unless asked (`allow_overlap`), because nothing proves the
    console's routine copies in the order the Luma port does.

What a `.cxi` needs when `.code` changes size is in `repack.py` (3dbrew "ExeFS", "NCCH"; makerom `exefs.c`, `ncch.c`).

LICENCE: GPLv3-or-later, like Luma3DS and CUE's blz.c from which the format and `unpack_in_place` come.
"""

from __future__ import annotations

from dataclasses import dataclass

MIN_MATCH = 3  # the shortest match a token can hold (length field 0)
MAX_MATCH = 18  # M BLZ_F: length field 15, plus 3
MIN_DISTANCE = 3  # distance field 0, plus 3
MAX_DISTANCE = 0x1002  # M BLZ_N: distance field 0xFFF, plus 3
FOOTER_SIZE = 8
MIN_HEADER_LEN = 8  # the footer alone
MAX_HEADER_LEN = 11  # the footer plus three bytes of padding
MAX_LENGTH = 0x00FFFFFF  # M RAW_MAXIM: a 24-bit length field
LITERAL_BITS = 9  # one flag bit and a byte
MATCH_BITS = 17  # one flag bit and two bytes
CANDIDATES_TRIED = 64  # `pack` tries this many cut points, best first, before it gives up


class BlzError(ValueError):
    """A stream that is not a valid BLZ stream, or a packer result that failed its own proof."""


@dataclass(frozen=True)
class Footer:
    """The two footer words of a stream, read and range-checked by `read_footer`."""

    header_len: int  # padding plus the 8 footer bytes
    packed_len: int  # body plus header_len
    extra: int  # total output length minus the file length (signed)
    file_len: int

    @property
    def head_len(self) -> int:
        """Bytes at the start of the file that are stored as they are."""
        return self.file_len - self.packed_len

    @property
    def body_len(self) -> int:
        """Bytes of tokens and flags."""
        return self.packed_len - self.header_len

    @property
    def total(self) -> int:
        """Length of the unpacked output."""
        return self.file_len + self.extra


def _u32(data: bytes | bytearray, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "little")


def read_footer(packed: bytes) -> Footer:
    """Read the footer of `packed`. Raises BlzError for a stored (word 2 = 0) or out-of-range footer."""
    file_len = len(packed)
    if file_len < FOOTER_SIZE:
        raise BlzError(f"{file_len} bytes is shorter than the 8-byte footer")
    word1 = _u32(packed, file_len - 8)
    word2 = _u32(packed, file_len - 4)
    if word2 == 0:
        raise BlzError("footer word 2 is 0: makerom's mark for stored (not packed) data")
    header_len = word1 >> 24
    packed_len = word1 & 0xFFFFFF
    if not MIN_HEADER_LEN <= header_len <= MAX_HEADER_LEN:
        raise BlzError(f"header length {header_len} is outside 8..11")
    if not header_len <= packed_len <= file_len:
        raise BlzError(f"packed length {packed_len} is outside {header_len}..{file_len}")
    extra = word2 - (1 << 32) if word2 >= 1 << 31 else word2
    total = file_len + extra
    if not file_len - packed_len <= total <= MAX_LENGTH:
        raise BlzError(f"output length {total} is outside {file_len - packed_len}..{MAX_LENGTH}")
    pad = packed[file_len - header_len : file_len - FOOTER_SIZE]
    if any(byte != 0xFF for byte in pad):
        raise BlzError("padding before the footer is not 0xFF")
    return Footer(header_len, packed_len, extra, file_len)


def unpack_in_place(packed: bytes) -> bytes:
    """Unpack `packed` the way the console does: input and output share one buffer, both read and written downwards.

    A port of `lzss_decompress` of Luma3DS (see the module text). Unlike the original it refuses what would corrupt:
    a token that crosses the start of the packed part, a copy that reads a byte not yet written, a write that lands
    on a byte not yet read, and a stream that does not end exactly at the start of its body with the output full.
    Raises BlzError; returns the unpacked bytes (head plus body).
    """
    footer = read_footer(packed)
    end = footer.file_len
    buffer = bytearray(max(end, footer.total))
    buffer[:end] = packed
    src = end - footer.header_len
    stop = end - footer.packed_len
    dst = footer.total
    while src > stop:
        flags = buffer[src - 1]
        src -= 1
        for _ in range(8):
            if flags & 0x80:
                if src - 2 < stop:
                    raise BlzError("a match token crosses the start of the packed part")
                high = buffer[src - 1]
                low = buffer[src - 2]
                src -= 2
                length = (high >> 4) + MIN_MATCH
                distance = (((high & 0x0F) << 8) | low) + MIN_DISTANCE
                for _ in range(length):
                    if dst - 1 < 0 or dst - 1 + distance >= footer.total:
                        raise BlzError("a match reads or writes outside the output")
                    dst -= 1
                    buffer[dst] = buffer[dst + distance]
            else:
                dst -= 1
                if dst < 0:
                    raise BlzError("the output is overrun")
                buffer[dst] = buffer[src - 1]
                src -= 1
            if dst < src:
                raise BlzError("the output overtook the unread input: this stream cannot be unpacked in place")
            flags = (flags << 1) & 0xFF
            if src <= stop:
                break
    if src != stop or dst != stop:
        raise BlzError(f"the stream ends with {src - stop} input bytes unread and {dst - stop} output bytes unwritten")
    return bytes(buffer[: footer.total])


def unpack_reference(packed: bytes) -> bytes:
    """Unpack `packed` the plain way: reverse the body, decode it forward into a separate buffer, reverse the result.

    Follows the (disabled) `BLZ_Decode` of makerom's blz.c. Shares no code with `unpack_in_place` and does not need the
    in-place rule. Raises BlzError; returns the unpacked bytes.
    """
    footer = read_footer(packed)
    head = packed[: footer.head_len]
    body = packed[footer.head_len : footer.head_len + footer.body_len][::-1]
    tail_len = footer.total - footer.head_len
    tail = bytearray()
    pos = 0
    mask = 0
    flags = 0
    while len(tail) < tail_len:
        mask >>= 1
        if not mask:
            if pos == len(body):
                raise BlzError("the body ends before the output is full")
            flags = body[pos]
            pos += 1
            mask = 0x80
        if not flags & mask:
            if pos == len(body):
                raise BlzError("the body ends before the output is full")
            tail.append(body[pos])
            pos += 1
        else:
            if pos + 1 >= len(body):
                raise BlzError("the body ends inside a match token")
            word = body[pos] << 8 | body[pos + 1]
            pos += 2
            length = (word >> 12) + MIN_MATCH
            distance = (word & 0xFFF) + MIN_DISTANCE
            if distance > len(tail):
                raise BlzError("a match reaches before the start of the output")
            for _ in range(length):
                tail.append(tail[-distance])
    if len(tail) != tail_len:
        raise BlzError("the last match runs past the end of the output")
    if pos != len(body):
        raise BlzError(f"{len(body) - pos} body bytes are left after the output is full")
    return bytes(head) + bytes(tail[::-1])


def _longest_matches(text: bytes, allow_overlap: bool) -> tuple[list[int], list[int]]:
    """For each position of `text`, the longest match (3..18 bytes) in the 4098 bytes before it, and its distance.

    A length of 0 means no match of 3 or more. A match is no longer than its distance unless `allow_overlap`.
    Positions are scanned nearest first, so on a tie the shortest distance wins (the result is the same every run).
    """
    size = len(text)
    lengths = [0] * size
    distances = [0] * size
    chains: dict[int, list[int]] = {}
    for index in range(size - 2):
        key = text[index] << 16 | text[index + 1] << 8 | text[index + 2]
        chain = chains.get(key)
        if chain is None:
            chains[key] = [index]
            continue
        limit = min(MAX_MATCH, size - index)
        best = 0
        best_distance = 0
        oldest = index - MAX_DISTANCE
        for position in range(len(chain) - 1, -1, -1):
            candidate = chain[position]
            if candidate < oldest:
                break
            distance = index - candidate
            if distance < MIN_DISTANCE:
                continue
            reach = limit if allow_overlap else min(limit, distance)
            if reach <= best:
                continue
            if best and text[candidate + best] != text[index + best]:
                continue
            length = MIN_MATCH
            while length < reach and text[candidate + length] == text[index + length]:
                length += 1
            if length > best:
                best = length
                best_distance = distance
                if best == limit:
                    break
        lengths[index] = best
        distances[index] = best_distance
        chain.append(index)
    return lengths, distances


def _cheapest_parse(lengths: list[int]) -> tuple[list[int], list[int], list[int]]:
    """Cheapest token sequence for every prefix of the text, by the cost in bits (a literal 9, a match 17).

    Returns, per prefix length: the length of its last token (1 = literal), the number of tokens, the number of matches.
    Ties keep the first way found, so the result is the same every run.
    """
    size = len(lengths)
    infinity = 1 << 60
    cost = [infinity] * (size + 1)
    last = [1] * (size + 1)
    tokens = [0] * (size + 1)
    matches = [0] * (size + 1)
    cost[0] = 0
    for index in range(size):
        here = cost[index]
        step = index + 1
        if here + LITERAL_BITS < cost[step]:
            cost[step] = here + LITERAL_BITS
            last[step] = 1
            tokens[step] = tokens[index] + 1
            matches[step] = matches[index]
        for length in range(MIN_MATCH, lengths[index] + 1):
            step = index + length
            if here + MATCH_BITS < cost[step]:
                cost[step] = here + MATCH_BITS
                last[step] = length
                tokens[step] = tokens[index] + 1
                matches[step] = matches[index] + 1
    return last, tokens, matches


def _padding_for(unpacked_head_and_body: int) -> int:
    return (-unpacked_head_and_body) % 4


def _build_stream(raw: bytes, text: bytes, cut: int, last: list[int], distances: list[int]) -> bytes:
    """Write the stream that packs the last `cut` bytes of `raw` and stores the rest as the head."""
    spans: list[tuple[int, int]] = []
    position = cut
    while position > 0:
        length = last[position]
        spans.append((position - length, length))
        position -= length
    spans.reverse()
    body = bytearray()
    for group in range(0, len(spans), 8):
        flag_index = len(body)
        body.append(0)
        flags = 0
        for bit, (start, length) in enumerate(spans[group : group + 8]):
            if length == 1:
                body.append(text[start])
            else:
                flags |= 0x80 >> bit
                code = ((length - MIN_MATCH) << 12) | (distances[start] - MIN_DISTANCE)
                body.append(code >> 8)
                body.append(code & 0xFF)
        body[flag_index] = flags
    head = raw[: len(raw) - cut]
    pad = _padding_for(len(head) + len(body))
    header_len = FOOTER_SIZE + pad
    file_len = len(head) + len(body) + header_len
    footer = ((header_len << 24) | (len(body) + header_len)).to_bytes(4, "little")
    footer += ((len(raw) - file_len) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(head) + bytes(body[::-1]) + b"\xff" * pad + footer


def pack(raw: bytes, allow_overlap: bool = False) -> bytes:
    """Pack `raw` into a BLZ stream, as small as this format and the in-place rule allow.

    Works on the reversed data, finds the cheapest token parse of every prefix, then chooses where the packed part
    stops (the rest stays as the head) so that the whole file is smallest. The result is checked: both unpackers must
    give back exactly `raw`, or the next best cut is tried; BlzError when none passes. The same input always gives the
    same bytes. The result can be larger than `raw` (no repeats to use); the caller decides whether to keep it.
    """
    size = len(raw)
    if size > MAX_LENGTH - FOOTER_SIZE - 3:
        raise BlzError(f"{size} bytes is more than a 24-bit length field can hold")
    text = bytes(raw[::-1])
    lengths, distances = _longest_matches(text, allow_overlap)
    last, tokens, matches = _cheapest_parse(lengths)
    candidates = []
    for cut in range(size + 1):
        body = (tokens[cut] + 7) // 8 + (tokens[cut] - matches[cut]) + 2 * matches[cut]
        head = size - cut
        file_len = head + body + FOOTER_SIZE + _padding_for(head + body)
        if file_len != size:  # footer word 2 would be 0, makerom's mark for "stored"
            candidates.append((file_len, -cut))
    candidates.sort()
    for file_len, negative_cut in candidates[:CANDIDATES_TRIED]:
        stream = _build_stream(raw, text, -negative_cut, last, distances)
        if len(stream) != file_len:
            raise BlzError("internal error: the stream is not the size the parse promised")
        try:
            if unpack_in_place(stream) == raw and unpack_reference(stream) == raw:
                return stream
        except BlzError:
            continue
    raise BlzError("no cut point gave a stream both unpackers could read back")
