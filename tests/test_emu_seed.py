"""K13 follow-up F2: the emulator seed's two files."""

import struct

import pytest

from threeds_mcp.appprobe.request import SCRIPT_FLAG_FREEZE, check_script, encode_script
from threeds_mcp.recipes.emu_seed import SEED_FLAG_PATH, SEED_SCRIPT_PATH, seed_files

FRAMES = [(0, 0, 0, 0, 0), (0x1, 0, 0, 0, 0), (0x8000, 100, 50, 0, 0)]


def test_names_and_flag():
    files = seed_files(encode_script(FRAMES))
    assert set(files) == {"3ds-mcp/testapp/kit-script.bin", "3ds-mcp/testapp/kit-script.flag"}
    assert files[SEED_FLAG_PATH] == b"1\n"


def test_script_is_v2_with_freeze_and_same_frames():
    v1 = encode_script(FRAMES)
    out = seed_files(v1)[SEED_SCRIPT_PATH]
    assert check_script(out) == 3
    assert struct.unpack_from("<I", out, 4)[0] == 2
    assert struct.unpack_from("<I", out, 24)[0] == SCRIPT_FLAG_FREEZE
    assert out[32:] == v1[16:]  # the frame bytes are untouched


def test_a_v2_script_without_freeze_gets_it():
    out = seed_files(encode_script(FRAMES, start_tick=5))[SEED_SCRIPT_PATH]
    assert struct.unpack_from("<I", out, 24)[0] == SCRIPT_FLAG_FREEZE
    assert struct.unpack_from("<Q", out, 16)[0] == 0


def test_a_bad_script_is_refused():
    with pytest.raises(ValueError):
        seed_files(b"MCPS" + b"\0" * 20)
