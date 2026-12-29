"""The screens window (mcp-358): the command that starts and stops it with no real process, and the real Swift program
drawing its own content to a PNG from made-up stream pictures. It never opens on the screen here."""

import io
import os
import signal
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from threeds_mcp import cli, screenswindow
from threeds_mcp.screens.image import Pixels, encode_png

RED, GREEN, BLUE, YELLOW = (220, 20, 20), (20, 200, 20), (30, 30, 220), (230, 220, 20)


class FakeParts:
    def __init__(self, table="", system="darwin"):
        self.table, self.ran, self.started, self.killed = table, [], [], []
        self.out = io.StringIO()
        self.parts = screenswindow.Parts(run=self.run, popen=lambda argv, **kw: self.started.append((argv, kw)),
                                         kill=lambda pid, sig: self.killed.append((pid, sig)), system=system, out=self.out)  # fmt: skip

    def run(self, argv, **kw):
        self.ran.append(argv)
        if argv[0] == screenswindow.PS:
            return subprocess.CompletedProcess(argv, 0, self.table.encode())
        Path(argv[argv.index("-o") + 1]).write_bytes(b"program")
        return subprocess.CompletedProcess(argv, 0, b"")


def test_start_builds_once_and_starts_the_program_on_the_state_folder(isolated_env):
    fake = FakeParts()
    assert screenswindow.main("start", fake.parts) == 0 and screenswindow.main("start", fake.parts) == 0
    assert [a[0] for a in fake.ran].count(screenswindow.XCRUN) == 1  # the source did not change: no second build
    argv, kw = fake.started[0]
    assert argv == [str(screenswindow.app_exe()), os.environ["THREEDS_MCP_STATE_DIR"]] and kw["start_new_session"] is True


def test_a_second_start_opens_no_second_window_and_stop_ends_only_that_program(isolated_env):
    exe = screenswindow.app_exe()
    fake = FakeParts(f"  41 {exe}\n  42 {exe}-other\n  43 /tmp/screens\n")
    assert screenswindow.main("start", fake.parts) == 0
    assert fake.started == [] and screenswindow.OPEN_ALREADY in fake.out.getvalue()
    assert screenswindow.main("stop", fake.parts) == 0
    assert fake.killed == [(41, signal.SIGTERM)]


def test_stop_with_none_open_and_another_system(isolated_env):
    fake = FakeParts()
    assert screenswindow.main("stop", fake.parts) == 0 and fake.killed == [] and screenswindow.NOT_OPEN in fake.out.getvalue()
    linux = FakeParts(system="linux")
    assert screenswindow.main("start", linux.parts) == 1 and linux.ran == []


@pytest.mark.parametrize(("argv", "action"), [(["screens"], "start"), (["screens", "stop"], "stop")])
def test_the_command_reaches_the_module(monkeypatch, argv, action):
    seen = []
    monkeypatch.setattr(screenswindow, "main", lambda command, console_id: seen.append((command, console_id)) or 0)
    assert cli.main(argv) == 0 and seen == [(action, None)]


# ---- the real program -----------------------------------------------------------------------------------------------
def quarters(width, height, colours):
    """An upright picture of four coloured quarters: top left, top right, bottom left, bottom right."""
    rows = bytearray()
    for y in range(height):
        for x in range(width):
            rows += bytes(colours[(y >= height // 2) * 2 + (x >= width // 2)])
    return Pixels(width, height, bytes(rows))


def as_streamed(picture):
    """The picture as the console sends it: on its side, pixel 0 of a stored line being the bottom of the screen."""
    w, h = picture.width, picture.height
    rows = bytearray()
    for x in range(w):
        for p in range(h):
            at = ((h - 1 - p) * w + x) * 3
            rows += picture.rgb[at : at + 3]
    return Pixels(h, w, bytes(rows))


def write_jpeg(folder, name, picture):
    folder.mkdir(parents=True, exist_ok=True)
    png = folder / f"{name}.png"
    png.write_bytes(encode_png(as_streamed(picture)))
    subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "95", str(png), "--out",
                    str(folder / f"{name}.jpg")], check=True, capture_output=True)  # fmt: skip
    png.unlink()


def read_png(data):
    """macOS writes 8-bit RGBA with row filters, which the repo's own reader does not take: ``(width, rows of RGBA)``."""
    pos, idat, width, height = 8, b"", 0, 0
    while pos < len(data):
        length, tag = struct.unpack_from(">I4s", data, pos)
        body = data[pos + 8 : pos + 8 + length]
        if tag == b"IHDR":
            width, height, depth, kind = struct.unpack_from(">IIBB", body)
            assert (depth, kind) == (8, 6)
        elif tag == b"IDAT":
            idat += body
        pos += 12 + length
    raw, size, rows, above = zlib.decompress(idat), width * 4, [], bytes(width * 4)
    for y in range(height):
        mode, line = raw[y * (size + 1)], bytearray(raw[y * (size + 1) + 1 : (y + 1) * (size + 1)])
        for i in range(size):
            a, b, c = (line[i - 4] if i >= 4 else 0), above[i], (above[i - 4] if i >= 4 else 0)
            paeth = min((a, b, c), key=lambda v: abs(a + b - c - v))
            line[i] = (line[i] + (0, a, b, (a + b) // 2, paeth)[mode]) & 255
        rows.append(bytes(line))
        above = rows[-1]
    return width, rows


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    if sys.platform != "darwin" or subprocess.run([screenswindow.XCRUN, "--find", "swiftc"], capture_output=True).returncode != 0:
        pytest.skip("no swiftc here (xcode-select --install): the Swift window cannot be tried")
    exe = tmp_path_factory.mktemp("screens") / "screens"
    subprocess.run([screenswindow.XCRUN, "swiftc", "-swift-version", "6", "-warnings-as-errors", "-o", str(exe),
                    str(screenswindow.source_file())], check=True, timeout=screenswindow.COMPILE_TIMEOUT_S)  # fmt: skip
    return exe


def test_the_window_draws_every_console_upright_and_says_how_old_a_picture_is(program, tmp_path):
    state = tmp_path / "state"
    for folder in (state / "live", state / "consoles" / "o3" / "live"):
        write_jpeg(folder, "top", quarters(400, 240, (RED, GREEN, BLUE, YELLOW)))
        write_jpeg(folder, "bottom", quarters(320, 240, (YELLOW, BLUE, GREEN, RED)))
    old = time.time() - 42
    for name in ("top", "bottom"):
        os.utime(state / "consoles" / "o3" / "live" / f"{name}.jpg", (old, old))
    out = tmp_path / "window.png"
    done = subprocess.run([str(program), str(state), "--snapshot", str(out)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines == ["n1: live", "o3: reconnecting\u2026"], lines  # 42 s without news: no counter, no "live"
    width, rows = read_png(out.read_bytes())
    scale = width / 840  # two consoles of 420 points each

    def colour(x, y):
        at = int(x * scale) * 4
        return tuple(rows[int(y * scale)][at : at + 3])

    def near(x, y, want):
        got = colour(x, y)
        assert max(abs(a - b) for a, b in zip(got, want, strict=True)) < 70, (x, y, got, want)

    def dim(colour, bright):
        return tuple(round(c * bright) for c in colour)

    # the top picture is 420 x 252 from y 18; the bottom one 336 x 252 from y 270, 42 in from the column's sides
    for left, bright in ((0, 1.0), (420, 0.35)):  # a picture without news is dimmed
        near(left + 100, 80, dim(RED, bright)), near(left + 320, 80, dim(GREEN, bright)), near(left + 100, 200, dim(BLUE, bright)), near(left + 320, 200, dim(YELLOW, bright))
        near(left + 120, 330, dim(YELLOW, bright)), near(left + 300, 330, dim(BLUE, bright)), near(left + 120, 460, dim(GREEN, bright)), near(left + 300, 460, dim(RED, bright))
