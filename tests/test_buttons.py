import re
from pathlib import Path

from threeds_mcp.buttons import BUTTONS, PAD_BITS, gen_header, index_of, is_button

ROOT = Path(__file__).resolve().parent.parent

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
    header = gen_header()
    assert re.findall(r"\bMCP_IN_(\w+),", header) == list(EXPECTED)
    assert re.findall(r'^\t"(\w+)",$', header, re.M) == list(EXPECTED)


def test_the_test_apps_header_is_the_generated_one():
    assert (ROOT / "testapp/source/buttons.h").read_text() == gen_header(), (
        "regenerate: python -m threeds_mcp.buttons > testapp/source/buttons.h"
    )


def test_the_test_apps_edge_log_names_match_the_table():
    edges_c = (ROOT / "testapp/core/edges.c").read_text()
    table = re.search(r"kNames\[MCP_N_INPUTS\] = \{(.*?)\};", edges_c, re.S).group(1)
    assert re.findall(r'"(\w+)"', table) == list(EXPECTED)
    edges_h = (ROOT / "testapp/core/edges.h").read_text()
    assert re.search(r"#define MCP_N_INPUTS (\d+)u", edges_h).group(1) == str(len(EXPECTED))
    assert re.search(r"#define MCP_IN_HOME_BIT (\d+)u", edges_h).group(1) == str(EXPECTED.index("HOME"))
