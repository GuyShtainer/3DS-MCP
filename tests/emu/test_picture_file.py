"""T1.1, T1.2 and T1.7 of EMU-PLAN (item 362): ``fakeconsole --screen-file``. The real fake console, the link's own screenshot
call, and a small writer of the shared picture file in place of the bridge. No emulator, loopback only, throwaway key."""

import mmap
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests.link._shared import HOST_DIR, KEY, KEY_HEX
from threeds_mcp.link import client as link
from threeds_mcp.link import frames

# screenfile.h
FILE_BYTES, BUFFERS, BOTTOM_AT = 2621440, (16384, 1097728), 384000
RUNNING, FROZEN = 1, 5
TITLE = 0x000400000F3DE7E0  # made up (tools/r14_fake_ids.txt)
BOTH = frames.SCREEN_TOP | frames.SCREEN_BOTTOM
RED, GREEN, BLUE, WHITE = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)


class Writer:
    """The bridge's side of the file: a picture goes into the hidden buffer, the sequence number moves last; a thread beats."""

    def __init__(self, path: Path, *, beating: bool = True) -> None:
        path.write_bytes(bytes(FILE_BYTES))
        with path.open("r+b") as handle:
            self.map = mmap.mmap(handle.fileno(), FILE_BYTES)
        self.seq, self.lock = 0, threading.Lock()
        self.map[0:8] = b"EMU1" + struct.pack("<I", 1)
        struct.pack_into("<I", self.map, 16, RUNNING)
        struct.pack_into("<Q", self.map, 24, TITLE)
        struct.pack_into("<I", self.map, 12, 7)  # a number left behind is no heartbeat
        self.beating, self.done = threading.Event(), threading.Event()
        if beating:
            self.beating.set()
        self.thread = threading.Thread(target=self._beat, daemon=True)
        self.thread.start()

    def _beat(self) -> None:
        beat = 7
        while not self.done.wait(1 / 60):
            if self.beating.is_set():
                beat += 1
                struct.pack_into("<I", self.map, 12, beat)

    def publish(self, top: bytes, bottom: bytes) -> None:
        start = BUFFERS[(self.seq + 1) & 1]
        self.map[start : start + len(top)] = top
        self.map[start + BOTTOM_AT : start + BOTTOM_AT + len(bottom)] = bottom
        with self.lock:  # taken and released, so the picture is written before the number
            pass
        self.seq += 1
        struct.pack_into("<I", self.map, 8, self.seq)

    def flat(self, colour: tuple[int, int, int]) -> None:
        pixel = bytes((*colour, 255))
        self.publish(pixel * (400 * 240), pixel * (320 * 240))

    def state(self, value: int) -> None:
        struct.pack_into("<I", self.map, 16, value)

    def stop(self) -> None:
        self.done.set()
        self.thread.join()
        self.map.close()


@pytest.fixture(scope="module")
def binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("make") is None or not any(shutil.which(cc) for cc in ("cc", "clang", "gcc")):
        pytest.skip("no C compiler or make on this machine: the fake console cannot be built")
    build = tmp_path_factory.mktemp("fakeconsole_emu")
    target = build / "fakeconsole"
    done = subprocess.run(["make", "-C", str(HOST_DIR), f"BUILD={build}", str(target)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return target


@pytest.fixture
def rig(binary: Path, tmp_path: Path):
    """``rig(*options, beating=True)`` -> (writer, fake console process, port)."""
    made: list[tuple[Writer, subprocess.Popen]] = []

    def make(*options: str, beating: bool = True) -> tuple[Writer, subprocess.Popen, int]:
        path = tmp_path / f"screen{len(made)}"
        writer = Writer(path, beating=beating)
        proc = subprocess.Popen(
            [str(binary), "--port", "0", "--idle-s", "30", "--key-hex", KEY_HEX, "--screen-file", str(path), *options],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
        made.append((writer, proc))
        line = proc.stdout.readline()
        assert line.startswith("port "), line
        return writer, proc, int(line.split()[1])

    yield make
    for writer, proc in made:
        proc.kill()
        proc.wait(timeout=5)
        proc.stdout.close()
        writer.stop()


def connect(port: int) -> link.LinkClient:
    """A connected client; the fake serves once it has seen the heartbeat move, a few loop turns after its start."""
    ends = time.monotonic() + 3
    while True:
        client = link.LinkClient("127.0.0.1", port, KEY, io_timeout=5.0)
        try:
            client.connect()
            return client
        except link.LinkError:
            client.close()
            if time.monotonic() > ends:
                raise
            time.sleep(0.02)


def refused(port: int) -> bool:
    client = link.LinkClient("127.0.0.1", port, KEY, io_timeout=2.0)
    try:
        client.connect()
        client.ping()
    except link.LinkError:
        return True
    finally:
        client.close()
    return False


def one_colour(shot: link.ShotResult) -> tuple[int, int, int]:
    """The single colour of both screens; fails on a picture that mixes two."""
    seen = set()
    for picture in shot.pixels.values():
        seen |= {picture.rgb[i : i + 3] for i in range(0, len(picture.rgb), 3)}
    assert len(seen) == 1, f"torn picture: {sorted(seen)}"
    return tuple(seen.pop())


def as_rgb565(colour: tuple[int, int, int]) -> tuple[int, int, int]:
    r, g, b = colour[0] >> 3, colour[1] >> 2, colour[2] >> 3
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


def made_picture(width: int, back: tuple[int, int, int], block: tuple[int, int, int]) -> list[list[tuple[int, int, int]]]:
    """Rows of pixels, first row on top: four 16x16 corner colours and one block off the centre."""
    rows = [[back] * width for _ in range(240)]
    patches = [(0, 0, RED), (width - 16, 0, GREEN), (0, 224, BLUE), (width - 16, 224, WHITE), (37, 61, block)]
    for left, top, colour in patches:
        for y in range(top, top + 16):
            rows[y][left : left + 16] = [colour] * 16
    return rows


def test_t1_1_picture_lands_upright_in_the_right_colours_on_the_right_screen(rig):
    writer, _, port = rig()
    made = {"top": made_picture(400, (40, 80, 120), (200, 100, 50)), "bottom": made_picture(320, (130, 70, 10), (9, 230, 180))}
    writer.publish(*(bytes(v for row in made[name] for pixel in row for v in (*pixel, 255)) for name in ("top", "bottom")))
    with connect(port) as client:
        shot = client.shot(BOTH)
        assert client.status_info().running_title == TITLE
    for name, rows in made.items():
        expected = bytes(v for row in rows for pixel in row for v in as_rgb565(pixel))
        picture = shot.pixels[name]
        assert (picture.width, picture.height) == (len(rows[0]), 240)
        assert picture.rgb == expected, name


@pytest.mark.real_time
def test_t1_2_alternating_pictures_are_never_torn_and_both_are_seen(rig):
    writer, _, port = rig()
    writer.flat(RED)
    stop = threading.Event()

    def alternate() -> None:
        turn = 0
        while not stop.wait(1 / 60):
            turn += 1
            writer.flat(BLUE if turn & 1 else RED)

    thread = threading.Thread(target=alternate)
    thread.start()
    seen = []
    try:
        with connect(port) as client:
            ends = time.monotonic() + 3
            while time.monotonic() < ends:
                seen.append(one_colour(client.shot(BOTH)))
    finally:
        stop.set()
        thread.join()
    assert set(seen) == {RED, BLUE}


def test_t1_2_a_change_in_the_middle_of_a_conversion_shows_nothing_torn(rig):
    writer, proc, port = rig("--screen-pause-ms", "400")
    writer.flat(RED)
    assert proc.stdout.readline() == "screen pause 1\n"
    with connect(port) as client:
        assert one_colour(client.shot(BOTH)) == RED
        writer.flat(GREEN)
        assert proc.stdout.readline() == "screen pause 2\n"  # half of the top screen is converted
        writer.flat(BLUE)
        writer.flat(WHITE)  # into the very buffer being converted
        assert one_colour(client.shot(BOTH)) == RED  # answered right after that conversion: it was thrown away
        assert proc.stdout.readline() == "screen pause 4\n"
        assert one_colour(client.shot(BOTH)) == WHITE


@pytest.mark.real_time
def test_t1_7_a_stopped_heartbeat_is_a_lost_console_unless_frozen(rig):
    writer, _, port = rig()
    writer.flat(RED)
    with connect(port) as client:
        client.ping()
        writer.beating.clear()
        stopped = time.monotonic()
        with pytest.raises(link.LinkError):
            while time.monotonic() < stopped + 2:
                client.ping()
                time.sleep(0.05)
    assert refused(port)
    writer.beating.set()
    with connect(port) as client:  # the same bridge beats again: the console is back
        writer.state(FROZEN)
        writer.beating.clear()
        ends = time.monotonic() + 2.5
        while time.monotonic() < ends:
            client.ping()
            time.sleep(0.1)
        assert not refused(port)


@pytest.mark.real_time
def test_t1_7_a_heartbeat_that_never_started_serves_nothing(rig):
    writer, _, port = rig(beating=False)
    writer.flat(RED)
    time.sleep(0.2)
    assert refused(port)
