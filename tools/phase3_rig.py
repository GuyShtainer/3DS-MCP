"""The real ``Rig`` of ``tools/phase3_rows.py``: an adapter over H2's ``ProbeService`` (lane R pre-review, R <-> H2 list).

It owns no logic of the rows.  It does four things:

* maps H2's exceptions to the script's ``Outcome``: ``Refused`` -> REFUSED, ``ProbeFailed`` -> FAILED, ``Unknown`` -> UNKNOWN.
  Anything else is NOT mapped: it escapes to the script, which treats an escape from a sending call as UNKNOWN;
* runs the service's coroutines from the script's synchronous code (one background event loop);
* turns the service's state into the plain dicts the rows read: ``app_ms``, ``t_go_ms``, ``t_seen_ms``, ``pid``,
  ``nonce``, ``session``, ``seq`` of the last answer (kept by ``RecordingTransport``) and the raw ``header`` / ``counters``;
* lets ``ProbeService.hush`` BE the hush: it pre-writes ``hush.json``, extends it to the real expiry, and narrows it only on
  a sane, uncrossed answer.  The script keeps only the check and the wait (``appprobe.hush.HushWindows``).

It sends no input: nothing here imports ``threeds_mcp.input``, ``ir``, ``buttons``, the macros or the guard
(``tests/test_phase3_rows.py`` lints that).  The console reads and the fenced ``put`` come from a ``ConsolePort`` that the
main loop builds on the files service (Phase 1's ``put`` and ``stat``) and the screenshots folder.

The wiring (review B1): ``real_rig_factory`` is ``deps.rig_factory``.  It builds the server's own services through
``build_wiring`` (same calibration, state dir, files service, GDB client, probe service and memory transport), with two
substitutions: the probe service's transport is a ``RecordingTransport`` and the run is a forwarder to the script's own
``RunStore`` (``ServiceRig.bind_run``, called by the script once its run is started).  ``RealConsolePort`` is the
``ConsolePort`` over the same files service.  It uses only public members of the services (``tests/test_phase3_rig.py``
pins them).
"""
from __future__ import annotations

import argparse
import dataclasses
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar

from anyio.from_thread import start_blocking_portal

from threeds_mcp.appprobe.request import CMD_FRAME, CMD_HELLO, CMD_HUSH, CMD_STATE
from threeds_mcp.appprobe.service import (
    ProbeService,
    RawProbe,
    files_deadline_s,
    frame_estimate_bytes,
)
from threeds_mcp.appprobe.transport_files import Answer, Effect, FilesTransport, ProbeFailed, Timing
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import ENV_FTP_PORT, ONE_CONSOLE_ID, loopback_port, resolve_host
from threeds_mcp.files.ftpconn import FTPD_PORT, Fault, FtpConn
from threeds_mcp.files.paths import SHOT_DIR
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.screens.image import ImageError, read_bmp_pixels
from threeds_mcp.server.calaccept import is_accepted, not_accepted_reason
from threeds_mcp.server.results import Refused, Unknown
from tools.phase3_rows import (
    FAILED,
    OK,
    REFUSED,
    UNKNOWN,
    Fit,
    Image,
    Outcome,
    Params,
    RigError,
    RigUnavailable,
    StatInfo,
)

T = TypeVar("T")
SCREEN_NAMES = {0: "top", 1: "bottom"}
EYE_NAMES = {0: "left", 1: "right"}


class RecordingTransport(FilesTransport):
    """A ``FilesTransport`` that keeps the last checked ``Answer``: the rows need its ``t_go_ms``, ``t_seen_ms``, session
    and seq, which the service does not return.  Build the service with ``transport=RecordingTransport(...)``."""

    last: Answer | None = None

    async def exchange(self, link: Any, cmd: int, **kwargs: Any) -> Answer:
        answer = await super().exchange(link, cmd, **kwargs)
        self.last = answer
        return answer


class ConsolePort(Protocol):
    """What the main loop supplies from the files service and the screenshots folder (all fenced, none sends input)."""

    def stat(self, path: str) -> StatInfo: ...
    def size(self, path: str) -> int: ...
    def read_range(self, path: str, offset: int, length: int) -> bytes: ...
    def put(self, path: str, data: bytes, *, effect: Effect) -> Outcome: ...
    def shot_names(self, screen: int) -> list[str]: ...
    def read_shot(self, name: str) -> Image: ...
    def open_error_count(self) -> int: ...
    def has_flag(self, name: str) -> bool: ...


def outcome_of_exception(exc: BaseException) -> Outcome | None:
    """H2's three typed ends as an ``Outcome``; None for anything else (the script then treats it as UNKNOWN)."""
    if isinstance(exc, Refused):
        return Outcome(REFUSED, exc.reason.name, exc.text)
    if isinstance(exc, ProbeFailed):
        return Outcome(FAILED, exc.reason.name, exc.text, dict(exc.data))
    if isinstance(exc, Unknown):
        return Outcome(UNKNOWN, exc.reason.name, exc.text)
    return None


class ServiceRig:
    """``Rig`` over a ``ProbeService`` built with a ``RecordingTransport``.  Not thread-safe: the script calls it from one
    thread and the service runs on the portal's loop.

    It touches only public members of the service (``hello``, ``state``, ``reset``, ``submit_raw``, ``fit_bounds``,
    ``cached_log_bytes``, ``frame_capacity``, ``manifest_of``, ``precheck``, ``check_hush``, ``note_processes``, ``transport``,
    ``cal``, ``gdb``); ``tests/test_phase3_rig.py`` pins them, so a refactor of the service breaks loudly."""

    def __init__(self, service: ProbeService, app: str, port: ConsolePort, *, memory: Any = None, client: Any = None,
                 runner: Callable[[Awaitable[Any]], Any] | None = None, run_proxy: Any = None,
                 closers: tuple[Callable[[], None], ...] = ()) -> None:
        if not isinstance(service.transport, RecordingTransport):
            raise RigError("ServiceRig needs a ProbeService built with transport=RecordingTransport(...)")
        self.service, self.app, self.port, self.memory, self.client = service, app, port, memory, client
        self._run_proxy, self._closers = run_proxy, closers
        self._cm = None
        self._portal = None
        if runner is None:
            self._cm = start_blocking_portal()
            self._portal = self._cm.__enter__()
            runner = self._run_in_portal
        self._runner = runner

    def _run_in_portal(self, coro: Awaitable[T]) -> T:
        async def wrapper() -> T:
            return await coro
        assert self._portal is not None
        return self._portal.call(wrapper)

    def bind_run(self, run: Any) -> None:
        """The script's ``RunStore`` is started after the rig is built: from here on the services write their transcript lines
        (``put``, ``put_new``, own-file and own-shot records) into it."""
        if self._run_proxy is None:
            raise RigError("this rig was built without a run forwarder")
        self._run_proxy.bind(run)

    # ---- local ----------------------------------------------------------------------------------------
    @property
    def _transport(self) -> RecordingTransport:
        return self.service.transport  # type: ignore[return-value]

    def server_ms(self) -> float:
        return self._transport.now_ms()

    def params(self) -> Params:
        t, cal = self._transport.timing(), self.service.cal
        return Params(
            probe_answer_ms=int(t.answer_ms), probe_frame_answer_ms=int(t.frame_answer_ms), probe_check_ms=int(t.check_ms),
            probe_put_s=int(t.put_s), probe_chunk_ms=int(t.chunk_ms), probe_op_ms=int(t.op_ms),
            probe_clock_margin_ms=int(t.margin_ms), probe_clock_ppm=int(t.ppm),
            probe_frame_max_s=int(cal.param("probe_frame_max_s")), probe_hush_max_s=int(cal.param("probe_hush_max_s")),
            vfile_throughput_bps=int(t.throughput_bps),
        )

    def has_flag(self, name: str) -> bool:
        return self.port.has_flag(name)

    def open_error_count(self) -> int:
        return self.port.open_error_count()

    def fit(self) -> Fit | None:
        found = self.service.fit_bounds(self.app)
        return None if found is None else Fit(found[0], found[1], found[2])

    def deadline_s(self, tool: str, *args: Any) -> float:
        timing: Timing = self._transport.timing()
        log_bytes = self.service.cached_log_bytes(self.app)
        if tool == "hello":
            return files_deadline_s(timing, CMD_HELLO)
        if tool == "frame":
            return files_deadline_s(timing, CMD_FRAME, frame_bytes=frame_estimate_bytes(self.service.frame_capacity(self.app)))
        if tool == "hush":
            return files_deadline_s(timing, CMD_HUSH)
        if tool == "reset":
            return files_deadline_s(timing, CMD_STATE, log_bytes=log_bytes, reset=True)
        return files_deadline_s(timing, CMD_STATE, log_bytes=log_bytes)

    # ---- fenced reads ----------------------------------------------------------------------------------
    def pid_of(self, proc8: str) -> int | None:
        found = self._runner(self.service.gdb.processes())
        self.service.note_processes(found)                    # a dead pid's hush entry drops (H2 wiring 5)
        matches = [p.pid for p in found if process_key(p.name) == process_key(proc8)]
        return matches[0] if matches else None

    def stat(self, path: str) -> StatInfo:
        return self.port.stat(path)

    def size(self, path: str) -> int:
        return self.port.size(path)

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        return self.port.read_range(path, offset, length)

    def shot_names(self, screen: int) -> list[str]:
        return self.port.shot_names(screen)

    def read_shot(self, name: str) -> Image:
        return self.port.read_shot(name)

    # ---- sending ---------------------------------------------------------------------------------------
    def _require_bound(self) -> None:
        """Fail closed BEFORE any packet or mark (RECHECK Rm6): with a forwarder that has no run yet the services cannot record their
        transcript lines (``put_new`` records only after its create), so nothing may be sent. A rig with no forwarder (a test)
        has nothing to wait for."""
        if self._run_proxy is not None and not self._run_proxy.bound:
            raise RigError("the sitting's run is not bound to the rig yet (bind_run): nothing may be recorded, so nothing is sent")

    def _call(self, make: Callable[[], Awaitable[Outcome]]) -> Outcome:
        """Run one service coroutine; H2's three typed ends become Outcomes, everything else escapes."""
        self._require_bound()
        try:
            return self._runner(make())
        except BaseException as exc:  # noqa: BLE001
            mapped = outcome_of_exception(exc)
            if mapped is None:
                raise
            return mapped

    def _data(self, raw: RawProbe) -> dict[str, Any]:
        answer = self._transport.last
        if answer is None:
            raise RigError("no answer was recorded")
        return {
            "app_ms": answer.response.app_ms, "t_go_ms": answer.t_go_ms, "t_seen_ms": answer.t_seen_ms,
            "pid": raw.pid, "nonce": raw.nonce, "session": answer.response.session, "seq": answer.seq,
            "header": dataclasses.asdict(raw.header), "counters": dict(raw.counters),
        }

    def put(self, path: str, data: bytes, *, effect: Effect) -> Outcome:
        self._require_bound()
        return self.port.put(path, data, effect=effect)

    def hello(self, *, effect: Effect) -> Outcome:
        async def go() -> Outcome:
            return Outcome(OK, data=self._data(await self.service.hello(self.app, effect)))
        return self._call(go)

    def state(self, *, effect: Effect) -> Outcome:
        async def go() -> Outcome:
            return Outcome(OK, data=self._data(await self.service.state(self.app, effect)))
        return self._call(go)

    def reset(self, *, effect: Effect) -> Outcome:
        async def go() -> Outcome:
            return Outcome(OK, data=self._data(await self.service.reset(self.app, effect)))
        return self._call(go)

    def frame(self, screen: int, eye: int, *, effect: Effect) -> Outcome:
        async def go() -> Outcome:
            self.service.precheck("frame", self.app, screen=SCREEN_NAMES[screen], eye=EYE_NAMES[eye])
            out = await self.service.frame(self.app, effect, screen=SCREEN_NAMES[screen], eye=EYE_NAMES[eye])
            head = out.frame.header
            return Outcome(OK, data={"width": head.width, "height": head.height, "format": head.format, "layout": head.layout,
                                     "app_frame": head.app_frame, "rgb": out.frame.to_rgb(), "answer_bytes": len(out.payload) + 32})
        return self._call(go)

    def hush(self, seconds: int, *, effect: Effect) -> Outcome:
        async def go() -> Outcome:
            self.service.precheck("hush", self.app, seconds=seconds)
            data = await self.service.hush(self.app, seconds, effect)       # H2's own: hush.json pre-write, extend, narrow
            return Outcome(OK, data=data)
        return self._call(go)

    def submit_raw(self, cmd: str, *, stale_nonce: int | None, expired: bool, effect: Effect) -> Outcome:
        """PM8's hostile ``state`` request (review B2): the service's ``submit_raw``, i.e. the normal exchange (same ``put_new``,
        marker marking and ``E + S`` verdict) with a stale nonce or an already-past expiry.  FAILED PROBE_NO_ANSWER is the good
        end; an OK here means the app answered a request it must ignore (the row fails H10 or H12)."""
        if cmd != "state":
            raise RigError(f"a hostile request is only ever a state request, not {cmd!r}; nothing was sent")

        async def go() -> Outcome:
            answer = await self.service.submit_raw(self.app, effect, stale_nonce=stale_nonce, expired=expired)
            return Outcome(OK, text="the app ANSWERED a request it must ignore",
                           data={"seq": answer.seq, "app_ms": answer.response.app_ms, "session": answer.response.session})
        return self._call(go)

    def mem_pub(self, *, halted: bool, effect: Effect) -> Outcome:
        """The ``pub`` snapshot through the memory source.  ``halted`` is what the ROW expects; the value reported is what the GDB
        client did (its ``ReadStamp``: halted for a fresh attach, not halted for a read of the process it left running),
        never the caller's (review B1, R item 4)."""
        if self.memory is None or self.client is None:
            raise RigUnavailable("no memory transport is connected")

        async def go() -> Outcome:
            self.client.last_read = None
            try:
                pub = await self.memory.read_pub(self.app)
            except ProbeFailed as exc:
                stamp = self.client.last_read                   # a torn read still tells what the client did (RECHECK RM1)
                exc.data.setdefault("halted", None if stamp is None else bool(stamp.halted))
                raise
            stamp = self.client.last_read
            if stamp is None:
                return Outcome(FAILED, "PROBE_MODE_UNKNOWN", "the GDB client recorded no read stamp: whether the process was halted is unknown")
            return Outcome(OK, data={"halted": bool(stamp.halted), "requested_halted": halted, "pub": {
                "header": dataclasses.asdict(pub.header), "pub_done": pub.pub_done, "pub_begin": pub.pub_begin,
                "counters": {"frames": pub.counters.frames, "max_epoch": pub.counters.max_epoch}}})
        return self._call(go)

    def close(self) -> None:
        for closer in self._closers:
            try:
                closer()
            except Exception:  # noqa: BLE001, S110 - closing is best effort
                pass
        if self._cm is not None:
            self._cm.__exit__(None, None, None)
            self._cm = self._portal = None


# ---------------------------------------------------------------------------------------------- the console port
SHOT_SUFFIX = {0: "_top.bmp", 1: "_bot.bmp"}


def ftp_shot_names(files: Any, host: str) -> Callable[[], list[str]]:
    """The real listing of the screenshot folder: the policy first, then one ``FtpConn`` to ``host`` (closed at the end) and an
    ``MLSD``. This rig keeps its own error type: any refusal or ``Fault`` is a ``RigError`` that names ftpd. It goes through
    neither the gate nor the runner."""

    def list_names() -> list[str]:
        if not files.policy.can_list(SHOT_DIR):
            raise RigError("the screenshot folder may not be listed by the file policy")
        opened = FtpConn.open(host, loopback_port(ENV_FTP_PORT, host, FTPD_PORT))
        if isinstance(opened, Fault):
            raise RigError(f"the screenshot folder cannot be listed: ftpd is not open or did not answer ({opened.text}); vFile has no listing, so ftpd must be the running app")
        try:
            listed = opened.value.list("/" + SHOT_DIR[len("sdmc:/"):])
        finally:
            opened.value.close()
        if isinstance(listed, Fault):
            raise RigError(f"the screenshot folder listing failed over ftpd: {listed.text}")
        return [entry.name for entry in listed.value.entries if not entry.is_dir]

    return list_names


class RealConsolePort:
    """``ConsolePort`` over the server's own files service (review B1).  Every call is one of the service's public, fenced
    operations; none sends input.

    * ``stat``: the generic vFile stat (``SdFiles.stat_info``), existence only, allowed in the probe tree (it reveals no byte);
    * ``size``: ``SdFiles.file_size`` (a 1-byte read probe: Luma's stat has no size); files only, never a folder;
    * ``read_range``: ``read_chunk``; the policy closes the probe tree to it, which is right;
    * ``put``: Phase 1's fenced ``put`` (rule 7: stat, back-up, write, read-back), used for ``arm.txt`` only; the pending-effect
      mark is set before its first packet and cleared once the outcome is known (an ``Unknown`` leaves it set);
    * ``shot_names`` / ``read_shot``: the Rosalina screenshot folder.  There is no listing over vFile, so the names come from
      a small callable given to the constructor (the real one is ``ftp_shot_names``: one ``FtpConn`` to the console's host, an
      ``MLSD`` of the folder, closed again); ftpd must be open, and without it ``shot_names`` is a ``RigError`` that says so.  A shot
      Guy took by hand is registered as this run's own (``note_own_shot``) before its bytes are read, because the generic read
      policy opens only own shots in that folder;
    * ``open_error_count``: ``SdFiles.open_error_count`` (the vFile client's per-process count of server-side open failures);
    * ``has_flag``: the loaded calibration."""

    def __init__(self, files: Any, calibration: Any, runner: Callable[[Awaitable[Any]], Any],
                 shot_names_from: Callable[[], list[str]]) -> None:
        self.files, self.calibration, self._runner = files, calibration, runner
        self._shot_names_from = shot_names_from

    def _read(self, what: str, coro: Awaitable[T]) -> T:
        """A fenced READ: nothing was written whatever happens, so every service failure is a ``RigError``."""
        try:
            return self._runner(coro)
        except (Refused, FilesFailed, Unknown, FileNotFoundError, ImageError) as exc:
            raise RigError(f"{what}: {getattr(exc, 'text', None) or exc}") from exc

    def stat(self, path: str) -> StatInfo:
        found = self._read(f"stat {path}", self.files.stat_info(path))
        return StatInfo(bool(found.exists))

    def size(self, path: str) -> int:
        found = self._read(f"size {path}", self.files.file_size(path))
        if found is None:
            raise RigError(f"size {path}: the file does not exist")
        return int(found)

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        return bytes(self._read(f"read {path}", self.files.read_chunk(path, offset, length)))

    def put(self, path: str, data: bytes, *, effect: Effect) -> Outcome:
        effect.mark(f"the put of {path} may have started writing")
        try:
            info = self._runner(self.files.put(path, data))
        except Refused as exc:
            effect.clear()                                                   # a refusal sent and changed nothing
            return Outcome(REFUSED, exc.reason.name, exc.text)
        except FilesFailed as exc:
            effect.clear()                                                   # nothing changed, or the old bytes were restored
            return Outcome(FAILED, exc.reason.name, exc.text)
        except Unknown as exc:
            return Outcome(UNKNOWN, exc.reason.name, exc.text)               # the mark stays: the script ledgers it and stops
        effect.clear()
        return Outcome(OK, data={"path": info.path, "size": info.size, "sha1": info.sha1})

    def shot_names(self, screen: int) -> list[str]:
        suffix = SHOT_SUFFIX[screen]
        return sorted(name for name in self._shot_names_from() if name.endswith(suffix))

    def read_shot(self, name: str) -> Image:
        suffix = next((s for s in SHOT_SUFFIX.values() if name.endswith(s)), None)
        if suffix is None or "/" in name:
            raise RigError(f"{name!r} is not a Rosalina top or bottom shot name")
        try:
            self.files.note_own_shot(name[: -len(suffix)])                   # a shot taken by hand during THIS run
        except Refused as exc:
            raise RigError(f"{name}: {exc.text}") from exc
        path = f"{SHOT_DIR}/{name}"

        async def pread(offset: int, count: int) -> bytes:
            out = b""
            while len(out) < count:
                piece = await self.files.read_chunk(path, offset + len(out), min(count - len(out), int(self.files.cap_bytes)))
                if not piece:
                    break
                out += piece
            return out

        async def go() -> Image:
            pixels = await read_bmp_pixels(pread)
            return Image(pixels.width, pixels.height, pixels.rgb)

        return self._read(f"read shot {name}", go())

    def open_error_count(self) -> int:
        return int(self.files.open_error_count())

    def has_flag(self, name: str) -> bool:
        return bool(self.calibration.flag(name))


# ---------------------------------------------------------------------------------------------- the wiring
class RunForwarder:
    """A ``RunFacade`` whose target is set later: the script starts its ``RunStore`` after the rig is built, and the files
    service must write its transcript lines (``put``, ``put_new``, own-file and own-shot records) into THAT run.

    What this class guarantees: until it is bound, every call that RECORDS (``start``, ``end``, ``record``) fails closed with a
    ``RecordError``.  What it does NOT guarantee: ``put_new`` records only in its ``finally``, after its create, so an unbound
    forwarder alone does not stop a write.  That guarantee is the rig's: ``ServiceRig`` (and, through it, ``RealConsolePort``) raise a
    ``RigError`` from every sending method before any mark or packet while ``bound`` is False (RECHECK Rm6).
    ``note_latch`` and ``unknown_pending`` are silent no-ops while unbound; only the gate reads them, and the script has no gate."""

    def __init__(self) -> None:
        self.target: Any = None

    def bind(self, run: Any) -> None:
        self.target = run

    @property
    def bound(self) -> bool:
        return self.target is not None

    def _need(self) -> Any:
        if self.target is None:
            from threeds_mcp.run import RecordError  # noqa: PLC0415 - deferred: the run package imports the server package

            raise RecordError("unbound", "the sitting's run is not started yet: nothing may be recorded, so nothing is sent")
        return self.target

    def current(self) -> Any:
        return None if self.target is None else self.target.current()

    def start(self, label: str) -> Any:
        return self._need().start(label)

    def end(self, verdict: Any, note: str = "", *, latched: str | None = None) -> Any:
        return self._need().end(verdict, note, latched=latched)

    def record(self, entry: Any) -> None:
        self._need().record(entry)

    def records(self, event: str) -> list[dict[str, Any]]:
        return [] if self.target is None else self.target.records(event)

    def note_latch(self, reason: str) -> None:
        if self.target is not None:
            self.target.note_latch(reason)

    def unknown_pending(self) -> str:
        return "" if self.target is None else self.target.unknown_pending()


class NoInput:
    """The wiring's ``DirectNeutral``: the sitting script sends no input, so this one refuses to be called."""

    async def __call__(self) -> int:
        raise RigError("the sitting script sends no input")


class _Loop:
    """One background event loop for every service call of the sitting (anyio's blocking portal)."""

    def __init__(self) -> None:
        self._cm = start_blocking_portal()
        self._portal = self._cm.__enter__()

    def run(self, coro: Awaitable[T]) -> T:
        async def wrapper() -> T:
            return await coro
        return self._portal.call(wrapper)

    def call_sync(self, fn: Callable[[], T]) -> T:
        return self._portal.call(fn)

    def close(self) -> None:
        self._cm.__exit__(None, None, None)


def real_rig_factory(args: argparse.Namespace, directory: Path) -> ServiceRig:
    """``deps.rig_factory`` of ``tools/phase3_rows.py`` (review B1): the server's own services on a real console.

    Raises ``RigError`` (the script then prints ``refused: ...`` and exits 2, nothing sent) when there is no console, the
    calibration is inert or not accepted, or a service cannot be built."""
    from threeds_mcp.server.wiring import build_wiring  # noqa: PLC0415 - heavy; only the real sitting needs it

    calibration = load_calibration()
    if calibration.inert:
        raise RigError(f"the calibration is inert: {calibration.reason}")
    if not is_accepted(calibration, directory):
        raise RigError(not_accepted_reason(calibration))
    forwarder, loop = RunForwarder(), _Loop()
    try:
        wiring = loop.call_sync(lambda: build_wiring(
            neutral=NoInput(), calibration=calibration, directory=directory, run=forwarder,  # type: ignore[arg-type]
            transport_factory=lambda files, cal, clock: RecordingTransport(files, cal, clock),
        ))  # fmt: skip
        if wiring.service is None or wiring.files is None or wiring.client is None:
            raise RigError("no console is configured (no console.toml): run `python -m threeds_mcp setup --host <console ip>`")
        port = RealConsolePort(wiring.files, calibration, loop.run, ftp_shot_names(wiring.files, resolve_host(None, ONE_CONSOLE_ID)))
        return ServiceRig(wiring.service, args.app, port, memory=wiring.memory, client=wiring.client, runner=loop.run,
                          run_proxy=forwarder, closers=(wiring.files.close, loop.close))
    except BaseException:
        loop.close()
        raise


__all__ = ["ConsolePort", "NoInput", "RealConsolePort", "RecordingTransport", "RunForwarder", "ServiceRig", "ftp_shot_names", "outcome_of_exception", "real_rig_factory"]
