"""The network fixture's HTTP stub: a scripted HTTP/1.1 server with faults and phases (B5 N1a).

Stdlib only and Python 3.10 safe (it also runs inside the PC pyjob): no tomllib, no
threeds_mcp import. It reads only the JSON plan (B5 plan, Appendix B). The caller owns the
asyncio loop: ``await stub.start()`` and ``await stub.stop()`` run on it; ``set_phase`` and
``counters`` may be called from any other thread. Nothing here opens an outbound connection.
TCP and UDP services are validated at load but served by the next part (N1b).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional

HEADER_CAP = 16 * 1024
BODY_CAP = 64 * 1024
IDLE_S = 10.0
FAULTS = ("status", "timeout", "slow", "drop", "refuse")
# fault -> protocols it fits (plan 2.2 table); "refuse" is a phase fault only.
FAULT_KINDS = {
    "status": ("http",),
    "timeout": ("http", "tcp", "udp"),
    "slow": ("http", "tcp", "udp"),
    "drop": ("http", "tcp"),
    "refuse": ("http", "tcp"),
}
_REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 413: "Content Too Large",
            431: "Request Header Fields Too Large", 500: "Internal Server Error",
            502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout"}


class PlanError(ValueError):
    """The plan is refused at load: ``reason`` is ``bad_argument``."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.reason = "bad_argument"


class StubFailed(RuntimeError):
    """The stub failed and stopped (``reason`` is ``net_port_busy`` for a failed rebind)."""

    def __init__(self, reason: str, text: str = "") -> None:
        super().__init__(text or reason)
        self.reason = reason


def _int_in(value: Any, low: int, high: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise PlanError(f"{what} must be an integer {low}..{high}")
    return value


def _check_fault(item: Mapping[str, Any], kind: str, where: str, *, phase: bool) -> None:
    fault = item.get("fault")
    if fault not in FAULTS:
        raise PlanError(f"{where}: unknown fault {fault!r}")
    if kind not in FAULT_KINDS[fault]:
        raise PlanError(f"{where}: fault {fault} does not fit {kind}")
    if fault == "refuse" and not phase:
        raise PlanError(f"{where}: fault refuse is a phase fault only")
    if fault == "status":
        _int_in(item.get("code"), 400, 599, f"{where}: code")
    elif fault == "slow":
        _int_in(item.get("first_byte_ms"), 0, 60000, f"{where}: first_byte_ms")
        _int_in(item.get("rate_bps"), 64, 10000000, f"{where}: rate_bps")
    elif fault == "drop":
        _int_in(item.get("after_bytes"), 0, 1 << 30, f"{where}: after_bytes")


def _check_replies(replies: Any, kind: str, where: str) -> None:
    if not isinstance(replies, list) or not replies:
        raise PlanError(f"{where}: replies must be a non-empty list")
    for number, reply in enumerate(replies):
        label = f"{where} reply {number}"
        if not isinstance(reply, dict):
            raise PlanError(f"{label}: must be an object")
        if "fault" in reply:
            _check_fault(reply, kind, label, phase=False)
        if "status" in reply:
            _int_in(reply["status"], 100, 599, f"{label}: status")
        for key in ("body_b64", "data_b64"):
            if key in reply:
                try:
                    base64.b64decode(reply[key], validate=True)
                except (binascii.Error, TypeError, ValueError):
                    raise PlanError(f"{label}: {key} is not base64") from None


def validate_plan(plan: Mapping[str, Any]) -> None:
    """Refuse a plan whose shape or faults do not fit; raises PlanError (``bad_argument``)."""
    if not isinstance(plan, Mapping) or plan.get("format") != 1:
        raise PlanError("plan format must be 1")
    services = plan.get("services")
    if not isinstance(services, list) or not services:
        raise PlanError("plan has no services")
    kinds: Dict[str, str] = {}
    for service in services:
        name, kind = service.get("name"), service.get("kind")
        if not isinstance(name, str) or not name or name in kinds:
            raise PlanError(f"service name {name!r} is missing or repeated")
        if kind not in ("http", "tcp", "udp"):
            raise PlanError(f"service {name}: unknown kind {kind!r}")
        kinds[name] = kind
        _int_in(service.get("port", 0), 0, 65535, f"service {name}: port")
        if kind == "http":
            for route in service.get("routes", []):
                where = f"service {name} route {route.get('id')!r}"
                if not str(route.get("path", "")).startswith("/"):
                    raise PlanError(f"{where}: path must start with /")
                if route.get("then", "repeat_last") not in ("repeat_last", "fault", "unexpected"):
                    raise PlanError(f"{where}: unknown then {route.get('then')!r}")
                _check_replies(route.get("replies"), kind, where)
                if route.get("then") == "fault":
                    _check_fault(route.get("then_fault", {}), kind, f"{where} then_fault", phase=False)
        else:
            for exchange in service.get("exchanges", []):
                _check_replies(exchange.get("replies"), kind, f"service {name} exchange {exchange.get('id')!r}")
    for phase in plan.get("phases", []):
        where = f"phase {phase.get('name')!r}"
        if phase.get("service") not in kinds:
            raise PlanError(f"{where}: unknown service {phase.get('service')!r}")
        _check_fault(phase, kinds[phase["service"]], where, phase=True)


def _response(status: int, body: bytes) -> bytes:
    head = (f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n")
    return head.encode("ascii") + body


class _Route:
    def __init__(self, spec: Mapping[str, Any]) -> None:
        self.id = str(spec["id"])
        self.method = str(spec.get("method", "*")).upper()
        self.path = str(spec["path"])
        self.then = spec.get("then", "repeat_last")
        self.then_fault = spec.get("then_fault", {})
        self.replies: List[Mapping[str, Any]] = list(spec["replies"])
        self.requests = 0
        self.faults = 0

    def matches(self, method: str, path: str) -> bool:
        return path == self.path and self.method in ("*", method)


class Stub:
    """One scripted HTTP stub on the caller's loop (see the module text for the threading rules)."""

    def __init__(self, plan: Mapping[str, Any], *, bind_host: str = "127.0.0.1",
                 log: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        validate_plan(plan)
        self._plan = plan
        self._bind_host = bind_host
        self._log = log
        self._lock = threading.Lock()
        self.state = "idle"            # idle | up | stopped | failed
        self.failed_reason = ""
        self.ports: Dict[str, int] = {}
        self._unexpected = self._rejected = self._log_capped = self._log_errors = 0
        self._routes: Dict[str, List[_Route]] = {}
        self._servers: Dict[str, Optional[asyncio.AbstractServer]] = {}
        self._tasks: set = set()
        self._writers: set = set()
        self._phase: Optional[Mapping[str, Any]] = None
        self._changed: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        for service in plan["services"]:
            if service["kind"] == "http":
                self._routes[service["name"]] = [_Route(r) for r in service.get("routes", [])]

    # ---- life cycle (on the caller's loop) -------------------------------------------------
    async def start(self) -> Dict[str, int]:
        """Bind every HTTP service; returns service name -> port."""
        self._loop = asyncio.get_running_loop()
        self._changed = asyncio.Event()
        for service in self._plan["services"]:
            if service["kind"] != "http":
                continue
            name = service["name"]
            server = await self._listen(name, int(service.get("port", 0)))
            self._servers[name] = server
            self.ports[name] = server.sockets[0].getsockname()[1]
        self.state = "up"
        return dict(self.ports)

    async def _listen(self, name: str, port: int) -> asyncio.AbstractServer:
        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await self._serve(name, reader, writer)
        return await asyncio.start_server(handler, self._bind_host, port, limit=HEADER_CAP,
                                          reuse_address=True)

    async def stop(self, timeout_s: float = 3.0) -> bool:
        """Close listeners, abort writers, cancel handlers and join; True when all ended."""
        if self.state in ("stopped",):
            return True
        if self.state != "failed":
            self.state = "stopped"
        for name, server in list(self._servers.items()):
            if server is not None:
                server.close()
            self._servers[name] = None
        for writer in list(self._writers):
            writer.transport.abort()
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if self._changed is not None:
            self._changed.set()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout_s)
            return not pending
        return True

    # ---- phases ----------------------------------------------------------------------------
    async def aset_phase(self, name: str) -> None:
        """Switch to the named phase; "" clears. A failed reopen marks the stub failed and stops it."""
        if self.state != "up":
            raise StubFailed("net_not_running", "the stub is not up")
        new = None
        if name:
            found = [p for p in self._plan.get("phases", []) if p["name"] == name]
            if not found:
                raise PlanError(f"unknown phase {name!r}")
            new = found[0]
        old, self._phase = self._phase, new
        if old is not None and old["fault"] == "refuse" and (new is None or new["service"] != old["service"]
                                                             or new["fault"] != "refuse"):
            await self._reopen(old["service"])
        if new is not None and new["fault"] == "refuse":
            server = self._servers.get(new["service"])
            if server is not None:
                server.close()
                self._servers[new["service"]] = None
        assert self._changed is not None
        self._changed.set()
        self._changed = asyncio.Event()

    async def _reopen(self, service: str) -> None:
        try:
            self._servers[service] = await self._listen(service, self.ports[service])
        except OSError:
            self.state = "failed"
            self.failed_reason = "net_port_busy"
            await self.stop()
            raise StubFailed("net_port_busy", f"service {service} could not rebind its port") from None

    def set_phase(self, name: str, timeout_s: float = 5.0) -> None:
        """Thread-safe wrapper of aset_phase; never call it on the stub's own loop thread."""
        assert self._loop is not None
        asyncio.run_coroutine_threadsafe(self.aset_phase(name), self._loop).result(timeout_s)

    # ---- counters --------------------------------------------------------------------------
    def counters(self) -> Dict[str, Any]:
        """Exact counters under the lock: per route requests and faults, plus the global ones."""
        with self._lock:
            routes = {f"{svc}/{r.id}": {"requests": r.requests, "faults_served": r.faults}
                      for svc, items in self._routes.items() for r in items}
            return {"routes": routes, "unexpected": self._unexpected, "rejected": self._rejected,
                    "log_capped": self._log_capped, "log_errors": self._log_errors}

    def note_log_capped(self) -> None:
        """The log writer reports that its cap was hit (N2's netlog calls this)."""
        with self._lock:
            self._log_capped += 1

    def _count(self, field: str) -> None:
        with self._lock:
            setattr(self, field, getattr(self, field) + 1)

    def _emit(self, entry: Dict[str, Any]) -> None:
        if self._log is None:
            return
        try:
            self._log(entry)
        except Exception:  # a broken hook must not kill serving; it is counted, never silent
            self._count("_log_errors")

    # ---- serving ---------------------------------------------------------------------------
    async def _serve(self, service: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        self._writers.add(writer)
        try:
            await self._serve_one(service, reader, writer)
        except (asyncio.CancelledError, ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            self._tasks.discard(task)
            self._writers.discard(writer)
            writer.close()

    async def _serve_one(self, service: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IDLE_S)
        except (asyncio.LimitOverrunError, asyncio.IncompleteReadError, ValueError):
            await self._plain(writer, 431, service, "", "", unexpected=True)
            return
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            await self._plain(writer, 400, service, "", "", unexpected=True)
            return
        method, target = parts[0].upper(), parts[1]
        path = target.split("?", 1)[0]
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        if "chunked" in headers.get("transfer-encoding", "").lower():
            await self._plain(writer, 400, service, method, path, unexpected=True)
            return
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > BODY_CAP:
            await self._plain(writer, 413 if length > BODY_CAP else 400, service, method, path, unexpected=True)
            return
        if length:
            await asyncio.wait_for(reader.readexactly(length), IDLE_S)
        await self._reply(service, method, path, reader, writer)

    async def _plain(self, writer: asyncio.StreamWriter, status: int, service: str, method: str,
                     path: str, *, unexpected: bool) -> None:
        if unexpected:
            self._count("_unexpected")
        self._emit({"service": service, "method": method, "path": path, "route": None,
                    "status": status, "fault": None})
        writer.write(_response(status, b""))
        await writer.drain()

    async def _reply(self, service: str, method: str, path: str, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        route = next((r for r in self._routes.get(service, []) if r.matches(method, path)), None)
        if route is None:
            await self._plain(writer, 404, service, method, path, unexpected=True)
            return
        with self._lock:
            number = route.requests
            route.requests += 1
        phase = self._phase if self._phase is not None and self._phase["service"] == service else None
        reply: Optional[Mapping[str, Any]] = None
        if phase is not None and phase["fault"] != "refuse":
            reply = phase
        elif number < len(route.replies):
            reply = route.replies[number]
        elif route.then == "repeat_last":
            reply = route.replies[-1]
        elif route.then == "fault":
            reply = route.then_fault
        if reply is None:
            await self._plain(writer, 404, service, method, path, unexpected=True)
            return
        fault = reply.get("fault")
        status = int(reply.get("code", 0) if fault == "status" else reply.get("status", 200))
        body = base64.b64decode(reply.get("body_b64", ""))
        data = _response(status, b"" if fault == "status" else body)
        if fault is not None:
            with self._lock:
                route.faults += 1
        self._emit({"service": service, "method": method, "path": path, "route": route.id,
                    "status": status, "fault": fault})
        if fault == "timeout":
            await self._hold(reader)
        elif fault == "slow":
            await self._paced(writer, data, reply["first_byte_ms"] / 1000.0, reply["rate_bps"] / 8.0)
        elif fault == "drop":
            await self._drop(writer, data[:int(reply["after_bytes"])])
        else:
            writer.write(data)
            await writer.drain()

    async def _hold(self, reader: asyncio.StreamReader) -> None:
        """Accept and read, never answer, until the peer closes, the phase changes or stop."""
        assert self._changed is not None
        reading = asyncio.ensure_future(self._read_to_eof(reader))
        changed = asyncio.ensure_future(self._changed.wait())
        try:
            await asyncio.wait({reading, changed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            reading.cancel()
            changed.cancel()

    @staticmethod
    async def _read_to_eof(reader: asyncio.StreamReader) -> None:
        while await reader.read(4096):
            pass

    async def _paced(self, writer: asyncio.StreamWriter, data: bytes, first_s: float, rate_bytes_s: float) -> None:
        await asyncio.sleep(first_s)
        step = max(1, int(rate_bytes_s * 0.05))
        started = time.monotonic()
        for offset in range(0, len(data), step):
            writer.write(data[offset:offset + step])
            await writer.drain()
            due = started + (offset + step) / rate_bytes_s
            await asyncio.sleep(max(0.0, due - time.monotonic()))

    async def _drop(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        """Send ``data`` then reset the connection (RST, not FIN) through SO_LINGER 0."""
        if data:
            writer.write(data)
            await writer.drain()
            await asyncio.sleep(0.05)   # let the bytes reach the peer before the reset discards the rest
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.transport.abort()
