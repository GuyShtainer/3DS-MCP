"""PACK-1 step 3: the BLZ codec of `threeds_mcp.rosalina.blz` (packer and the two unpackers), on synthetic data only."""

import random

import pytest

from threeds_mcp.rosalina import blz


def make_stream(head: bytes, tokens: list, pad: int = 0, extra_override: int | None = None) -> bytes:
    """A stream written by hand. Tokens are in decode order (the file's last bytes first): ("lit", byte) or
    ("match", length, distance). This does not use the packer, so it tests the unpackers on their own."""
    body = bytearray()
    for group in range(0, len(tokens), 8):
        flags = 0
        part = bytearray()
        for bit, token in enumerate(tokens[group : group + 8]):
            if token[0] == "lit":
                part.append(token[1])
            else:
                _, length, distance = token
                flags |= 0x80 >> bit
                code = ((length - 3) << 12) | (distance - 3)
                part += bytes((code >> 8, code & 0xFF))
        body.append(flags)
        body += part
    header_len = 8 + pad
    file_len = len(head) + len(body) + header_len
    produced = sum(1 if t[0] == "lit" else t[1] for t in tokens)
    extra = (len(head) + produced) - file_len if extra_override is None else extra_override
    footer = ((header_len << 24) | (len(body) + header_len)).to_bytes(4, "little")
    footer += (extra & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(head) + bytes(body[::-1]) + b"\xff" * pad + footer


def simulate(head: bytes, tokens: list) -> bytes:
    """What the tokens mean, worked out the plain way: build the tail forward (it is written from the end), then flip."""
    tail = bytearray()
    for token in tokens:
        if token[0] == "lit":
            tail.append(token[1])
        else:
            for _ in range(token[1]):
                tail.append(tail[-token[2]])
    return bytes(head) + bytes(tail[::-1])


def both_unpack(stream: bytes) -> bytes:
    first = blz.unpack_in_place(stream)
    second = blz.unpack_reference(stream)
    assert first == second
    return first


# ---------------------------------------------------------------- round trips

def test_a_round_trip_on_data_with_repeats_shrinks_and_comes_back():
    rng = random.Random(1)
    words = [bytes(rng.randrange(256) for _ in range(rng.randrange(4, 30))) for _ in range(40)]
    raw = b"".join(rng.choice(words) for _ in range(900))
    stream = blz.pack(raw)
    assert len(stream) < len(raw) // 2
    assert both_unpack(stream) == raw


def test_all_zero_data_round_trips_and_shrinks_hard():
    raw = bytes(20000)
    stream = blz.pack(raw)
    assert both_unpack(stream) == raw
    assert len(stream) < 2400  # 18-byte matches: 2 bytes per 18 input bytes plus a flag byte per 8 tokens (about 2380)


def test_random_data_round_trips_even_though_it_cannot_shrink():
    raw = random.Random(7).randbytes(5000)
    stream = blz.pack(raw)
    assert both_unpack(stream) == raw
    assert len(stream) >= len(raw)  # nothing to gain: the packer keeps (almost) everything as the head


def test_data_with_no_repeated_three_bytes_round_trips():
    raw = bytes(range(256))
    stream = blz.pack(raw)
    assert both_unpack(stream) == raw


@pytest.mark.parametrize("size", [0, 1, 2, 3, 4, 5, 7, 8, 9, 11, 12, 13])
def test_very_short_data_round_trips(size):
    raw = bytes([0x41] * size)
    stream = blz.pack(raw)
    assert both_unpack(stream) == raw
    assert len(stream) % 4 == 0


@pytest.mark.parametrize("size", range(0, 90))
def test_runs_of_every_short_length_round_trip_and_never_mark_themselves_stored(size):
    # a run's saving can equal the header length exactly, which would put 0 in footer word 2 (makerom's "stored" mark)
    for raw in (bytes(size), b"ab" * size, b"abc" * size):
        stream = blz.pack(raw)
        assert blz.read_footer(stream).extra != 0
        assert both_unpack(stream) == raw


def test_the_same_input_always_gives_the_same_bytes():
    raw = random.Random(3).choices([b"alpha", b"beta", b"gamma", b"\x00\x01\x02\x03"], k=700)
    raw = b"".join(raw)
    assert blz.pack(raw) == blz.pack(raw)


def test_the_stream_pads_to_four_bytes_with_ff_and_the_header_length_says_so():
    for size in range(40, 60):
        raw = bytes(random.Random(size).choices(b"xyz", k=size))
        stream = blz.pack(raw)
        footer = blz.read_footer(stream)
        assert len(stream) % 4 == 0
        assert 8 <= footer.header_len <= 11
        assert stream[len(stream) - footer.header_len : len(stream) - 8] == b"\xff" * (footer.header_len - 8)


def test_overlapping_matches_are_off_by_default_and_never_longer_than_their_distance():
    raw = bytes(3000)  # a run: with overlap one distance-3 match could copy 18 bytes
    plain = blz.pack(raw)
    overlapping = blz.pack(raw, allow_overlap=True)
    assert both_unpack(plain) == raw
    assert both_unpack(overlapping) == raw
    lengths, distances = blz._longest_matches(raw, False)
    assert all(length <= distances[i] for i, length in enumerate(lengths) if length)
    lengths, distances = blz._longest_matches(raw, True)
    assert any(length > distances[i] for i, length in enumerate(lengths) if length)


# ---------------------------------------------------------------- the limits of one token

def test_the_longest_and_shortest_match_and_the_longest_and_shortest_distance_unpack_right():
    head = bytes(range(10, 40))
    tokens = [("lit", n) for n in range(1, 21)]  # twenty bytes to copy from
    tokens += [("match", 3, 3), ("match", 18, 18), ("match", 18, 20), ("match", 3, 20), ("match", 5, 3)]
    tokens += [("lit", 99)] * 4100  # push the output past 4098 bytes
    tokens += [("match", 18, 4098), ("match", 3, 4098), ("match", 7, 3)]
    tokens += [("match", 18, 4098)] * 60  # enough gain at the end to pay for the flag bytes of the literals
    stream = make_stream(head, tokens)
    assert both_unpack(stream) == simulate(head, tokens)
    assert blz.read_footer(stream).total == len(simulate(head, tokens))


def test_the_packer_uses_a_match_of_distance_4098_but_not_one_of_4099():
    rng = random.Random(11)
    unit = bytes(rng.randrange(1, 256) for _ in range(18))

    middle = bytes(rng.randrange(1, 256) for _ in range(4099))  # no 3-byte repeat with each other or with the unit

    def longest_at_second_unit(gap):
        raw = unit + middle[:gap] + unit
        assert both_unpack(blz.pack(raw)) == raw  # whatever the matcher found, the whole round trip is right
        lengths, distances = blz._longest_matches(raw[::-1], False)  # the packer works on the data back to front
        return lengths[len(unit) + gap], distances[len(unit) + gap]

    assert longest_at_second_unit(4098 - 18) == (18, 4098)  # the two units start exactly 4098 bytes apart
    assert longest_at_second_unit(4099 - 18)[0] == 0  # 4099 apart: out of reach, so no match at all

# ---------------------------------------------------------------- the in-place rule

def test_a_stream_that_packs_everything_overtakes_its_input_and_is_refused_in_place_but_not_by_the_reference():
    # what a naive packer would write: no stored head, every byte a literal. The output grows faster than the input is read.
    data = bytes(range(1, 65))
    stream = make_stream(b"", [("lit", b) for b in data[::-1]])
    assert blz.unpack_reference(stream) == data  # the plain way reads it fine
    with pytest.raises(blz.BlzError, match="in place"):
        blz.unpack_in_place(stream)  # the console's way would have written over bytes it had not read


def test_a_naive_packer_is_caught_by_the_check_inside_pack():
    # `pack` verifies with the in-place unpacker; a stream cut at the wrong place (everything packed) must not come out
    raw = bytes(range(1, 65)) * 2
    naive = make_stream(b"", [("lit", b) for b in raw[::-1]])
    with pytest.raises(blz.BlzError, match="in place"):
        blz.unpack_in_place(naive)  # the naive stream is caught by the same check `pack` runs on its own output
    stream = blz.pack(raw)
    assert both_unpack(stream) == raw
    assert len(stream) < len(naive)


def test_the_rule_is_checked_after_every_token_not_only_at_the_end():
    # a match run first, then forty literals: the end is level, but the output overtakes the input in the middle
    tokens = [("lit", 5)] * 3 + [("match", 18, 3)] * 5 + [("lit", 6)] * 40
    stream = make_stream(bytes(3), tokens)
    assert blz.unpack_reference(stream) == simulate(bytes(3), tokens)
    with pytest.raises(blz.BlzError):
        blz.unpack_in_place(stream)


# ---------------------------------------------------------------- refusals

def good_stream() -> bytes:
    raw = bytes(range(1, 17)) * 60
    return blz.pack(raw)


def with_word(stream: bytes, word1=None, word2=None) -> bytes:
    data = bytearray(stream)
    if word1 is not None:
        data[-8:-4] = word1.to_bytes(4, "little")
    if word2 is not None:
        data[-4:] = word2.to_bytes(4, "little")
    return bytes(data)


def test_a_corrupt_footer_is_refused_by_both_unpackers():
    stream = good_stream()
    footer = blz.read_footer(stream)
    word1 = int.from_bytes(stream[-8:-4], "little")
    bad = [
        with_word(stream, word2=0),  # makerom's "stored" mark
        with_word(stream, word1=(7 << 24) | (word1 & 0xFFFFFF)),  # header length 7
        with_word(stream, word1=(12 << 24) | (word1 & 0xFFFFFF)),  # header length 12
        with_word(stream, word1=(footer.header_len << 24) | (len(stream) + 1)),  # packed longer than the file
        with_word(stream, word1=(footer.header_len << 24) | (footer.header_len - 1)),  # packed shorter than the header
        with_word(stream, word2=(1 << 31) - 1),  # an output of two gigabytes
        stream[:4],  # shorter than the footer
        b"",
    ]
    for stream_bad in bad:
        for unpack in (blz.unpack_in_place, blz.unpack_reference, blz.read_footer):
            with pytest.raises(blz.BlzError):
                unpack(stream_bad)


def test_a_flipped_footer_bit_never_unpacks_to_the_original():
    stream = good_stream()
    raw = blz.unpack_in_place(stream)
    for bit in range(64):
        data = bytearray(stream)
        data[len(data) - 8 + bit // 8] ^= 1 << (bit % 8)
        for unpack in (blz.unpack_in_place, blz.unpack_reference):
            try:
                assert unpack(bytes(data)) != raw
            except blz.BlzError:
                pass


def test_a_cut_file_is_refused_or_gives_something_else():
    stream = good_stream()
    raw = blz.unpack_in_place(stream)
    for cut in (1, 2, 5, 9, 40):
        for unpack in (blz.unpack_in_place, blz.unpack_reference):
            try:
                assert unpack(stream[:-cut]) != raw
            except blz.BlzError:
                pass


def test_a_token_crossing_the_start_of_the_packed_part_is_refused():
    # one flag byte says match, but only one byte of token is left
    data = bytearray(b"\x00" * 4 + bytes([0x55]) + bytes([0x80]))  # head 4, then one token byte, then the flag
    footer = ((8 << 24) | (2 + 8)).to_bytes(4, "little") + (20).to_bytes(4, "little")
    stream = bytes(data) + footer
    with pytest.raises(blz.BlzError):
        blz.unpack_in_place(stream)
    with pytest.raises(blz.BlzError):
        blz.unpack_reference(stream)


def test_a_match_that_reads_before_the_start_of_the_output_is_refused():
    stream = make_stream(b"", [("lit", 1), ("match", 3, 9)])
    with pytest.raises(blz.BlzError):
        blz.unpack_reference(stream)
    with pytest.raises(blz.BlzError):
        blz.unpack_in_place(stream)


def test_pack_refuses_data_a_24_bit_length_cannot_hold():
    with pytest.raises(blz.BlzError):
        blz.pack(bytes(blz.MAX_LENGTH))
