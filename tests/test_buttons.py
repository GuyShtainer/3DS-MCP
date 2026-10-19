from threeds_mcp.buttons import BUTTONS, PAD_BITS, gen_header, index_of, is_button

EXPECTED = (
    "A B X Y L R ZL ZR START SELECT UP DOWN LEFT RIGHT CS_UP CS_DOWN CS_LEFT CS_RIGHT "
    "CP_UP CP_DOWN CP_LEFT CP_RIGHT TOUCH HOME"
).split()


def test_table_is_the_plan_order():
    assert list(BUTTONS) == EXPECTED
    assert len(set(BUTTONS)) == len(BUTTONS) == 24


def test_pad_bits_are_libctru_key_bits():
    assert PAD_BITS == {
        "A": 0, "B": 1, "SELECT": 2, "START": 3, "RIGHT": 4, "LEFT": 5,
        "UP": 6, "DOWN": 7, "R": 8, "L": 9, "X": 10, "Y": 11,
    }  # fmt: skip


def test_lookup_helpers():
    assert is_button("ZL") and not is_button("POWER")
    assert index_of("HOME") == 23


def test_header_has_same_names_in_same_order():
    lines = [ln for ln in gen_header().splitlines() if ln.startswith("#define BTN_")]
    defines = [ln.split()[1:] for ln in lines]
    assert defines[:-1] == [[f"BTN_{n}", str(i)] for i, n in enumerate(EXPECTED)]
    assert defines[-1] == ["BTN_COUNT", "24"]
