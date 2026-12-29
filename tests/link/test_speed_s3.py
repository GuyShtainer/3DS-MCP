"""SPEED-PLAN S3: a JPEG shot the encoder never got time for falls back to raw (T9), and a joint screenshot step with no format
named is a JPEG from quality 1 while a named format is kept (T10)."""

from dataclasses import replace

import pytest

from tests import test_together
from tests.fakes.screens import make_screen_rig
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixture
from tests.link.test_s1_3_shots import target_for
from tests.test_together import plan
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.screens import tools as screen_tools
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import ResultClass, ToolResult, ok

pytestmark = pytest.mark.anyio
IO = 0


def spy_shots(monkeypatch, refuse=None) -> list[tuple[int, int]]:
    """``(format, quality)`` of every SHOT; ``refuse`` is raised for a JPEG one."""
    asked: list[tuple[int, int]] = []
    real = link.LinkClient.shot

    def shot(self, screens=3, **kw):  # noqa: ANN001, ANN003
        asked.append((kw.get("fmt", 0), kw.get("quality", 0)))
        if refuse is not None and kw.get("fmt") == 1:
            raise refuse
        return real(self, screens, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", shot)
    return asked


def io_code() -> int:
    return next(code for code in range(64) if frames.error_name(code) == "IO")


@pytest.mark.parametrize("detail", [0, 1])
async def test_a_jpeg_io_answer_with_detail_0_becomes_one_raw_shot(fake, monkeypatch, isolated_env, detail):
    """T9. Red on today's code: the IO answer is the call's error. Another detail stays an error."""
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg").port)
    asked = spy_shots(monkeypatch, link.ConsoleError(io_code(), detail))
    rig = make_screen_rig(isolated_env)
    text = await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")
    if detail == 0:
        assert text.startswith("OK") and "raw shot instead" in text, text
        assert [fmt for fmt, _ in asked] == [1, 0], asked
    else:
        assert text.startswith("FAILED") and [fmt for fmt, _ in asked] == [1], text


@pytest.mark.parametrize(("start", "shot"), [(screen_tools.JOINT_STEP_QUALITY, (1, 1)), (None, (1, 3))])
async def test_the_shot_starts_at_the_quality_the_joint_call_set(fake, monkeypatch, isolated_env, start, shot):
    """T10, the shot's end. Red when the JPEG shot starts at the best quality whatever was set."""
    target_for(monkeypatch, fake("--fmt", "2", "--jpeg").port)
    asked = spy_shots(monkeypatch)
    rig = make_screen_rig(isolated_env)
    mark = screen_tools.jpeg_start.set(start)
    try:
        assert (await rig.text("n3ds_screenshot", which="top", route="link", format="jpeg")).startswith("OK")
    finally:
        screen_tools.jpeg_start.reset(mark)
    assert asked == [shot], asked


async def test_a_joint_step_with_no_format_is_jpeg_and_a_named_one_is_kept(monkeypatch):
    """T10, the joint call's end. Red on today's code: the step with no format is raw and no start quality is set."""
    seen: list[tuple[str, str, int | None]] = []
    real = test_together.step_specs

    def specs(box):  # noqa: ANN001
        async def n3ds_screenshot(session: GateSession, route: str = "auto", format: str = "raw") -> ToolResult:  # noqa: A002
            seen.append((box[0].slot.console_id, format, screen_tools.jpeg_start.get()))
            return ok("taken")

        return [spec if spec.name != "n3ds_screenshot" else replace(spec, fn=n3ds_screenshot) for spec in real(box)]

    monkeypatch.setattr(test_together, "step_specs", specs)
    b = test_together.bench()
    shot = {"tool": "n3ds_screenshot"}
    got = await b.run([plan("n1", shot, {**shot, "args": {"format": "jpeg"}}), plan("n2", {**shot, "args": {"format": "raw"}})])
    assert got.cls is ResultClass.OK, got.text
    assert sorted(seen, key=str) == sorted([("n1", "jpeg", 1), ("n1", "jpeg", None), ("n2", "raw", None)], key=str), seen
    assert screen_tools.jpeg_start.get() is None
