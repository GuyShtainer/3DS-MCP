"""``n3ds_probe_override``'s ``camera_file`` against the fake app (NOHANDS-PLAN A2), and what the route can take of both feeds:
the picture is converted here, uploaded, named by one request and tidied; a sound is cut to the route, a picture is refused."""

from __future__ import annotations

import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from tests.test_appprobe_abi import golden
from tests.test_appprobe_feed import rig_with_sound
from tests.test_appprobe_request import NONCE, SESS
from tests.test_appprobe_service import Rig, classify
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.request import CAM_BYTES, CAM_FILE_BYTES, build_cam_file
from threeds_mcp.screens.camfeed import CamSource
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
GOLDEN = Path(__file__).parents[1] / "debugprobe" / "tests" / "golden" / "feed-cam-header.hex"


def rig_with_picture(tmp_path: Path, **kw) -> tuple[Rig, str]:
    """A rig on the link route whose put_sources is ``tmp_path``, and a 16x16 red PNG in it."""
    rig = Rig(**{"minor": 7, **kw})
    rig.files.link = True
    rig.service.cam = CamSource(rig.service.run, sources=lambda: (str(tmp_path),))
    png = tmp_path / "red.png"
    command = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=16x16", "-frames:v", "1", str(png)]
    subprocess.run(command, check=True)  # noqa: S603 - a fixed argv
    return rig, str(png)


def test_the_header_is_the_golden_one_the_helper_is_tested_with() -> None:
    frame = struct.pack("<H", 0xF800) * (CAM_BYTES // 2)
    built = build_cam_file(frame)
    assert built[:32] == bytes.fromhex("".join(GOLDEN.read_text().split())) and built[32:] == frame and len(built) == CAM_FILE_BYTES
    with pytest.raises(ValueError, match="192000"):
        build_cam_file(frame[:-2])
    request = rq.encode_request(rq.CMD_FEED, nonce=NONCE, session=SESS, seq=6, arg=2 << 30 | CAM_FILE_BYTES)
    assert request == golden("request-feed-cam.hex")


@needs_ffmpeg
async def test_the_picture_is_uploaded_named_by_one_request_and_tidied(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path)
    data = await rig.service.override("testapp", rig.effect(), {"camera_file": png})
    (sent,) = rig.app.cam_files
    magic, version, kind, size_word, size, crc = struct.unpack_from("<4sIIIII", sent)
    assert (magic, version, kind) == (b"MCPF", 1, 2) and sent[24:32] == bytes(8)
    assert size_word == 400 | 240 << 16 and size == CAM_BYTES == len(sent) - 32 and crc == zlib.crc32(sent[32:])

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        (value,) = struct.unpack_from("<H", sent, 32 + 2 * (400 * y + x))
        return value >> 11, value >> 5 & 0x3F, value & 0x1F

    # the whole 16x16 picture, grown to 240x240 in the middle, black bars of 80 on each side
    assert pixel(0, 0) == pixel(79, 120) == pixel(320, 120) == pixel(399, 239) == (0, 0, 0)
    for x, y in ((81, 1), (200, 120), (318, 238)):
        red, green, blue = pixel(x, y)
        assert red >= 30 and green <= 2 and blue <= 1, (x, y)
    assert [(c, a) for c, a, _ in rig.app.commands] == [(15, 2 << 30 | len(sent))]
    assert data["active_mask"] == 0x800 and data["camera_file"] == {"bytes": CAM_FILE_BYTES, "width": 400, "height": 240}
    assert rig.service.overrides_left() == ["testapp"]
    assert (await rig.service.status("testapp", rig.effect()))["overrides_active"] == 0x800  # a state read tidies
    assert [path.rsplit("/", 1)[-1][:4] for path, _cap in rig.files.tidy_calls] == ["cam-"]


@needs_ffmpeg
async def test_without_ffmpeg_a_picture_is_refused_and_nothing_is_sent(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path)

    def gone(command, data, timeout_s):
        raise FileNotFoundError(command[0])

    rig.service.cam.runner = gone
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 5, "camera_file": png}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    rig.service.cam.which = lambda name: None
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"camera_file": png}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT) and "camera_file needs it" in exc.text
    assert rig.app.commands == [] and rig.writes() == []


@needs_ffmpeg
async def test_a_file_that_is_no_picture_is_refused(tmp_path: Path) -> None:
    rig, _png = rig_with_picture(tmp_path)
    text = tmp_path / "note.png"
    text.write_text("not a picture")
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"camera_file": str(text)}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT) and "camera_file" in exc.text and rig.writes() == []


@needs_ffmpeg
async def test_an_app_too_old_for_the_picture_gets_none_of_the_other_values(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path, minor=6)
    for values in ({"slider": 5, "camera_file": png}, {"camera_file": png}):
        kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), values))
        assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI) and "1.7" in exc.text
    assert rig.app.commands == [] and rig.app.cam_files == []


@needs_ffmpeg
async def test_an_app_built_without_the_camera_buffer_says_so(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path)
    rig.app.feed_status = 1  # UNSUPPORTED
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"camera_file": png}))
    assert (kind, reason) == ("FAILED", Reason.PROBE_ABI) and "MCPPROBE_CAM_FEED_BYTES" in exc.text


# ---- what the route can take (ruling 1) ------------------------------------------------------------------------------
@needs_ffmpeg
async def test_the_stock_route_cuts_a_long_sound_and_says_how_much_it_kept(tmp_path: Path) -> None:
    rig, wav = rig_with_sound(tmp_path, seconds=4)
    data = await rig.service.override("testapp", rig.effect(), {"mic_file": wav})
    (sent,) = rig.app.mic_files
    assert len(sent) == rig.files.cap_bytes // 2 == 122880
    size, crc = struct.unpack_from("<II", sent, 16)
    assert size == len(sent) - 32 and crc == zlib.crc32(sent[32:])
    assert data["mic_file"]["seconds"] == round(size / 2 / 16364, 3) == 3.754 and "3.754 s were kept" in data["mic_file"]["cut"]


@needs_ffmpeg
async def test_the_stock_route_refuses_a_picture_before_anything_is_sent(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path)
    rig.files.link = False
    for values in ({"camera_file": png}, {"slider": 5, "camera_file": png}):
        kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), values))
        assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
        assert "link route" in exc.text and "122880" in exc.text and "nothing was sent" in exc.text
    assert rig.app.commands == [] and rig.writes() == [] and rig.files.log == []


@needs_ffmpeg
async def test_the_link_route_takes_both_whole(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path)
    _other, wav = rig_with_sound(tmp_path, seconds=4)
    rig.service.mic.sources = lambda: (str(tmp_path),)
    data = await rig.service.override("testapp", rig.effect(), {"mic_file": wav, "camera_file": png})
    assert len(rig.app.mic_files[0]) == 32 + 2 * 4 * 16364 and len(rig.app.cam_files[0]) == CAM_FILE_BYTES
    assert data["active_mask"] == 0xC00 and "cut" not in data["mic_file"]


@needs_ffmpeg
async def test_a_route_that_falls_back_after_the_choice_is_still_a_plain_refusal(tmp_path: Path) -> None:
    rig, png = rig_with_picture(tmp_path)
    real_room = rig.files.put_new_room

    async def link_then_gone(kind: str) -> int:
        room = await real_room(kind)
        rig.files.link = False  # the link is lost between the question and the upload
        return room

    rig.files.put_new_room = link_then_gone
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"camera_file": png}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    assert rig.app.cam_files == [] and rig.app.commands == [] and len(rig.writes()) == 2  # the hello's request and marker only
