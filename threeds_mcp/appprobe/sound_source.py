"""The console side of ``n3ds_audio_capture(input="link")`` (mcp-336, SOUND-WIFI-PLAN 4.1 and 4.2): the probe service for the start
(cmd 13), the link for every chunk. Nothing here may take the stock vFile road: the reads pass ``stock_ok=False``, and a link that
is not usable is a :class:`SoundLinkError` (the tool turns it into REFUSED ``link_unreachable`` before the first chunk, a link gap after)."""

from __future__ import annotations

import anyio
import anyio.to_thread

from threeds_mcp.appprobe.service import ProbeService, mailbox_name, sound_probe_s
from threeds_mcp.appprobe.sound import SoundBusy, SoundLinkError
from threeds_mcp.appprobe.tools import effect_of
from threeds_mcp.appprobe.transport_files import Timing
from threeds_mcp.appprobe.transport_link import LinkProbeFiles
from threeds_mcp.files.policy import PROBE_ROOT
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.linkrun import LinkRunner
from threeds_mcp.server.results import Reason, Refused

class LinkSoundSource:
    """``SoundSource`` (``screens/audio.py``) over the probe service, the link-only probe files and the link's STATUS."""

    def __init__(self, service: ProbeService, files: LinkProbeFiles, runner: LinkRunner) -> None:
        self.service, self.files, self.runner = service, files, runner

    def resolve_app(self, requested: str) -> str:
        """``requested``, or the one manifest that has a probe; REFUSED ``bad_argument`` when none or several do."""
        if requested:
            self.service.manifest_of(requested)  # REFUSED for a name that is no probe manifest
            return requested
        names = self.service.manifests.names()
        probes = [n for n in names if getattr(self.service.manifests.get(n), "probe", False)]
        if len(probes) != 1:
            raise Refused(Reason.BAD_ARGUMENT, f"name the app (app=...): {len(probes)} manifests have a probe")
        return probes[0]

    def start_budget_s(self) -> float:
        """The deadline share of the probe exchanges, priced from the calibration now (:func:`sound_probe_s`)."""
        return sound_probe_s(Timing.of(self.service.cal))

    async def link_up(self) -> bool:
        return await self.files.link_up()

    async def debugger_on(self) -> bool:
        """True when STATUS byte 111 says the debugger is on (by hand or by the link) or cannot be read (fail closed)."""

        def read() -> bool:
            lk = self.runner.open_link()
            if lk is None:
                return True
            try:
                settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
                if settled.kind is not ResultKind.OK:
                    return True
                return getattr(settled.value, "debugger_arm", None) != 0  # 0 off; 1 by hand, 2 by the link; None unreadable
            except Exception:  # noqa: BLE001 - an unreadable byte counts as on
                return True
            finally:
                lk.close()

        return bool(await anyio.to_thread.run_sync(read))

    async def start(self, session: GateSession, app: str, seconds: int, mode: str):  # noqa: ANN201 - SoundStart (audio.py imports this module's peer, not it)
        from threeds_mcp.screens.audio import SoundStart  # noqa: PLC0415

        if await self.service.sound_group(app, effect_of(session)) is False:  # n4: group bit 9 on its own; the ABI minor and the answer's status 1 are two other gates
            raise Refused(Reason.SOUND_TAP_ABSENT, "the app's counters carry no sound group (group bit 9 clear): it has no sound tap; nothing was sent for sound")
        started, probe_session, seq = await self.service.sound(app, effect_of(session), seconds, mode)
        return SoundStart(started, probe_session, seq, mailbox_name(self.service.manifest_of(app)))

    async def stop(self, session: GateSession, app: str) -> None:
        await self.service.sound(app, effect_of(session), 0)

    async def snd_counters(self, session: GateSession, app: str) -> tuple[int | None, int | None] | None:
        """(``snd_chunks_dropped`` 0x550, ``snd_seq_next`` 0x55C) from one counters read; None when unreadable."""
        return await self.service.sound_counters(app, effect_of(session))

    @staticmethod
    def _path(start, name: str) -> str:  # noqa: ANN001
        return f"{PROBE_ROOT}/{start.app}/{name}"

    async def exists(self, start, name: str) -> bool:  # noqa: ANN001
        try:
            return await self.files.exists(self._path(start, name), stock_ok=False)
        except Refused as exc:
            if exc.reason is Reason.LINK_UNREACHABLE:
                raise SoundLinkError(exc.text) from exc
            raise
        except FilesFailed as exc:
            if exc.reason is Reason.BUSY:
                raise SoundBusy(exc.text) from exc  # another connection's transfer: unknown, not absent (the pull asks again)
            raise SoundLinkError(exc.text) from exc

    async def get(self, start, name: str) -> bytes:  # noqa: ANN001
        try:
            return await self.files.get_probe_answer(
                self._path(start, name), proc8=start.app, session=start.session, seq=start.seq, stock_ok=False,
            )
        except Refused as exc:
            if exc.reason is Reason.LINK_UNREACHABLE:
                raise SoundLinkError(exc.text) from exc
            raise
        except FilesFailed as exc:
            if exc.reason is Reason.BUSY:
                raise SoundBusy(exc.text) from exc
            raise SoundLinkError(exc.text) from exc

    def close(self) -> None:
        """The link kept for the pulls ends with the tool call (``LinkProbeFiles.end_call``)."""
        self.files.end_call()


__all__ = ["LinkSoundSource"]
