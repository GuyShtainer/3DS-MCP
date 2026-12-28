"""``n3ds_probe_override``'s ``mic_file`` against the fake app (NOHANDS-PLAN A2): the sound is converted here, uploaded, named
by one request and tidied; nothing is sent when it cannot be."""

from __future__ import annotations

import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from tests.test_appprobe_service import Rig, classify
from threeds_mcp.screens.mic import MicSource
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def rig_with_sound(tmp_path: Path, seconds: float = 0.5, **kw) -> tuple[Rig, str]:
    """A rig whose put_sources is ``tmp_path``, and a stereo 44100 Hz WAV of ``seconds`` in it."""
    rig = Rig(**{"minor": 6, **kw})
    rig.service.mic = MicSource(rig.service.run, sources=lambda: (str(tmp_path),))
    wav = tmp_path / "tone.wav"
    command = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-ac", "2", str(wav)]
    subprocess.run(command, check=True)  # noqa: S603 - a fixed argv
    return rig, str(wav)


@needs_ffmpeg
async def test_the_sound_is_uploaded_named_by_one_request_and_tidied(tmp_path: Path) -> None:
    rig, wav = rig_with_sound(tmp_path)
    data = await rig.service.override("testapp", rig.effect(), {"mic_file": wav})
    (sent,) = rig.app.mic_files
    magic, version, kind, rate, size, crc = struct.unpack_from("<4sIIIII", sent)
    assert (magic, version, kind, rate) == (b"MCPF", 1, 1, 16364) and sent[24:32] == bytes(8)
    assert size == len(sent) - 32 == 2 * 8182 and crc == zlib.crc32(sent[32:])  # 0.5 s, mono, 16 bit
    assert [(c, a) for c, a, _ in rig.app.commands] == [(15, 1 << 30 | len(sent))]
    assert data["active_mask"] == 0x400 and data["mic_file"] == {"bytes": len(sent), "seconds": 0.5} and data["tags"] == ["inputs overridden"]
    assert rig.service.overrides_left() == ["testapp"]
    assert (await rig.service.status("testapp", rig.effect()))["overrides_active"] == 0x400  # a state read tidies
    assert [path.rsplit("/", 1)[-1][:4] for path, _cap in rig.files.tidy_calls] == ["mic-"]


@needs_ffmpeg
def test_a_longer_sound_at_another_rate_is_cut_at_four_seconds(tmp_path: Path) -> None:
    rig, wav = rig_with_sound(tmp_path, seconds=6)
    assert len(rig.service.mic.load(wav)) == 32 + 2 * 4 * 16364


@needs_ffmpeg
async def test_without_ffmpeg_the_call_is_refused_and_nothing_is_sent(tmp_path: Path) -> None:
    rig, wav = rig_with_sound(tmp_path)

    def gone(command, data, timeout_s):
        raise FileNotFoundError(command[0])

    rig.service.mic.runner = gone
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 5, "mic_file": wav}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    rig.service.mic.which = lambda name: None  # what the precheck sees on a computer without it
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"mic_file": wav}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT) and "ffmpeg is not installed" in exc.text
    assert rig.app.commands == [] and rig.writes() == []


@needs_ffmpeg
async def test_an_app_too_old_for_the_sound_gets_none_of_the_other_values(tmp_path: Path) -> None:
    rig, wav = rig_with_sound(tmp_path, minor=5)
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 5, "mic_file": wav}))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert rig.app.commands == [] and rig.app.mic_files == []


@needs_ffmpeg
async def test_an_app_built_without_the_buffer_says_so(tmp_path: Path) -> None:
    rig, wav = rig_with_sound(tmp_path)
    rig.app.feed_status = 1  # UNSUPPORTED
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"mic_file": wav}))
    assert (kind, reason) == ("FAILED", Reason.PROBE_ABI) and "MCPPROBE_MIC_FEED_BYTES" in exc.text
