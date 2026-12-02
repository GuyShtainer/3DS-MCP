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


def test_a_v2_scripts_frame_bytes_are_kept_whole():  # review M7: a v2 input's rows sit after the 32-byte header, not the v1 one
    v2 = encode_script(FRAMES, start_tick=5, freeze=False)
    out = seed_files(v2)[SEED_SCRIPT_PATH]
    assert out[32:] == v2[32:] and check_script(out) == 3


def test_a_script_longer_than_the_apps_buffer_is_refused_on_the_python_side(monkeypatch):  # N8
    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415

    assert emu_seed.script_frames(encode_script(FRAMES)) == 3
    monkeypatch.setattr(emu_seed, "APP_SCRIPT_FRAMES", 2)
    with pytest.raises(ValueError, match="holds 2"):
        emu_seed.script_frames(encode_script(FRAMES))


def test_the_run_floor_covers_the_wait_and_the_script():  # S5 a
    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415

    seed = seed_files(encode_script(FRAMES))
    assert emu_seed.run_frames(seed, 0) == emu_seed.SCRIPT_WAIT_FRAMES + emu_seed.BOOT_SLACK_FRAMES + 3
    assert emu_seed.run_frames(seed, 302) == 302 + emu_seed.BOOT_SLACK_FRAMES + 3
    assert emu_seed.run_frames({}, 0) == 0


def test_the_seed_adapter_reads_the_recipes_script_step():  # N8
    from types import SimpleNamespace as NS  # noqa: PLC0415

    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415

    plan = NS(steps=(NS(calls=(NS(tool="n3ds_launch", args={}),)), NS(calls=(NS(tool="n3ds_probe_script", args={"app": "a", "file": "s.bin"}),))))
    asked: list[str] = []

    def read(path):
        asked.append(path)
        return encode_script(FRAMES)

    seed = emu_seed.script_seed(lambda recipe, args: plan, read)("mini", {})
    assert asked == ["s.bin"] and set(seed) == {SEED_SCRIPT_PATH, SEED_FLAG_PATH}
    assert emu_seed.script_seed(lambda recipe, args: NS(steps=()), read)("mini", {}) == {}
    with pytest.raises(ValueError, match="could not be resolved"):  # B2: a refusal is a named failure, never an empty seed
        emu_seed.script_seed(lambda recipe, args: "refused", read)("mini", {})
    with pytest.raises(ValueError):
        emu_seed.script_seed(lambda recipe, args: plan, lambda path: b"junk")("mini", {})
