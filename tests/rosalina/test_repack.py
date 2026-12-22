"""PACK-1 step 3: `threeds_mcp.rosalina.repack` on synthetic module files (made here, signed with the makerom test key)."""

import json
import random
import struct

import pytest

from threeds_mcp.rosalina import blz, cxi, repack

UNIT = 0x200


def literal_stream(raw: bytes, head_len: int) -> bytes:
    """A valid but poor BLZ stream: only the last `len(raw) - head_len` bytes packed, the rest stored (the packer beats it)."""
    text = raw[::-1]
    lengths, distances = blz._longest_matches(text, False)
    last, _tokens, _matches = blz._cheapest_parse(lengths)
    stream = blz._build_stream(raw, text, len(raw) - head_len, last, distances)
    assert blz.unpack_in_place(stream) == raw and blz.unpack_reference(stream) == raw
    return stream


def sample_code(seed=3, size=3000) -> bytes:
    rng = random.Random(seed)
    words = [bytes(rng.randrange(256) for _ in range(rng.randrange(6, 30))) for _ in range(20)]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words)
    return bytes(out[:size])


def make_module(raw=None, stream=None, flag=True, pubkey=None, **tweak) -> bytes:
    """A module .cxi like the Luma3DS build writes: header, exheader, descriptor, then an ExeFS holding only `.code`."""
    raw = sample_code() if raw is None else raw
    stream = literal_stream(raw, len(raw) * 6 // 10) if stream is None else stream
    exefs = bytearray(repack.EXEFS_HEADER + (len(stream) + UNIT - 1) // UNIT * UNIT)
    exefs[:8] = repack.CODE_NAME
    struct.pack_into("<I", exefs, 12, len(stream))
    exefs[repack.EXEFS_HEADER : repack.EXEFS_HEADER + len(stream)] = stream
    exefs[0xC0 + 9 * 0x20 : 0xC0 + 10 * 0x20] = repack.sha256(stream)
    data = bytearray(0xA00) + exefs
    data[0x100:0x104] = b"NCCH"
    struct.pack_into("<I", data, 0x104, len(data) // UNIT)
    data[0x188 + 7] = 4
    struct.pack_into("<I", data, 0x180, 0x400)
    struct.pack_into("<III", data, 0x1A0, 5, len(exefs) // UNIT, 1)
    data[0x200:0x208] = b"rosalina"
    data[0x20D] = 1 if flag else 0
    third = len(raw) // 3
    struct.pack_into("<I", data, 0x218, third)
    struct.pack_into("<I", data, 0x228, third)
    struct.pack_into("<I", data, 0x238, len(raw) - 2 * third)
    key = repack.TEST_MODULUS.to_bytes(256, "big") if pubkey is None else pubkey
    data[repack.PUBKEY_OFFSET : repack.PUBKEY_OFFSET + 256] = key
    data[0x160:0x180] = repack.sha256(bytes(data[0x200:0x600]))
    data[0x1C0:0x1E0] = repack.sha256(bytes(exefs[:0x200]))
    for offset, value in tweak.items():  # tweak: name -> (offset, bytes) pairs applied before signing
        data[value[0] : value[0] + len(value[1])] = value[1]
    data[:256] = repack.sign(bytes(data[0x100:0x200]))
    return bytes(data)


def write(tmp_path, data, name="in.cxi"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def run(tmp_path, data, *extra):
    source = write(tmp_path, data)
    target = tmp_path / "out.cxi"
    code = repack._main([str(source), str(target), *extra])
    return code, target


# ---------------------------------------------------------------- the good path

def test_the_repacked_module_is_smaller_valid_and_unpacks_to_the_original_code(tmp_path):
    raw = sample_code()
    data = make_module(raw)
    code, target = run(tmp_path, data)
    assert code == 0
    out = target.read_bytes()
    assert len(out) < len(data) and len(out) % UNIT == 0
    module = repack.read_module(out, len(out))  # every check again, from the written bytes alone
    assert blz.unpack_in_place(module.code) == raw
    assert blz.unpack_reference(module.code) == raw
    assert cxi.problems_bytes(out, len(out)) == []


def test_everything_outside_the_listed_fields_is_equal_before_and_after(tmp_path):
    data = make_module()
    code, target = run(tmp_path, data)
    out = target.read_bytes()
    free = set()
    for start, length in repack.HEADER_FREE:
        free.update(range(start, start + length))
    for start, length in repack.EXEFS_HEADER_FREE:
        free.update(range(0xA00 + start, 0xA00 + start + length))
    assert code == 0
    for index in range(0xA00 + repack.EXEFS_HEADER):  # header, exheader, descriptor, ExeFS header
        if index not in free:
            assert data[index] == out[index], hex(index)
    assert out[0x160:0x180] == data[0x160:0x180]  # the exheader hash is not one of the changed fields


def test_the_sizes_and_hashes_are_the_new_ones(tmp_path):
    out = run(tmp_path, make_module())[1].read_bytes()
    assert struct.unpack_from("<I", out, 0x104)[0] * UNIT == len(out)
    assert struct.unpack_from("<I", out, 0x1A4)[0] * UNIT == len(out) - 0xA00
    module = repack.read_module(out, len(out))
    assert struct.unpack_from("<I", out, 0xA00 + 12)[0] == len(module.code)
    assert repack.sha256(module.code) == out[0xA00 + 0xC0 + 9 * 0x20 : 0xA00 + 0xC0 + 10 * 0x20]
    assert repack.sha256(out[0xA00 : 0xA00 + 0x200]) == out[0x1C0:0x1E0]


def test_the_header_signature_of_the_output_verifies_and_resigning_the_same_header_gives_the_same_signature():
    data = make_module()
    assert repack.verify(data[0x100:0x200], data[:256], repack.TEST_MODULUS)
    assert repack.sign(data[0x100:0x200]) == data[:256]  # PKCS#1 v1.5 is deterministic
    assert not repack.verify(data[0x100:0x200], data[:256][::-1], repack.TEST_MODULUS)
    flipped = bytearray(data[0x100:0x200])
    flipped[5] ^= 1
    assert not repack.verify(bytes(flipped), data[:256], repack.TEST_MODULUS)


def test_the_same_input_always_gives_the_same_output(tmp_path):
    data = make_module()
    first = run(tmp_path, data)[1].read_bytes()
    (tmp_path / "out.cxi").unlink()
    assert run(tmp_path, data)[1].read_bytes() == first


def test_a_module_that_cannot_get_smaller_is_copied_and_says_so(tmp_path, capsys):
    once = run(tmp_path, make_module())[1].read_bytes()
    (tmp_path / "out.cxi").unlink()
    code, target = run(tmp_path, once)  # already packed as well as this packer can
    assert code == 0
    assert target.read_bytes() == once
    assert "not smaller" in capsys.readouterr().out


def test_the_json_report_has_both_sizes_and_the_hash_of_the_unpacked_code(tmp_path):
    raw = sample_code()
    report = tmp_path / "r.json"
    code, target = run(tmp_path, make_module(raw), "--json", str(report))
    info = json.loads(report.read_text())
    assert code == 0 and info["packed"] is True
    assert info["out_size"] == len(target.read_bytes()) < info["in_size"]
    assert info["code_unpacked"] == len(raw)
    assert info["code_unpacked_sha256"] == __import__("hashlib").sha256(raw).hexdigest()


# ---------------------------------------------------------------- refusals: nothing is written

def refused(tmp_path, data, *extra, message=None, capsys=None):
    code, target = run(tmp_path, data, *extra)
    assert code == 1
    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []  # no half-written temp file left behind
    return code


def broken_stream_module(mutate):
    stream = bytearray(literal_stream(sample_code(), 1800))
    mutate(stream)
    return make_module(stream=bytes(stream))  # hashes and signature are right; only the BLZ stream is bad


def test_a_corrupt_footer_is_refused(tmp_path):
    refused(tmp_path, broken_stream_module(lambda s: s.__setitem__(slice(-8, -4), (0).to_bytes(4, "little"))))


def test_a_footer_whose_second_word_is_zero_is_refused(tmp_path):
    refused(tmp_path, broken_stream_module(lambda s: s.__setitem__(slice(-4, None), bytes(4))))


def test_a_flipped_byte_in_the_code_is_refused_by_the_hash(tmp_path):
    data = bytearray(make_module())
    data[0xA00 + 0x200 + 50] ^= 0x01
    refused(tmp_path, bytes(data))


def test_a_flipped_byte_with_the_hash_made_again_is_refused_by_the_header_hash(tmp_path):
    data = bytearray(make_module())
    data[0xA00 + 0x200 + 50] ^= 0x01
    code_len = struct.unpack_from("<I", data, 0xA00 + 12)[0]
    data[0xA00 + 0xC0 + 9 * 0x20 : 0xA00 + 0xC0 + 10 * 0x20] = repack.sha256(bytes(data[0xA00 + 0x200 : 0xA00 + 0x200 + code_len]))
    refused(tmp_path, bytes(data))  # the ExeFS hash in the NCCH header is now stale


def test_a_cut_file_is_refused(tmp_path):
    data = make_module()
    refused(tmp_path, data[: len(data) - UNIT])
    (tmp_path / "out.cxi").unlink(missing_ok=True)
    refused(tmp_path, data[: len(data) - 100])
    refused(tmp_path, data[:0x300])


def test_an_uncompressed_code_file_is_refused(tmp_path):
    refused(tmp_path, make_module(flag=False))


def test_a_module_with_an_unknown_access_descriptor_key_is_refused(tmp_path):
    other = (repack.TEST_MODULUS + 2).to_bytes(256, "big")
    refused(tmp_path, make_module(pubkey=other))


def test_a_bad_header_signature_is_refused(tmp_path):
    data = bytearray(make_module())
    data[10] ^= 1
    refused(tmp_path, bytes(data))


def test_an_unpacked_length_that_differs_from_the_exheader_is_refused(tmp_path):
    data = bytearray(make_module())
    struct.pack_into("<I", data, 0x218, struct.unpack_from("<I", data, 0x218)[0] + 4)
    data[0x160:0x180] = repack.sha256(bytes(data[0x200:0x600]))
    data[:256] = repack.sign(bytes(data[0x100:0x200]))
    refused(tmp_path, bytes(data))


def test_nonzero_padding_in_the_exefs_is_refused(tmp_path):
    data = bytearray(make_module())
    data[-1] = 1
    refused(tmp_path, bytes(data))


def test_a_second_exefs_file_is_refused(tmp_path):
    data = bytearray(make_module())
    data[0xA00 + 16 : 0xA00 + 24] = b".extra\0\0"
    refused(tmp_path, bytes(data))


def test_in_and_out_the_same_file_is_refused_and_the_input_survives(tmp_path):
    data = make_module()
    path = write(tmp_path, data)
    assert repack._main([str(path), str(path)]) == 1
    assert path.read_bytes() == data


def test_a_result_over_the_cap_is_refused_and_one_that_fits_is_written(tmp_path):
    data = make_module()
    refused(tmp_path, data, "--cap", "0x800")
    code, target = run(tmp_path, data, "--cap", str(len(data)))
    assert code == 0 and len(target.read_bytes()) <= len(data)


def test_an_existing_out_file_is_left_alone_when_the_input_is_refused(tmp_path):
    target = tmp_path / "out.cxi"
    target.write_bytes(b"keep me")
    assert repack._main([str(write(tmp_path, make_module(flag=False))), str(target)]) == 1
    assert target.read_bytes() == b"keep me"


def test_bad_arguments_exit_2_and_a_missing_input_exits_1(tmp_path):
    assert repack._main([]) == 2
    assert repack._main([str(tmp_path / "nothing.cxi"), str(tmp_path / "o.cxi")]) == 1


def test_a_result_the_checks_find_wrong_is_never_written(tmp_path, monkeypatch):
    # a rebuild that touches a byte it must not touch (here: one in the access descriptor, which no hash covers) is caught by the field comparison
    real = repack.rebuild

    def bad(module, new_code):
        out = bytearray(real(module, new_code))
        out[0x900] ^= 1
        return bytes(out)

    monkeypatch.setattr(repack, "rebuild", bad)
    refused(tmp_path, make_module())


def test_a_packer_whose_stream_does_not_unpack_to_the_original_is_never_written(tmp_path, monkeypatch):
    good = blz.pack

    def wrong(raw, allow_overlap=False):
        stream = bytearray(good(raw))
        stream[2] ^= 0x10  # a byte in the stored head
        return bytes(stream)

    monkeypatch.setattr(repack.blz, "pack", wrong)
    refused(tmp_path, make_module())


def test_the_json_report_has_no_spaces_once_written_compact_because_build_sh_passes_it_as_one_word(tmp_path):
    report = tmp_path / "r.json"
    run(tmp_path, make_module(), "--json", str(report))
    compact = json.dumps(json.loads(report.read_text()), sort_keys=True, separators=(",", ":"))
    assert " " not in compact


# ---------------------------------------------------------------- PACK-1-FIX: guards on input our build never makes

def test_an_exefs_hashed_size_other_than_one_unit_is_refused(tmp_path):
    refused(tmp_path, make_module(hashed=(0x1A8, struct.pack("<I", 2))))


def test_a_media_unit_shift_other_than_zero_is_refused(tmp_path):
    refused(tmp_path, make_module(shift=(0x188 + 6, b"\x01")))


def test_a_module_without_the_nocrypto_flag_is_refused(tmp_path):
    refused(tmp_path, make_module(flags=(0x188 + 7, b"\x00")))


def test_a_json_path_that_cannot_be_written_refuses_and_leaves_out_untouched(tmp_path):
    data = make_module()
    source = write(tmp_path, data)
    target = tmp_path / "out.cxi"
    bad_json = str(tmp_path / "no-such-folder" / "pack.json")
    assert repack._main([str(source), str(target), "--json", bad_json]) == 1
    assert not target.exists()
    target.write_bytes(b"keep me")
    assert repack._main([str(source), str(target), "--json", bad_json]) == 1
    assert target.read_bytes() == b"keep me"
    assert list(tmp_path.glob("*.tmp")) == []


def test_an_out_that_cannot_be_written_removes_the_json_this_run_wrote(tmp_path):
    source = write(tmp_path, make_module())
    report = tmp_path / "pack.json"
    assert repack._main([str(source), str(tmp_path / "no-such-folder" / "out.cxi"), "--json", str(report)]) == 1
    assert not report.exists()
