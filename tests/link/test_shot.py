"""SHOT against the real console core: the ``fakeconsole`` host tool, built here with the Mac's C compiler (the one
exception Guy allowed on 2026-11-18) and run as a subprocess. Skipped with a reason when there is no C compiler."""

import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from tests.fakes.screens import make_screen_rig

HOST_DIR = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "host"
KEY = bytes(range(32))
KEY_HEX = KEY.hex()
LINES = {0: 400, 1: 320, 2: 400}
NAMES = {0: "top", 1: "bottom", 2: "top_right"}


@pytest.fixture(scope="session")
def fakeconsole(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("make") is None or not any(shutil.which(cc) for cc in ("cc", "clang", "gcc")):
        pytest.skip("no C compiler (cc, clang or gcc) or make on this machine: the fake console cannot be built")
    build = tmp_path_factory.mktemp("fakeconsole")
    target = build / "fakeconsole"
    done = subprocess.run(["make", "-C", str(HOST_DIR), f"BUILD={build}", str(target)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return target


class Fake:
    """One fakeconsole child on a free loopback port."""

    def __init__(self, binary: Path, *options: str, key_hex: str = KEY_HEX) -> None:
        self.proc = subprocess.Popen(
            [str(binary), "--port", "0", "--idle-s", "20", "--key-hex", key_hex, *options],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
        line = self.proc.stdout.readline()
        assert line.startswith("port "), line
        self.port = int(line.split()[1])

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=5)
        self.proc.stdout.close()


@pytest.fixture
def start(fakeconsole):
    started: list[Fake] = []

    def make(*options: str, key_hex: str = KEY_HEX) -> Fake:
        fake = Fake(fakeconsole, *options, key_hex=key_hex)
        started.append(fake)
        return fake

    yield make
    for fake in started:
        fake.stop()


def client(port: int, key: bytes = KEY) -> link.LinkClient:
    return link.LinkClient("127.0.0.1", port, key, io_timeout=5.0)


# ---- the expected picture: the fake's px_pattern (plat_posix.c), stored through the format the fake paints it in ----
def expected_rgb(screen: int, fmt: int, x: int, y: int) -> tuple[int, int, int]:
    col, row = x, 239 - y  # stored line = screen column; stored pixel 0 = bottom row
    red, green, blue = (col * 7 + screen * 40) & 255, (row * 3 + col) & 255, (col ^ row) & 255
    e5 = lambda v: (v << 3) | (v >> 2)  # noqa: E731
    if fmt in (0, 1):
        return red, green, blue
    if fmt == 2:
        g6 = green >> 2
        return e5(red >> 3), (g6 << 2) | (g6 >> 4), e5(blue >> 3)
    if fmt == 3:
        return e5(red >> 3), e5(green >> 3), e5(blue >> 3)
    return (red >> 4) * 17, (green >> 4) * 17, (blue >> 4) * 17


def expected_picture(screen: int, fmt: int, width: int) -> bytes:
    return bytes(c for y in range(240) for x in range(width) for c in expected_rgb(screen, fmt, x, y))


def assert_screen(result: link.ShotResult, screen: int, fmt: int, width: int | None = None) -> None:
    pic = result.pixels[NAMES[screen]]
    width = width or LINES[screen]
    assert (pic.width, pic.height) == (width, 240)
    assert pic.rgb == expected_picture(screen, fmt, width)


# ---- the done-when rows ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("fmt", [0, 1, 2, 3, 4])
def test_shot_of_both_screens_equals_the_fakes_source_picture(start, fmt):
    fake = start("--fmt", str(fmt))
    with client(fake.port) as c:
        result = c.shot(frames.SCREEN_TOP | frames.SCREEN_BOTTOM)
    assert set(result.pixels) == {"top", "bottom"}
    assert_screen(result, 0, fmt)
    assert_screen(result, 1, fmt)
    assert result.authenticated and not result.late_torn


def test_shot_with_a_padded_stride_skips_the_pad(start):
    fake = start("--fmt", "2", "--stride", "512")
    with client(fake.port) as c:
        result = c.shot(frames.SCREEN_TOP)
    assert result.headers["top"].stride == 512
    assert_screen(result, 0, 2)


def test_shot_of_the_wide_top_screen(start):
    fake = start("--fmt", "1", "--top-wide")
    with client(fake.port) as c:
        result = c.shot(frames.SCREEN_TOP)
    assert result.headers["top"].lines == 800
    assert_screen(result, 0, 1, width=800)


def test_right_eye_in_3d_and_silently_absent_in_2d(start):
    fake3d = start("--fmt", "2", "--top-3d")
    with client(fake3d.port) as c:
        result = c.shot(frames.SCREEN_TOP | frames.SCREEN_RIGHT_EYE)
    assert set(result.pixels) == {"top", "top_right"}
    assert_screen(result, 2, 2)
    fake2d = start("--fmt", "2")
    with client(fake2d.port) as c:
        assert set(c.shot(frames.SCREEN_TOP | frames.SCREEN_RIGHT_EYE).pixels) == {"top"}


def test_strip_route_while_the_menu_is_open(start):
    fake = start("--fmt", "2", "--menu")
    with client(fake.port) as c:
        result = c.shot(frames.SCREEN_TOP | frames.SCREEN_BOTTOM)
    assert all(h.flags & frames.IMAGE_FLAG_STRIP for h in result.headers.values())
    assert_screen(result, 1, 2)


def test_unhashed_shot_is_marked_unauthenticated(start):
    fake = start()
    with client(fake.port) as c:
        result = c.shot(frames.SCREEN_BOTTOM, hashed=False)
    assert not result.authenticated
    assert_screen(result, 1, 2)


def test_ping_status_and_two_shots_on_one_connection(start):
    fake = start()
    with client(fake.port) as c:
        c.ping()
        assert len(c.status()) == 136  # the fake sends CMD_STATUS_LEN (94 since M1c-1, 120 since the M8b-2 fix) (frames.STATUS_LEN is the 72-byte minimum)
        assert c.shot(frames.SCREEN_TOP).pixels == c.shot(frames.SCREEN_TOP).pixels


def test_wrong_key_is_bad_key_and_nothing_else_is_sent(start):
    fake = start()
    with pytest.raises(link.LinkBadKey):
        client(fake.port, key=bytes(32)).connect()


def test_console_without_a_key_is_not_paired(fakeconsole):
    proc = subprocess.Popen([str(fakeconsole), "--port", "0", "--idle-s", "20"], stdout=subprocess.PIPE, text=True)
    try:
        port = int(proc.stdout.readline().split()[1])
        with pytest.raises(link.LinkNotPaired):
            client(port).connect()
    finally:
        proc.kill()
        proc.wait(timeout=5)
        proc.stdout.close()


def test_jpeg_and_bad_framebuffer_are_console_errors(start):
    with client(start().port) as c, pytest.raises(link.ConsoleError) as unsupported:
        c.shot(frames.SCREEN_TOP, fmt=1)
    assert unsupported.value.name == "UNSUPPORTED"
    with client(start("--top-addr", "10000000").port) as c, pytest.raises(link.ConsoleError) as bad:
        c.shot(frames.SCREEN_TOP)
    assert bad.value.name == "BAD_FB"


def test_nothing_listening_is_unreachable():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(link.LinkUnreachable):
        client(port).connect()


# ---- a dropped connection mid-shot ---------------------------------------------------------------------------------
class CuttingProxy:
    """Forwards bytes both ways and closes both sides after ``cut_after`` console-to-Mac bytes."""

    def __init__(self, target_port: int, cut_after: int) -> None:
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self._target, self._cut = target_port, cut_after
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        mac, _ = self.server.accept()
        console = socket.create_connection(("127.0.0.1", self._target))

        def up() -> None:
            try:
                while data := mac.recv(65536):
                    console.sendall(data)
            except OSError:
                pass

        threading.Thread(target=up, daemon=True).start()
        sent = 0
        try:
            while data := console.recv(65536):
                data = data[: self._cut - sent]
                mac.sendall(data)
                sent += len(data)
                if sent >= self._cut:
                    break
        except OSError:
            pass
        finally:
            for s in (mac, console, self.server):
                s.close()


def test_connection_dropped_mid_shot_is_lost(start):
    fake = start()
    proxy = CuttingProxy(fake.port, cut_after=100_000)  # past the headers, inside the body
    with pytest.raises(link.LinkLost), client(proxy.port) as c:
        c.shot(frames.SCREEN_TOP | frames.SCREEN_BOTTOM)


# ---- the tool: n3ds_screenshot route="link" --------------------------------------------------------------------------
pytestmark_tool = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def target_for(monkeypatch, port: int, key: bytes = KEY) -> None:
    monkeypatch.setattr(link, "default_link_target", lambda: link.LinkTarget("127.0.0.1", key, port))


@pytest.mark.anyio
async def test_tool_ok_refused_and_failed(start, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, start("--fmt", "2").port)
    text = await rig.text("n3ds_screenshot", which="both", route="link")
    assert text.startswith("OK") and '"route": "link"' in text, text
    target_for(monkeypatch, start().port, key=bytes([7]) * 32)
    text = await rig.text("n3ds_screenshot", route="link")
    assert text.startswith("REFUSED link_bad_key"), text
    target_for(monkeypatch, CuttingProxy(start().port, 100_000).port)
    text = await rig.text("n3ds_screenshot", which="both", route="link")
    assert text.startswith("FAILED link_lost"), text
    target_for(monkeypatch, start("--top-addr", "10000000").port)
    assert (await rig.text("n3ds_screenshot", route="link")).startswith("FAILED link_error")
    monkeypatch.setattr(link, "default_link_target", lambda: None)
    assert (await rig.text("n3ds_screenshot", route="link")).startswith("REFUSED link_not_paired")
