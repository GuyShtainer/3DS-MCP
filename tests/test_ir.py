import itertools

import pytest

from threeds_mcp.buttons import BUTTONS
from threeds_mcp.ir import (
    NEUTRAL_PACKET,
    PACKET_SIZE,
    build_packet,
    neutral_packet,
    pack_words,
)


def test_neutral_words_and_bytes():
    assert neutral_packet() == NEUTRAL_PACKET
    assert len(NEUTRAL_PACKET) == PACKET_SIZE == 20
    assert NEUTRAL_PACKET.hex() == "ff0f0000" "00000002" "fff77f00" "81008080" "00000000"
    assert build_packet() == NEUTRAL_PACKET


def test_pack_words_is_little_endian():
    assert pack_words(1, 2, 3, 4, 1) == bytes.fromhex("01000000020000000300000004000000" "01000000")


GOLDEN = [
    (dict(buttons=["A"]), "fe0f0000" "00000002" "fff77f00" "81008080" "00000000"),
    (dict(buttons=["B"]), "fd0f0000" "00000002" "fff77f00" "81008080" "00000000"),
    (dict(buttons=["Y", "L"]), "ff05" "0000" "00000002" "fff77f00" "81008080" "00000000"),
    (dict(buttons=["DOWN"]), "7f0f0000" "00000002" "fff77f00" "81008080" "00000000"),
    (dict(buttons=["ZL"]), "ff0f0000" "00000002" "fff77f00" "81048080" "00000000"),
    (dict(buttons=["ZR"]), "ff0f0000" "00000002" "fff77f00" "81028080" "00000000"),
    (dict(buttons=["HOME"]), "ff0f0000" "00000002" "fff77f00" "81008080" "01000000"),
    (dict(buttons=["CP_UP"]), "ff0f0000" "00000002" "000 8dd00".replace(" ", "") + "81008080" "00000000"),
    (dict(buttons=["CS_RIGHT"]), "ff0f0000" "00000002" "fff77f00" "8100d926" "00000000"),
    (dict(touch=(160, 120)), "ff0f0000" "fff77f01" "fff77f00" "81008080" "00000000"),
    (dict(buttons=["TOUCH"], touch=(0, 0)), "ff0f0000" "00000001" "fff77f00" "81008080" "00000000"),
]  # fmt: skip


@pytest.mark.parametrize(("kwargs", "hexstr"), GOLDEN)
def test_golden_bytes(kwargs, hexstr):
    assert build_packet(**kwargs).hex() == hexstr


def test_cpad_analog_matches_client_formula():
    # 0x800 + 0.5 * 0x5d0 = 0xae8; y = 0x800 - 0x5d0 = 0x230
    word = int.from_bytes(build_packet(cpad=(0.5, -1.0))[8:12], "little")
    assert word == (0x230 << 12) | 0xAE8


def test_every_pad_button_clears_exactly_its_bit():
    for name, bit in {"A": 0, "B": 1, "SELECT": 2, "START": 3, "RIGHT": 4, "LEFT": 5,
                      "UP": 6, "DOWN": 7, "R": 8, "L": 9, "X": 10, "Y": 11}.items():  # fmt: skip
        pad = int.from_bytes(build_packet([name])[0:4], "little")
        assert pad == 0xFFF & ~(1 << bit)


def test_power_is_not_expressible():
    for name in ("POWER", "power", "POWER_LONG", "SLEEP"):
        with pytest.raises(ValueError):
            build_packet([name])
    # Whatever the input, the special word is 0 or 1: bits 1 (POWER) and 2 (long) never set.
    singles = [[n] for n in BUTTONS if n not in ("TOUCH",)]
    for combo in singles + [list(c) for c in itertools.combinations(BUTTONS[:-2], 3)] + [list(BUTTONS[:-2]) + ["HOME"]]:
        special = int.from_bytes(build_packet(combo, touch=(1, 1))[16:20], "little")
        assert special in (0, 1)


def test_rejects_bad_input():
    with pytest.raises(ValueError):
        build_packet(["TOUCH"])  # no coordinates
    with pytest.raises(ValueError):
        build_packet(cpad=(1.5, 0))
    with pytest.raises(ValueError):
        build_packet(cstick=(0, float("nan")))
    with pytest.raises(ValueError):
        build_packet(["NOPE"])


def test_touch_is_clamped_to_the_screen():
    assert build_packet(touch=(400, 300)) == build_packet(touch=(320, 240))


def test_opposite_directions_cancel_to_neutral():
    assert build_packet(["CP_UP", "CP_DOWN"]) == NEUTRAL_PACKET


def test_send_neutral_sequence_three_packets_with_gaps_and_settle():
    from threeds_mcp.ir import send_neutral_sequence

    sent: list[bytes] = []
    naps: list[float] = []
    send_neutral_sequence(sent.append, sleep=naps.append)
    assert sent == [NEUTRAL_PACKET] * 3
    assert naps == [0.02, 0.02, 0.05]


def test_send_neutral_sequence_raises_the_send_error_only_after_finishing():
    from threeds_mcp.ir import send_neutral_sequence

    calls: list[int] = []
    naps: list[float] = []

    def send(_: bytes) -> None:
        calls.append(1)
        raise OSError("down")

    with pytest.raises(OSError):
        send_neutral_sequence(send, sleep=naps.append)
    assert len(calls) == 3 and naps[-1] == 0.05


def test_stop_input_after_neutral_runs_stop_even_when_the_step_fails():
    from threeds_mcp.ir import stop_input_after_neutral

    stopped: list[int] = []

    def send(_: bytes) -> None:
        raise OSError("down")

    with pytest.raises(OSError):
        stop_input_after_neutral(send, lambda: stopped.append(1), sleep=lambda s: None)
    assert stopped == [1]
