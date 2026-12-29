"""Fast control S0: the server tells the client how to be fast, replies are shorter with no safety word lost, and the
run logs can be read for times only (SPEED-PLAN tests T1 to T3)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.server_helpers import build
from tests.test_public_tool_text import served_tools
from tests.test_together import bench, ls, plan
from threeds_mcp.input import tools as input_tools
from threeds_mcp.server.gate import TOGETHER_STEP_TOOLS
from threeds_mcp.server.results import ResultClass, ToolResult, failed, ok

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
READER = ROOT / "tools" / "speed_times.py"


# ---- T1: the instructions -------------------------------------------------------------------------------------------
async def test_the_instructions_are_given_short_and_name_real_tools():
    text = build().mcp.instructions
    assert text and len(text) < 1500
    named = set(re.findall(r"n3ds_[a-z0-9_]+", text))
    assert {"n3ds_stream_start", "n3ds_screen", "n3ds_together", "n3ds_screenshot"} <= named
    assert named <= {tool.name for tool in await served_tools()}
    # what they tell the client to put in a joint call is something a joint call takes
    steps = named - {"n3ds_stream_start", "n3ds_screen", "n3ds_together"}
    assert steps and steps <= TOGETHER_STEP_TOOLS
    for words in ('which="both"', "full size", "n3ds_together", "slower single picture"):
        assert words in text


# ---- T2: short replies, no safety word lost ------------------------------------------------------------------------
def _payload(result: ToolResult) -> dict:
    text = result.render()
    return json.loads(text[text.index("\n{") + 1 :])


async def test_a_reply_is_compact_json_and_keeps_every_word():
    titles = ok("2 titles", titles=[{"id": "0001", "name": "a"}], console="n1", notice="look first")
    bad = failed_latched = ToolResult(ResultClass.UNKNOWN, None, "lost; cure: ask a person; not proven",
                                      {"console": "n1", "total_ms": 0}, "the reply was lost")  # fmt: skip
    for result in (titles, bad, failed_latched):
        rendered = result.render()
        assert "\n  " not in rendered and '": ' not in rendered
        assert '"console":"n1"' in rendered
    assert bad.render().startswith("LATCH SET (the reply was lost). UNKNOWN: lost; cure: ask a person; not proven\n")
    assert _payload(titles)["notice"] == "look first"


async def test_a_press_reply_leaves_out_total_ms_and_steps():
    async def play(script):
        return SimpleNamespace(ok=True, error="")

    session = SimpleNamespace(console=SimpleNamespace(calibration=build().rig.console.calibration), play=play)
    spec = next(s for s in input_tools.input_specs(lambda: "L+Y") if s.name == "n3ds_press")
    got = await spec.fn(session, ["A"])
    assert got.cls is ResultClass.OK and got.text and "total_ms" not in got.render() and '"steps"' not in got.render()


async def test_a_joint_reply_gives_an_ok_step_in_one_line_and_a_bad_one_in_full():
    b = bench()
    b.consoles["n2"].fail = ResultClass.FAILED
    got = await b.run([plan("n1", ls(), ls()), plan("n2", ls(), ls())])
    consoles = _payload(got)["consoles"]
    good = consoles["n1"]["results"][0]
    assert set(good) == {"step", "data"} and good["step"] == "n3ds_ls OK: n3ds_ls done"
    assert good["data"]["path"] == "sdmc:/3ds"
    bad = consoles["n2"]["results"][0]
    assert bad == got.data["consoles"]["n2"]["results"][0]  # as today, field for field
    assert bad["class"] == "FAILED" and bad["reason"] == "link_error" and bad["text"].startswith("no")  # with its cure line
    assert got.render().splitlines()[1].startswith("n2: FAILED")  # the console's name stays on its line
    assert got.data["consoles"]["n1"]["results"][0]["class"] == "OK"  # the data itself is whole


# ---- T3: the time reader --------------------------------------------------------------------------------------------
def test_the_time_reader_shows_names_and_seconds_only(tmp_path):
    secret_path, address = "sdmc:/secret/place.bin", "192.0.2.77"
    base = {"args": {"path": secret_path, "host": address}, "class": "OK", "text": address}
    lines = [
        base | {"tool": "n3ds_press", "anchor_wall": 1800000000.25, "_t": "2027-01-15T08:00:01Z"},
        base | {"tool": "n3ds_screen", "anchor_wall": 1800000002.75, "_t": "2027-01-15T08:00:03Z"},
        base | {"tool": f"{address} {secret_path}", "anchor_wall": 1800000004.0, "_t": "2027-01-15T08:00:04Z"},
    ]
    log = tmp_path / "transcript.jsonl"
    log.write_text("".join(json.dumps(line) + "\n" for line in lines) + "not json " + address + "\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-I", str(READER), str(tmp_path), str(tmp_path / address)],
                          capture_output=True, text=True, check=False)  # fmt: skip
    said = done.stdout + done.stderr
    for hidden in (secret_path, "secret", address, str(tmp_path)):
        assert hidden not in said
    rows = [row.split() for row in done.stdout.splitlines()]
    assert ["n3ds_press", "-", "0.8"] in rows and ["n3ds_screen", "2.50", "0.2"] in rows and ["?", "1.25", "0.0"] in rows
