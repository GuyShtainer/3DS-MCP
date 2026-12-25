"""B5 N2, script.py: T10 (TOML loads to the exact JSON plan; a bad script is refused naming its line), the stock
``slow.toml``, the body caps and the replay loader. Host-side, no socket."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from threeds_mcp.netfix import script
from threeds_mcp.server.results import Reason, Refused

ROOT = Path(__file__).resolve().parents[1]
NET = ROOT / "recipes" / "netfix" / "net"
HEAD = 'format = 1\n[[service]]\nname = "{name}"\nkind = "{kind}"\n'


def _refused(text: str, folder: Path) -> Refused:
    with pytest.raises(Refused) as caught:
        script.load_text(text, folder)
    assert caught.value.reason is Reason.BAD_ARGUMENT
    return caught.value


def test_basic_toml_loads_to_exactly_the_json_plan():
    plan = json.loads((ROOT / "tests" / "data" / "netfix" / "plan_basic.json").read_text())
    assert script.load(NET / "basic.toml") == plan


def test_a_fault_that_does_not_fit_the_protocol_is_refused_with_its_line(tmp_path):
    text = HEAD.format(name="u", kind="udp") + '  [[service.exchange]]\n  name = "x"\n  expect = "A"\n' \
        '  replies = [{ fault = "drop", after_bytes = 1 }]\n'
    error = _refused(text, tmp_path)
    assert "line 8" in error.text and "drop" in error.text and "udp" in error.text


def test_an_out_of_range_param_is_refused_with_its_line(tmp_path):
    text = HEAD.format(name="a", kind="http") + '  [[service.route]]\n  path = "/x"\n' \
        '  replies = [{ fault = "status", code = 700 }]\n'
    assert "line 7" in _refused(text, tmp_path).text


def test_an_unknown_key_is_refused_with_its_line(tmp_path):
    text = HEAD.format(name="a", kind="http") + '  [[service.route]]\n  path = "/x"\n  colour = "red"\n' \
        '  replies = [{ status = 200 }]\n'
    error = _refused(text, tmp_path)
    assert "line 7" in error.text and "colour" in error.text


def test_body_file_stays_inside_the_script_folder_and_bodies_are_capped(tmp_path):
    route = '  [[service.route]]\n  path = "/x"\n  replies = [{{ status = 200, body_file = "{name}" }}]\n'
    head = HEAD.format(name="a", kind="http")
    (tmp_path / "outside.bin").write_bytes(b"x")
    folder = tmp_path / "scripts"
    folder.mkdir()
    assert "line 7" in _refused(head + route.format(name="../outside.bin"), folder).text
    (folder / "big.bin").write_bytes(b"x" * (script.MAX_REPLY_BYTES + 1))
    assert "256" in _refused(head + route.format(name="big.bin"), folder).text
    (folder / "ok.bin").write_bytes(b"x" * script.MAX_REPLY_BYTES)
    routes = "".join(route.format(name="ok.bin").replace('"/x"', f'"/r{i}"') for i in range(9))
    assert "2 MiB" in _refused(head + routes, folder).text


def test_max_minutes_defaults_to_30_and_caps_at_120(tmp_path):
    body = HEAD.format(name="a", kind="http") + '  [[service.route]]\n  path = "/x"\n  replies = [{ status = 200 }]\n'
    assert script.load_text(body, tmp_path)["max_s"] == 1800
    assert script.load_text("max_minutes = 120\n" + body, tmp_path)["max_s"] == 7200
    assert "max_minutes" in _refused("max_minutes = 121\n" + body, tmp_path).text


def test_slow_toml_has_one_timeout_route_and_one_slow_route_on_http():
    plan = script.load(NET / "slow.toml")
    (service,) = plan["services"]
    assert service["kind"] == "http"
    faults = sorted(reply["fault"] for route in service["routes"] for reply in route["replies"])
    assert faults == ["slow", "timeout"]


def test_replay_lines_load_in_order_and_a_bad_line_is_refused_with_its_number(tmp_path):
    good = json.dumps({"service": "api", "method": "GET", "path": "/ping", "status": 200, "body": "pong"})
    tcp = json.dumps({"service": "raw", "expect": "HELLO", "data": "OLLEH"})
    path = tmp_path / "replay.jsonl"
    path.write_text(good + "\n" + tcp + "\n")
    rows = script.load_replay(path)
    assert [row["service"] for row in rows] == ["api", "raw"]
    assert rows[0]["reply"]["body_b64"] == base64.b64encode(b"pong").decode()
    assert rows[1]["expect_hex"] == b"HELLO".hex()
    path.write_text(good + "\n{oops\n")
    with pytest.raises(Refused) as caught:
        script.load_replay(path)
    assert "line 2" in caught.value.text


def test_every_http_path_a_script_serves_is_one_the_app_asks_for():
    source = (NET.parents[2] / "testapp" / "source" / "netfix.c").read_text()
    for name in ("basic.toml", "slow.toml"):
        paths = [route["path"] for service in script.load(NET / name)["services"] for route in service.get("routes", ())]
        assert paths and all(f'"http", "{path}"' in source for path in paths), name
