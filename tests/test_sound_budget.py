"""The deadline of ``n3ds_audio_capture(input="link")`` against the probe's own pre-marker check, on the real tool, service
and transport and virtual time.

The replay is run sit-next-2 (2026-12-26): 1.3 s of process list and stats, then a request put of 5 s and further puts of
3 s. With a flat 10 s for the probe the call ends FAILED ``deadline`` before any marker ("the gate has 17.1 s left and the
verdict ... needs 22.5 s", the second hello's numbers), and it cannot do better with faster puts: a ``state`` exchange
asks for 47.5 s at its marker and a 5 s capture had 27.5 s in all."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.fakes import sound as fake
from tests.fakes.appprobe import FakeProbeFiles
from tests.test_appprobe_service import Rig
from threeds_mcp.appprobe.sound_source import LinkSoundSource
from threeds_mcp.screens.audio import build_audio_tools
from threeds_mcp.server.results import ResultClass

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class LinkFiles(FakeProbeFiles):
    """The fake card with the link-only methods the sound source uses, and a slow first put."""

    async def link_up(self) -> bool:
        return True

    def end_call(self) -> None:
        return None

    async def exists(self, path, *, time_cap_s=None, stock_ok=True):  # type: ignore[no-untyped-def]
        return await super().exists(path, time_cap_s=time_cap_s)

    async def get_probe_answer(self, path, *, stock_ok=True, **own):  # type: ignore[no-untyped-def]
        return await super().get_probe_answer(path, **own)


def replay(tmp_path, *, first_put_s: float, put_s: float):
    """(the tool's result thunk, the rig): the console of the failed run, its sound arriving as one end chunk."""
    rig = Rig(minor=6)
    rig.app.sound_tap = True
    files = rig.service.files = rig.service.transport.files = LinkFiles(rig.world, rig.sd)
    files.stalls = {"exists_folder": 1.3, "req_write": put_s, "go_write": put_s}

    def slow_first(step: str, name: str) -> None:
        extra = first_put_s - put_s if step == "req_write" and name.endswith("00000001.bin") else 0.0
        rig.world.advance(extra)

    files.on_step = slow_first

    def on_sound(session: int, seq: int) -> None:
        rig.sd.names[f"snd-{session:08x}-{seq:08x}-00000000.bin"] = fake.chunk(0, fake.tone(1), flags=fake.LAST, tick_ms=0)

    rig.app.on_sound = on_sound
    source = LinkSoundSource(rig.service, files, None)  # type: ignore[arg-type]  # the runner is read for stereo only
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None), console_id="n1")
    spec = build_audio_tools(console, platform="darwin", directory=lambda: tmp_path, sound_source=source,
                             sleep=rig.world.sleep, mono=rig.world.mono)[0]  # fmt: skip

    async def call():
        args = {"seconds": 5.0, "input": "link", "mode": "mono", "app": "testapp"}
        end = rig.world.t + spec.budget_for(args).deadline_s
        session = SimpleNamespace(time_left_s=lambda: end - rig.world.t, mark_effect_pending=rig.pending.append,
                                  clear_effect_pending=rig.pending.clear)  # fmt: skip
        return await spec.fn(session, **args)

    return call, rig


@pytest.mark.parametrize(("first_put_s", "put_s"), [(4.9, 2.9), (4.9, 4.9)], ids=["as-measured", "every-put-at-its-cap"])
async def test_the_failed_run_now_gets_its_start_answered(tmp_path, first_put_s, put_s):
    call, rig = replay(tmp_path, first_put_s=first_put_s, put_s=put_s)
    res = await call()
    assert res.cls is ResultClass.OK, res.text
    assert [c for c, _arg, _f in rig.app.commands] == [13] and not rig.pending
    assert res.data["sound_seen"] is True and res.data["chunks_dropped"] == 0  # the drop counter was read before and after
