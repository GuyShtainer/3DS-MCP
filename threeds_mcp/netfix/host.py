"""The network fixture's host: the Mac side of ``api.NetHost`` (B5 N3a).

One daemon thread owns one asyncio loop that runs the stub of ``stub.py``. Every method here is blocking and none may
be called on an event loop. ``stop`` answers ``stopped=False`` when it cannot show that everything ended (the thread
did not join, or a listener still accepts); that state is final for this object and ``start`` refuses ``busy``.

Beyond the Protocol, ``start`` takes keywords with a default of None: ``latch_reason`` (polled once a second on the
stub's loop, so it must not block; a reason stops the fixture) and ``on_unconfirmed`` (told when a stop the fixture began
itself, by latch or lifetime, was not confirmed).

No address goes into an exception text, a ``StopOutcome.detail`` or a log line.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Callable, Mapping

from threeds_mcp.install.serve import _private
from threeds_mcp.netfix import netlog
from threeds_mcp.netfix.api import BY_HAND, STOP_BOUND_S, NetRefused, StartOutcome, StopOutcome
from threeds_mcp.netfix.stub import PlanError, Stub, StubFailed
from threeds_mcp.run.evidence import EvidenceRefused, evidence_path, write_evidence
from threeds_mcp.run.redact import Scrubber

START_BOUND_S = 10.0
PHASE_BOUND_S = 5.0
THREAD_NAME = "netfix-loop"
HELPER_NAME = "netfix-stop"
_KIND = "net"
_MARKER = "netfix.json"
_logger = logging.getLogger(__name__)


def _loop_error(_loop: asyncio.AbstractEventLoop, context: Mapping[str, Any]) -> None:
    """The loop's error report. asyncio's own holds the socket's text, bind address included: only the type is logged."""
    _logger.warning("the netfix loop reported an error: %s", type(context.get("exception")).__name__)


class _Fixture:
    """One started stub with its thread, loop and log. A new one is made for every start."""

    def __init__(self, plan: Mapping[str, Any], *, bind_host: str, peer: str,
                 on_lifetime: Callable[[], None],
                 latch_reason: Callable[[], str | None] | None, on_latch: Callable[[str], None]) -> None:
        self.bind_host, self.peer = bind_host, peer
        self.writer: netlog.LogWriter | None = None
        self.marker = ""
        self.stub = Stub(plan, bind_host=bind_host, peer=peer, log=self._log,
                         on_lifetime=on_lifetime, latch_reason=latch_reason, on_latch=on_latch)
        self.ports: dict[str, int] = {}
        self.error: BaseException | None = None
        self.joined = False
        self.ready = threading.Event()    # the bind finished, well or not
        self.stopped = threading.Event()  # the stub's stop returned
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
        self._scrubber = Scrubber()
        self._began = time.monotonic()
        self._stop_bound = STOP_BOUND_S
        self._quit: asyncio.Event | None = None
        self._phases: asyncio.Lock | None = None  # a phase switch and the stop never overlap
        # Every listener the stub ever opens (a phase reopens them): the stop proves each one closed.
        self._tcp: list[Any] = []
        self._udp: list[Any] = []
        self._record_listeners()

    def _record_listeners(self) -> None:
        listen, bind_udp = self.stub._listen, self.stub._bind_udp

        async def listen_recorded(name: str, port: int) -> Any:
            server = await listen(name, port)
            self._tcp.append(server)
            return server

        def bind_udp_recorded(name: str, port: int) -> Any:
            server = bind_udp(name, port)
            self._udp.append(server)
            return server
        self.stub._listen, self.stub._bind_udp = listen_recorded, bind_udp_recorded

    def accepting(self) -> bool:
        return any(s.is_serving() for s in self._tcp) or any(s.sock.fileno() != -1 for s in self._udp)

    # ---- the thread -----------------------------------------------------------------------
    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.set_exception_handler(_loop_error)
        try:
            self.loop.run_until_complete(self._main())
        except BaseException as error:  # kept for the starting thread; a later failure shows as an unjoined stop
            self.error = self.error or error
        finally:
            self.ready.set()
            if self.writer is not None:
                self.writer.close()
            self.loop.close()

    async def _main(self) -> None:
        self._quit, self._phases = asyncio.Event(), asyncio.Lock()
        try:
            self.ports = await self.stub.start()
        except BaseException as error:
            self.error = error
            await self._shut()  # stub.start undoes an OSError itself; this covers everything else
            return
        self.ready.set()
        await self._quit.wait()
        await self._shut()

    async def _shut(self) -> None:
        assert self._phases is not None
        async with self._phases:
            joined = await self.stub.stop(self._stop_bound)
        # stub.stop cannot be asked twice after a bind failure, so look at the handlers themselves.
        pending = [task for task in self.stub._tasks if not task.done()]
        self.joined = joined and not pending
        self.stopped.set()
        if pending:  # the thread lives as long as a handler does, so "a thread still lives" stays true
            await asyncio.wait(pending)

    def shut_down(self, timeout_s: float) -> str:
        """Ask the thread to stop and join it within the bound; "" when confirmed, else why not."""
        deadline = time.monotonic() + timeout_s
        self._stop_bound = timeout_s * 0.8  # leave time to report and join
        try:
            if self._quit is not None:
                self.loop.call_soon_threadsafe(self._quit.set)
        except RuntimeError:
            pass  # the loop is closed: the thread is ending
        if not self.stopped.wait(max(0.0, deadline - time.monotonic())):
            return "the fixture's loop did not answer within the bound"
        if not self.joined:
            return "a handler did not end within the bound"
        self.thread.join(max(0.0, deadline - time.monotonic()))
        if self.thread.is_alive():
            return "the fixture's thread did not join within the bound"
        if self.accepting():
            return "a listener is still open"
        return ""

    def phase(self, name: str) -> None:
        async def switch() -> None:
            assert self._phases is not None
            async with self._phases:
                await self.stub.aset_phase(name)
        coroutine = switch()
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        except RuntimeError:
            coroutine.close()
            raise StubFailed("net_not_running", "the fixture is not up") from None
        future.result(PHASE_BOUND_S)

    # ---- the request log ------------------------------------------------------------------
    def open_log(self, run_folder: str) -> None:
        # The writer shares the stub's counters lock: one write() and the counts never interleave.
        writer = netlog.LogWriter(netlog.log_path(run_folder), self.stub._lock)
        writer.open()
        self.writer = writer

    def _log(self, entry: Mapping[str, Any]) -> None:
        """The stub's hook, on its loop. The stub reports no headers and no body, so no entry claims any."""
        if self.writer is None:
            return
        fault = entry["fault"]
        reply = " ".join(filter(None, (str(entry["status"] or ""), f"fault {fault}" if fault else "")))
        record = netlog.build_entry(
            t_ms=int((time.monotonic() - self._began) * 1000), service=entry["service"],
            peer=netlog.CONSOLE_PLACEHOLDER,  # only the console is ever served
            method=entry["method"], path=entry["path"], headers=(), body=b"", matched=entry["route"],
            reply=reply, unexpected=entry["route"] is None, bind_host=self.bind_host, console_host=self.peer)
        for key in ("header_names", "body_len", "body_sha256", "body_head"):
            del record[key]
        record["path"] = self._scrubber.text(record["path"])
        outcome = self.writer.append(record)
        if outcome == "capped":
            self.stub.note_log_capped()
        elif outcome == "error":
            raise OSError("the request log could not be written")  # the stub counts it in log_errors


class FixtureHost:
    """``api.NetHost``: at most one fixture up at a time. ``note`` takes a transcript line (a dict)."""

    def __init__(self, note: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._note = note
        self.state = "idle"  # idle | up | stopped | stop_unconfirmed
        self._ended_by = ""  # why the fixture stopped by itself ("lifetime", "latch"); "" after a stop by hand
        self.ports: Mapping[str, int] = {}
        self._fixture: _Fixture | None = None  # kept after a stop for counters()
        self._detail = ""
        self._on_unconfirmed: Callable[[str], None] | None = None
        self._lock = threading.Lock()  # the flags below; never held across anything that waits
        self._op = threading.Lock()    # one start or stop at a time
        self._starting = False
        self._stops = 0                # stops in progress, direct or by the helper

    @property
    def running(self) -> bool:
        return self.state == "up"

    @property
    def may_be_up(self) -> bool:
        """What a run's end or the server's exit asks before it stops: a start still under way counts, its state reads idle."""
        with self._lock:
            return self._starting or self.state in ("up", "stop_unconfirmed")

    @property
    def ended_by(self) -> str:
        """Why the fixture stopped serving without the tool's own stop. A stub that lost its port on a phase change says
        so itself, even when the caller of that phase had timed out by then."""
        fixture = self._fixture
        if fixture is not None and fixture.stub.failed_reason:
            return "a failed phase change"
        if not self._ended_by and self.state == "up" and fixture is not None and not fixture.thread.is_alive():
            return "its thread died"
        return self._ended_by

    @property
    def stopping(self) -> bool:
        return self._stops > 0

    # ---- start ----------------------------------------------------------------------------
    def start(self, run_folder: str, plan: Mapping[str, Any], *, bind_host: str, peer: str, lifetime_s: float,
              latch_reason: Callable[[], str | None] | None = None,
              on_unconfirmed: Callable[[str], None] | None = None) -> StartOutcome:  # fmt: skip
        if not _private(bind_host) or not _private(peer):
            raise NetRefused("net_no_route", "the fixture binds and answers private IPv4 addresses only")
        if not self._op.acquire(blocking=False):
            raise NetRefused("busy", "the fixture is starting or stopping")
        try:
            old = self._fixture
            if self.state in ("up", "stop_unconfirmed") or (old is not None and old.thread.is_alive()):
                raise NetRefused("busy", "a fixture is up, or an earlier one was not confirmed stopped")
            before, self._ended_by = self.ended_by, ""  # cleared first: a short lifetime may end inside _start
            with self._lock:
                self._starting = True
            try:
                return self._start(run_folder, plan, bind_host, peer, lifetime_s, latch_reason, on_unconfirmed)
            except BaseException:
                self._ended_by = self._ended_by or before  # the ended fixture's counters are still what a check reads
                raise
        finally:
            with self._lock:
                self._starting = False
            self._op.release()

    def _start(self, run_folder: str, plan: Mapping[str, Any], bind_host: str, peer: str, lifetime_s: float,
               latch_reason: Callable[[], str | None] | None,
               on_unconfirmed: Callable[[str], None] | None) -> StartOutcome:  # fmt: skip
        try:
            fixture = _Fixture(dict(plan, max_s=lifetime_s), bind_host=bind_host, peer=peer,
                               on_lifetime=lambda: self._stop_itself("lifetime"), latch_reason=latch_reason,
                               on_latch=lambda reason: self._stop_itself("latch"))
        except PlanError as error:
            raise NetRefused("bad_argument", str(error)) from None
        try:
            address = evidence_path(run_folder, _KIND, "address.txt")
            marker = evidence_path(run_folder, _KIND, _MARKER)
            fixture.open_log(run_folder)
        except (EvidenceRefused, netlog.LogRefused) as error:
            fixture.loop.close()
            raise NetRefused("path_policy", str(error)) from None
        self._on_unconfirmed = on_unconfirmed
        fixture.thread.start()
        if not fixture.ready.wait(START_BOUND_S) or fixture.error is not None:
            self._roll_back(fixture)
            error = fixture.error
            if isinstance(error, OSError) and error.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise OSError(error.errno, "the fixture could not bind")  # the original text may hold the address
            if error is None or isinstance(error, OSError):
                raise NetRefused("net_port_busy", "a service could not bind its port; nothing is left bound")
            raise error
        try:
            lines = [f"nonce={secrets.token_hex(16)}"]
            lines += [f"{name}={bind_host}:{port}" for name, port in fixture.ports.items()]
            write_evidence(address, ("\n".join(lines) + "\n").encode("ascii"))
            facts = {"pid": os.getpid(), "started": time.time(), "services": len(fixture.ports)}
            write_evidence(marker, (json.dumps(facts) + "\n").encode("ascii"))
        except BaseException:
            self._roll_back(fixture)
            self._fixture, self.state = fixture, "stop_unconfirmed" if self.state == "stop_unconfirmed" else "stopped"
            raise
        fixture.marker = str(marker)
        text = json.dumps(plan, sort_keys=True, separators=(",", ":"))
        outcome = StartOutcome(ports=dict(fixture.ports), address_file=str(address),
                               script_sha1=hashlib.sha1(text.encode("utf-8")).hexdigest())
        self._fixture, self.ports, self.state = fixture, dict(fixture.ports), "up"
        return outcome

    def _roll_back(self, fixture: _Fixture) -> None:
        """Undo a start. When that cannot be confirmed the host is unconfirmed and this raises."""
        detail = fixture.shut_down(STOP_BOUND_S)
        if detail:
            self._fixture, self._detail, self.state = fixture, detail, "stop_unconfirmed"
            raise NetRefused("net_stop_unconfirmed", f"a start was not undone: {detail}")

    # ---- while up -------------------------------------------------------------------------
    def phase(self, name: str) -> None:
        fixture = self._fixture
        if fixture is None or self.state != "up":
            raise NetRefused("net_not_running", "the fixture is not up")
        try:
            fixture.phase(name)
        except PlanError as error:
            raise NetRefused("bad_argument", str(error)) from None
        except StubFailed as error:
            # net_port_busy: the stub stopped itself. End its thread, and say so if that could not be confirmed.
            if error.reason == "net_port_busy" and not (outcome := self.stop("phase", STOP_BOUND_S)).stopped:
                raise NetRefused("net_stop_unconfirmed", outcome.detail) from None
            raise NetRefused(error.reason, str(error)) from None

    def counters(self) -> Mapping[str, Any]:
        fixture = self._fixture
        if fixture is None:
            raise NetRefused("net_not_running", "no fixture was started")
        return fixture.stub.counters()

    # ---- stop -----------------------------------------------------------------------------
    def stop(self, reason: str, timeout_s: float = STOP_BOUND_S) -> StopOutcome:
        deadline = time.monotonic() + timeout_s
        with self._lock:
            self._stops += 1
            starting = self._starting
        try:
            # A stop during a start waits for it (the start is bounded) and then stops with its full bound.
            if not self._op.acquire(timeout=max(0.0, timeout_s) + (START_BOUND_S + STOP_BOUND_S if starting else 0.0)):
                # whoever holds it writes the true state; this call only could not confirm
                return StopOutcome(False, "another start or stop did not finish within the bound")
            try:
                if self.state == "up" and reason != BY_HAND and not self._ended_by:
                    self._ended_by = reason  # a run's end may be refused after this: the run is then open, the fixture not
                return self._stop(timeout_s if starting else max(0.0, deadline - time.monotonic()))
            finally:
                self._op.release()
        finally:
            with self._lock:
                self._stops -= 1

    def _stop(self, bound: float) -> StopOutcome:
        if self.state == "stop_unconfirmed":
            return StopOutcome(False, self._detail)
        fixture = self._fixture
        if fixture is None or self.state != "up":
            return StopOutcome(True, "no fixture is up")
        detail = fixture.shut_down(bound)
        if detail:
            self._detail, self.state = detail, "stop_unconfirmed"
            return StopOutcome(False, detail)
        try:
            os.unlink(fixture.marker)  # the marker means "not stopped": a crash leaves it behind
        except OSError as error:
            _logger.warning("the netfix marker stayed: %s", error.strerror)
        self.state = "stopped"
        return StopOutcome(True, "stopped")

    def stop_in_background(self, reason: str, on_unconfirmed: Callable[[str], None]) -> None:
        """For callers that must not block (latch listener, the stub's own loop): one helper thread stops."""
        with self._lock:
            if self._stops or self.state == "stop_unconfirmed" or not (self.state == "up" or self._starting):
                return
            self._stops += 1  # held by the helper until on_unconfirmed returned
        threading.Thread(target=self._helper, args=(reason, on_unconfirmed), name=HELPER_NAME, daemon=True).start()

    def _helper(self, reason: str, on_unconfirmed: Callable[[str], None]) -> None:
        try:
            if reason == "lifetime" and self._note is not None:
                try:
                    self._note({"event": "netfix", "what": "lifetime"})
                except Exception as error:  # a broken transcript must not keep the fixture up
                    _logger.warning("the netfix lifetime line was not written: %s", type(error).__name__)
            self._ended_by = reason
            try:
                outcome = self.stop(reason, STOP_BOUND_S)
            except Exception as error:
                self._detail, self.state = f"the stop failed: {type(error).__name__}", "stop_unconfirmed"
                outcome = StopOutcome(False, self._detail)
            if not outcome.stopped:
                on_unconfirmed(outcome.detail)
        finally:
            with self._lock:
                self._stops -= 1

    def _stop_itself(self, reason: str) -> None:
        self.stop_in_background(reason, self._on_unconfirmed or self._nobody_to_tell)

    @staticmethod
    def _nobody_to_tell(detail: str) -> None:
        _logger.warning("the netfix stop was not confirmed: %s", detail)
