"""tools/rosalina_shots.py against a stub link client (no console, no sockets)."""

from __future__ import annotations

import importlib.util
import struct
import sys
from pathlib import Path

import pytest

from threeds_mcp.link import client as link_client
from threeds_mcp.link import frames
from threeds_mcp.screens.image import Pixels, encode_png

TOOL = Path(__file__).resolve().parents[2] / "tools" / "rosalina_shots.py"
_spec = importlib.util.spec_from_file_location("rosalina_shots_tool", TOOL)
assert _spec is not None and _spec.loader is not None
shots = importlib.util.module_from_spec(_spec)
sys.modules["rosalina_shots_tool"] = shots
_spec.loader.exec_module(shots)


def _result(fill: int, flags: int = 0) -> link_client.ShotResult:
    pix = Pixels(4, 2, bytes([fill]) * 24)
    head = frames.ImageHeader(0, 1, 240, 400, 720, flags, 288000, 5)
    return link_client.ShotResult({"top": pix}, {"top": head}, True, False, 288000)


class StubLink:
    def __init__(self, plan: list) -> None:
        self.plan = plan

    def __enter__(self) -> StubLink:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def shot(self, _wanted: int) -> link_client.ShotResult:
        item = self.plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def status_info(self) -> frames.Status:
        return frames.Status(*range(19))


def _run(tmp_path: Path, plan: list, count: int, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = shots.main(["shots", str(count), "--out", str(tmp_path / "o")], connect=lambda: StubLink(plan))
    return code, capsys.readouterr().out


def test_still_screen_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run(tmp_path, [_result(7) for _ in range(3)], 3, capsys)
    assert code == 0
    assert "PASS H1a-2" in out and "all hashes equal: True" in out
    assert len(list((tmp_path / "o").glob("*.png"))) == 3


def test_changing_screen_and_strip_and_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plan = [_result(1), _result(2, frames.IMAGE_FLAG_STRIP), link_client.LinkLost("gone")]
    code, out = _run(tmp_path, plan, 3, capsys)
    assert code == 1
    assert "all hashes equal: False" in out and "failed=1 strip=1" in out and "FAIL H1a-2" in out


def test_status_prints_fields(capsys: pytest.CaptureFixture[str]) -> None:
    assert shots.main(["status"], connect=lambda: StubLink([])) == 0
    assert "free_system = 9" in capsys.readouterr().out


def _bmp(width: int, height: int, rgb: bytes) -> bytes:
    pad = (-width * 3) % 4
    rows = [b"".join(bytes(rgb[(y * width + x) * 3 : (y * width + x) * 3 + 3][::-1]) for x in range(width)) + b"\0" * pad
            for y in range(height)]
    body = b"".join(reversed(rows))
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
    return head + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(body), 0, 0, 0, 0) + body


def test_compare_bmp_against_png(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rgb = bytes(range(30))  # 5x2
    (tmp_path / "a.bmp").write_bytes(_bmp(5, 2, rgb))
    (tmp_path / "a.png").write_bytes(encode_png(Pixels(5, 2, rgb)))
    assert shots.main(["compare", str(tmp_path / "a.bmp"), str(tmp_path / "a.png")]) == 0
    assert "PASS H1a-4" in capsys.readouterr().out
    other = bytearray(rgb)
    other[3 * 3 + 1] ^= 0xFF  # pixel (3, 0)
    (tmp_path / "b.png").write_bytes(encode_png(Pixels(5, 2, bytes(other))))
    assert shots.main(["compare", str(tmp_path / "a.bmp"), str(tmp_path / "b.png")]) == 1
    assert "1 of 10 pixels differ, box x 3..3 y 0..0" in capsys.readouterr().out
