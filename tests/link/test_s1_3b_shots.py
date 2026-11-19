"""S1-3b (G1 rev4 2026-11-19, Guy's answers): the right eye on every route with its exact words, the eyes never swapped,
split headers in any order (never a screen twice; whole and strip ascending), split_gap_ms and held_at_take, and the tool
text. None of these is skipped or optional."""

import hashlib
import re
import threading

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.test_rules import KEY, NC, Script
from tests.link.test_shot import expected_picture
from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import auth, frames
from threeds_mcp.screens import tools as screen_tools
from threeds_mcp.screens.tools import RIGHT_EYE_MAY_EXIST, RIGHT_EYE_TOOL_TEXT

pytestmark = pytest.mark.anyio

LEFT_ONLY = "the top screen was in 3D; this shot has the left eye only; ask again with right_eye=true for both eyes"
NO_BUFFER = "the console reported no separate right-eye buffer"
TICKS_PER_MS = frames.TICKS_PER_SECOND / 1000


@pytest.fixture
def anyio_backend():
    return "asyncio"


def target_for(monkeypatch, port: int, key: bytes = bytes(range(32))) -> None:
    monkeypatch.setattr(link, "default_link_target", lambda: link.LinkTarget("127.0.0.1", key, port))


class Repeating(Script):
    """A scripted console that serves every connection, each on its own thread (the tool detects the route, then shoots)."""

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn) -> None:
        one = Script.__new__(Script)
        one.conn, one.seq, one.session, one.rx_buffer, one.scenario = conn, 0, None, b"", self.scenario
        try:
            one.read_frame()  # HELLO
            one.send(frames.T_HELLO_R, frames.encode_hello_r(frames.HelloR(3, 1, 13, 4, b"\0\0\0\0", 1, 3, NC)), key=None)
            request = one.read_frame()
            nm = request.payload[1:17]
            one.send(frames.T_AUTH_R, auth.expected_auth_r(KEY, nm, NC), key=None)
            one.session = auth.session_key(KEY, NC, nm)
            one.scenario(one)
        except (OSError, ConnectionError, frames.FrameError):
            pass
        finally:
            conn.close()


def spy_results(monkeypatch) -> list[link.ShotResult]:
    seen: list[link.ShotResult] = []
    real = link.LinkClient.shot

    def shot(self, screens=3, **kw):
        result = real(self, screens, **kw)
        seen.append(result)
        return result

    monkeypatch.setattr(link.LinkClient, "shot", shot)
    return seen


def test_the_exact_words_and_the_tool_sentence():
    assert RIGHT_EYE_MAY_EXIST == LEFT_ONLY
    assert RIGHT_EYE_TOOL_TEXT == (
        "Pass right_eye=true when you need the stereo pair: the projects on this console draw in stereo 3D, and the right eye "
        "is the only way to see depth or a fault in one eye. It costs about one more top image of time."
    )


async def test_the_screenshot_tool_description_tells_the_ai_to_pass_right_eye(isolated_env):
    rig = make_screen_rig(state_dir())
    listed = await rig.harness.mcp.list_tools()
    description = " ".join(next(t for t in listed if t.name == "n3ds_screenshot").description.split())
    assert "Pass right_eye=true when you need the stereo pair" in description
    assert "the only way to see depth or a fault in one eye" in description and "about one more top image of time" in description
    assert LEFT_ONLY in description


# ---- the link route, the real core's fake: a 3D top with distinct eyes ------------------------------------------------
async def test_link_3d_without_right_eye_has_the_exact_words_and_the_left_eye(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    seen = spy_results(monkeypatch)
    target_for(monkeypatch, fake("--fmt", "2", "--top-3d").port)
    text = await rig.text("n3ds_screenshot", which="both", right_eye=False, route="link")
    assert text.startswith("OK") and LEFT_ONLY in text and '"right_eye_sent": false' in text
    assert set(seen[0].pixels) == {"top", "bottom"}
    assert seen[0].pixels["top"].rgb == expected_picture(0, 2, 400)


async def test_link_3d_with_right_eye_sends_both_eyes_never_swapped(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    seen = spy_results(monkeypatch)
    target_for(monkeypatch, fake("--fmt", "2", "--top-3d").port)
    text = await rig.text("n3ds_screenshot", which="both", right_eye=True, route="link")
    assert text.startswith("OK") and '"right_eye_sent": true' in text and "left eye only" not in text
    left, right = seen[0].pixels["top"].rgb, seen[0].pixels["top_right"].rgb
    assert left == expected_picture(0, 2, 400) and right == expected_picture(2, 2, 400) and left != right


async def test_link_2d_top_right_eye_true_and_false(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2").port)
    off = await rig.text("n3ds_screenshot", which="top", right_eye=False, route="link")
    assert off.startswith("OK") and "left eye only" not in off and NO_BUFFER not in off and '"right_eye_sent": false' in off
    on = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="link")
    assert on.startswith("OK") and NO_BUFFER in on and "left eye only" not in on and '"right_eye_sent": false' in on


def same_address_3d(s: Script) -> None:
    """The console in 3D mode with both eyes on one address: the top image flagged 3d, no right eye follows."""
    s.read_frame()
    body = bytes(range(256)) * (192000 // 256)
    head = frames.encode_image_header(frames.ImageHeader(0, 2, 240, 400, 480, frames.IMAGE_FLAG_3D, 192000, 7))
    s.send(frames.T_OK, head)
    for i in range(0, len(body), 16384):
        s.send(frames.T_DATA, body[i : i + 16384])
    s.send(frames.T_END, len(body).to_bytes(8, "little") + hashlib.sha256(body).digest(), frames.END_FLAG_HASH)
    try:
        s.conn.settimeout(2)
        s.conn.recv(1)
    except OSError:
        pass


async def test_link_3d_same_address_right_eye_false_says_left_only(monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, Repeating(same_address_3d).port, KEY)
    text = await rig.text("n3ds_screenshot", which="top", right_eye=False, route="link")
    assert text.startswith("OK") and LEFT_ONLY in text and '"right_eye_sent": false' in text


async def test_link_3d_same_address_right_eye_true_says_no_separate_buffer(monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, Repeating(same_address_3d).port, KEY)
    text = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="link")
    assert text.startswith("OK") and NO_BUFFER in text and "left eye only" not in text and '"right_eye_sent": false' in text


# ---- the stock route: Rosalina writes the right-eye file when it is in 3D with distinct buffers -------------------------
async def test_stock_right_eye_file_listed_and_not_asked_says_left_only(isolated_env):
    rig = make_screen_rig(state_dir(), slider_up=True)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    text = await rig.text("n3ds_screenshot", which="top", right_eye=False, route="stock")
    assert text.startswith("OK") and LEFT_ONLY in text and '"right_eye_sent": false' in text


async def test_stock_right_eye_asked_sends_both_eyes_never_swapped(isolated_env, monkeypatch):
    rig = make_screen_rig(state_dir(), slider_up=True)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    seen = []
    real = type(rig.screens).capture

    async def capture(self, session, captures):
        result = await real(self, session, captures)
        seen.append(result)
        return result

    monkeypatch.setattr(type(rig.screens), "capture", capture)
    text = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="stock")
    assert text.startswith("OK") and '"right_eye_sent": true' in text and "left eye only" not in text
    left, right = seen[0].pixels["top"].rgb, seen[0].pixels["top_right"].rgb
    assert left != right
    assert (left[0], left[1], left[2]) == (0, 0, 90) and (right[0], right[1], right[2]) == (255, 255, 20)  # pixel (0, 0) of each


@pytest.mark.parametrize("asked", [False, True])
async def test_stock_no_right_eye_file_is_the_same_address_or_2d_case(isolated_env, asked):
    rig = make_screen_rig(state_dir(), slider_up=False)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    text = await rig.text("n3ds_screenshot", which="top", right_eye=asked, route="stock")
    assert text.startswith("OK") and "left eye only" not in text and '"right_eye_sent": false' in text
    assert (NO_BUFFER in text) is asked


# ---- split headers: any order, no screen twice; whole and strip ascending -------------------------------------------------
def image_header(screen: int, flags: int, tick: int) -> bytes:
    lines = 320 if screen == 1 else 400
    return frames.encode_image_header(frames.ImageHeader(screen, 2, 240, lines, 480, flags, lines * 480, tick))


def send_shot(order: list[tuple[int, int, int]]):
    """A scripted console answering one SHOT with the headers ``order`` = (screen, flags, tick) and matching bytes."""

    def scenario(s: Script) -> None:
        s.read_frame()
        body = b"".join(bytes([FILL[screen]]) * ((320 if screen == 1 else 400) * 480) for screen, _f, _t in order)
        s.send(frames.T_OK, b"".join(image_header(*h) for h in order))
        for i in range(0, len(body), 16384):
            s.send(frames.T_DATA, body[i : i + 16384])
        s.send(frames.T_END, len(body).to_bytes(8, "little") + hashlib.sha256(body).digest(), frames.END_FLAG_HASH)
        try:
            s.conn.settimeout(2)
            s.conn.recv(1)
        except OSError:
            pass

    return scenario


def take(order: list[tuple[int, int, int]], mask: int = 3) -> link.ShotResult:
    script = Script(send_shot(order))
    with link.LinkClient("127.0.0.1", script.port, KEY, io_timeout=3.0) as c:
        return c.shot(mask)


FILL = {0: 0x00, 1: 0xFF, 2: 0x55}  # RGB565 black, white, grey: three different pictures
SPLIT = frames.IMAGE_FLAG_SPLIT
STRIP = frames.IMAGE_FLAG_STRIP


def test_split_in_capture_order_bottom_then_top_parses_and_gives_the_gap():
    result = take([(1, SPLIT, 1000), (0, SPLIT, 1000 + int(12.5 * TICKS_PER_MS))])
    assert set(result.pixels) == {"top", "bottom"}
    assert result.split_gap_ms == pytest.approx(12.5, abs=0.01)
    assert result.pixels["bottom"].rgb[:3] == bytes([255, 255, 255]) and result.pixels["top"].rgb[:3] == bytes([0, 0, 0])


def test_split_with_the_eyes_first_and_the_bottom_last_parses():
    result = take([(0, SPLIT, 50), (2, SPLIT, 50), (1, SPLIT, 50 + int(3 * TICKS_PER_MS))], mask=7)
    assert set(result.pixels) == {"top", "top_right", "bottom"} and result.split_gap_ms == pytest.approx(3.0, abs=0.01)


def test_split_in_ascending_order_still_parses_and_a_whole_shot_has_no_gap():
    assert take([(0, SPLIT, 10), (1, SPLIT, 20)]).split_gap_ms is not None
    assert take([(0, 0, 10), (1, 0, 20)]).split_gap_ms is None


def test_a_split_header_with_tick_0_makes_the_gap_unknown():
    """S1: a screen captured after the headers went out has tick 0 on the wire; the gap is then in the timing record."""
    assert take([(0, SPLIT, 1000), (1, SPLIT, 0)]).split_gap_ms is None


@pytest.mark.parametrize("order", [
    [(0, SPLIT, 1), (0, SPLIT, 2)],  # a screen twice, split
    [(1, SPLIT, 1), (0, SPLIT, 2), (1, SPLIT, 3)],  # a screen twice, split, with another between
    [(0, 0, 1), (0, 0, 2)],  # a screen twice, whole
    [(1, 0, 1), (0, 0, 2)],  # descending, whole
    [(1, STRIP, 1), (0, STRIP, 2)],  # descending, strip
    [(1, SPLIT, 1), (0, 0, 2)],  # split on one screen only
])
def test_a_screen_twice_a_descending_whole_or_strip_and_a_half_split_are_bad_frames(order):
    with pytest.raises(link.LinkProtocolError):
        take(order)


async def test_the_reply_carries_split_gap_ms_and_held_at_take(monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, Repeating(send_shot([(1, SPLIT, 1000), (0, SPLIT, 1000 + int(20 * TICKS_PER_MS))])).port, KEY)
    text = await rig.text("n3ds_screenshot", which="both", route="link")
    assert text.startswith("OK") and re.search(r'"split_gap_ms": (19\.9\d*|20\.0\d*)', text), text
    assert '"held_at_take": null' in text
