"""The network fixture's HTTP stub: a scripted HTTP/1.1 server with faults and phases (B5 N1a).

Stdlib only and Python 3.10 safe (it also runs inside the PC pyjob): no tomllib, no
threeds_mcp import. It reads only the JSON plan (B5 plan, Appendix B). The caller owns the
asyncio loop: ``await stub.start()`` and ``await stub.stop()`` run on it; ``set_phase`` and
``counters`` may be called from any other thread. Nothing here opens an outbound connection.
TCP and UDP exchanges match by ``expect_hex`` prefix; replay rows (``Stub(replay=...)``, the rows of
``script.load_replay``) are served in order per service. ``peer`` filters by source address; ``on_lifetime``
and ``on_latch`` are called once on the loop and must not block. ``then`` is ``repeat_last`` only (B5 ruling 2026-12-18).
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
LIFETIME_DEFAULT_S = 1800
LIFETIME_CAP_S = 7200
POLL_S = 1.0
THEN = ("repeat_last",)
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
    max_s = plan.get("max_s", LIFETIME_DEFAULT_S)
    if isinstance(max_s, bool) or not isinstance(max_s, (int, float)) or max_s <= 0:
        raise PlanError("max_s must be a positive number")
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
                _check_then(route, where)
                _check_replies(route.get("replies"), kind, where)
        else:
            for exchange in service.get("exchanges", []):
                where = f"service {name} exchange {exchange.get('id')!r}"
                _check_then(exchange, where)
                _check_replies(exchange.get("replies"), kind, where)
    for phase in plan.get("phases", []):
        where = f"phase {phase.get('name')!r}"
        if phase.get("service") not in kinds:
            raise PlanError(f"{where}: unknown service {phase.get('service')!r}")
        _check_fault(phase, kinds[phase["service"]], where, phase=True)


def _check_then(item: Mapping[str, Any], where: str) -> None:
    if item.get("then", THEN[0]) not in THEN:
        raise PlanError(f"{where}: then must be repeat_last, got {item.get('then')!r}")
    if "then_fault" in item:
        raise PlanError(f"{where}: then_fault is not allowed; end the reply list with the fault")


def _response(status: int, body: bytes) -> bytes:
    head = (f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n")
    return head.encode("ascii") + body


class _Route:
    def __init__(self, spec: Mapping[str, Any]) -> None:
        self.id = str(spec["id"])
        self.method = str(spec.get("method", "*")).upper()
        self.path = str(spec.get("path", ""))
        self.expect = bytes.fromhex(spec["expect_hex"]) if "expect_hex" in spec else b""
        self.then = spec.get("then", "repeat_last")
        self.replies: List[Mapping[str, Any]] = list(spec["replies"])
        self.requests = 0
        self.faults = 0

    def matches(self, method: str, path: str) -> bool:
        return path == self.path and self.method in ("*", method)

    def raw_matches(self, data: bytes) -> bool:
        return data.startswith(self.expect)


class _Row:
    """One replay row, served once, in order."""

    def __init__(self, row: Mapping[str, Any]) -> None:
        self.method = str(row.get("method", "*")).upper()
        self.path = str(row.get("path", ""))
        self.expect = bytes.fromhex(row["expect_hex"]) if "expect_hex" in row else b""
        self.reply = row["reply"]

    def matches(self, method: str, path: str) -> bool:
        return path == self.path and self.method in ("*", method)

    def raw_matches(self, data: bytes) -> bool:
        return data.startswith(self.expect)


class _UdpServer:
    """A bound, non-blocking UDP socket read by the loop (no outbound endpoint is ever made)."""

    def __init__(self, loop: asyncio.AbstractEventLoop, sock: socket.socket, on_ready: Callable[[], None]) -> None:
        self.loop, self.sock = loop, sock
        loop.add_reader(sock.fileno(), on_ready)

    def close(self) -> None:
        try:
            self.loop.remove_reader(self.sock.fileno())
        except (ValueError, OSError):
            pass
        self.sock.close()


class Stub:
    """One scripted HTTP stub on the caller's loop (see the module text for the threading rules)."""

    def __init__(self, plan: Mapping[str, Any], *, bind_host: str = "127.0.0.1",
                 log: Optional[Callable[[Dict[str, Any]], None]] = None, peer: Optional[str] = None,
                 replay: Optional[List[Mapping[str, Any]]] = None,
                 on_lifetime: Optional[Callable[[], None]] = None,
                 latch_reason: Optional[Callable[[], Optional[str]]] = None,
                 on_latch: Optional[Callable[[str], None]] = None) -> None:
        validate_plan(plan)
        self._plan = plan
        self._bind_host = bind_host
        self._log = log
        self._peer = peer
        self._on_lifetime, self._latch_reason, self._on_latch = on_lifetime, latch_reason, on_latch
        self.max_s = min(float(plan.get("max_s", LIFETIME_DEFAULT_S)), LIFETIME_CAP_S)
        self.max_s = int(self.max_s) if self.max_s == int(self.max_s) else self.max_s
        self._watcher: Optional[asyncio.Task] = None
        self._hook_errors = 0
        self._lock = threading.Lock()
        self.state = "idle"            # idle | up | stopped | failed
        self.failed_reason = ""
        self.ports: Dict[str, int] = {}
        self._unexpected = self._rejected = self._log_capped = self._log_errors = 0
        self._empty = 0               # connections closed with no request: shown, never judged
        self._started = 0.0
        self._routes: Dict[str, List[_Route]] = {}
        self._servers: Dict[str, Optional[asyncio.AbstractServer]] = {}
        self._tasks: set = set()
        self._writers: set = set()
        self._phase: Optional[Mapping[str, Any]] = None
        self._changed: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._replay: Dict[str, List[_Row]] = {}
        self._replay_pos: Dict[str, int] = {}
        self._kinds = {s["name"]: s["kind"] for s in plan["services"]}
        for service in plan["services"]:
            if service["kind"] == "http":
                self._routes[service["name"]] = [_Route(r) for r in service.get("routes", [])]
            else:
                self._routes[service["name"]] = [_Route(r) for r in service.get("exchanges", [])]
        for number, row in enumerate(replay or []):
            name = row.get("service")
            if name not in self._kinds:
                raise PlanError(f"replay row {number}: unknown service {name!r}")
            if ("path" in row) != (self._kinds[name] == "http") or "reply" not in row:
                raise PlanError(f"replay row {number}: does not fit service {name} ({self._kinds[name]})")
            self._replay.setdefault(name, []).append(_Row(row))
            self._replay_pos[name] = 0

    # ---- life cycle (on the caller's loop) -------------------------------------------------
    async def start(self) -> Dict[str, int]:
        """Bind every service; returns service name -> port."""
        self._loop = asyncio.get_running_loop()
        self._changed = asyncio.Event()
        try:
            for service in self._plan["services"]:
                name = service["name"]
                if service["kind"] == "udp":
                    server = self._bind_udp(name, int(service.get("port", 0)))
                    self._servers[name] = server
                    self.ports[name] = server.sock.getsockname()[1]
                else:
                    server = await self._listen(name, int(service.get("port", 0)))
                    self._servers[name] = server
                    self.ports[name] = server.sockets[0].getsockname()[1]
        except OSError:
            await self.stop()
            raise
        self.state = "up"
        self._started = time.monotonic()
        self._watcher = asyncio.ensure_future(self._watch())
        return dict(self.ports)

    def _bind_udp(self, name: str, port: int) -> _UdpServer:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setblocking(False)
            sock.bind((self._bind_host, port))
        except OSError:
            sock.close()
            raise
        assert self._loop is not None
        return _UdpServer(self._loop, sock, lambda: self._udp_ready(name, sock))

    # ---- lifetime bound and latch poll (callables run on the loop and must not block) -------
    async def _watch(self) -> None:
        reported_latch = False
        while True:
            remaining = self.max_s - (time.monotonic() - self._started)
            if remaining <= 0:
                self._call(self._on_lifetime)
                return
            await asyncio.sleep(min(POLL_S, remaining))
            if self._latch_reason is not None and not reported_latch:
                try:
                    reason = self._latch_reason()
                except Exception:
                    self._count("_hook_errors")
                    reason = None
                if reason:
                    reported_latch = True
                    self._call(self._on_latch, reason)
                    return

    def _call(self, hook: Optional[Callable[..., Any]], *args: Any) -> None:
        if hook is None:
            return
        try:
            hook(*args)
        except Exception:  # a broken host hook must not kill the stub; counted, never silent
            self._count("_hook_errors")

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
        if self._watcher is not None and self._watcher is not asyncio.current_task():
            self._watcher.cancel()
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
                    "log_capped": self._log_capped, "log_errors": self._log_errors,
                    "hook_errors": self._hook_errors, "empty": self._empty}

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
            peer = writer.get_extra_info("peername")
            if self._peer is not None and (not peer or peer[0] != self._peer):
                self._count("_rejected")        # no bytes, no log, never logged by address
                writer.close()
                return
            if self._kinds[service] == "tcp":
                await self._serve_tcp(service, reader, writer)
            else:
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
        except asyncio.IncompleteReadError as error:
            if not error.partial:
                self._count("_empty")
                return
            await self._plain(writer, 400, service, "", "", unexpected=True)
            return
        except (asyncio.LimitOverrunError, ValueError):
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
            try:
                await asyncio.wait_for(reader.readexactly(length), IDLE_S)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):  # the body never came whole
                await self._plain(writer, 400, service, method, path, unexpected=True)
                return
        await self._reply(service, method, path, reader, writer)

    async def _plain(self, writer: asyncio.StreamWriter, status: int, service: str, method: str,
                     path: str, *, unexpected: bool) -> None:
        if unexpected:
            self._count("_unexpected")
        self._emit({"service": service, "method": method, "path": path, "route": None,
                    "status": status, "fault": None})
        writer.write(_response(status, b""))
        await writer.drain()

    def _take(self, service: str, probe: Callable[[Any], bool]) -> Optional[Any]:
        """The next (id, reply, route) for a request that ``probe`` accepts, or None when off-script."""
        with self._lock:
            rows = self._replay.get(service)
            if rows is not None:
                pos = self._replay_pos[service]
                if pos < len(rows) and probe(rows[pos]):
                    self._replay_pos[service] = pos + 1
                    return f"replay#{pos}", rows[pos].reply, None
                return None
            for route in self._routes.get(service, []):
                if probe(route):
                    number = route.requests
                    route.requests += 1
                    return route.id, route.replies[min(number, len(route.replies) - 1)], route
        return None

    def _could_extend(self, service: str, data: bytes) -> bool:
        """True when ``data`` is a strict prefix of what some candidate expects (read more first)."""
        rows = self._replay.get(service)
        if rows is not None:
            pos = self._replay_pos[service]
            candidates: List[Any] = rows[pos:pos + 1]
        else:
            candidates = self._routes.get(service, [])
        return any(len(c.expect) > len(data) and c.expect.startswith(data) for c in candidates)

    def _choose(self, service: str, reply: Mapping[str, Any], route: Optional[_Route]) -> Mapping[str, Any]:
        """What this request is served. A ``status`` or ``timeout`` phase replaces the scripted reply; a ``slow`` or
        ``drop`` phase delivers it under that fault (a scripted ``timeout`` stays). Faults served are counted."""
        phase = self._phase if self._phase is not None and self._phase["service"] == service else None
        chosen = reply
        if phase is not None and phase["fault"] in ("status", "timeout"):
            chosen = phase
        elif phase is not None and phase["fault"] in ("slow", "drop") and reply.get("fault") != "timeout":
            base = {"status": reply["code"]} if reply.get("fault") == "status" else reply
            chosen = {**base, **{key: phase[key] for key in ("fault", "first_byte_ms", "rate_bps", "after_bytes") if key in phase}}
        if chosen.get("fault") is not None and route is not None:
            with self._lock:
                route.faults += 1
        return chosen

    async def _reply(self, service: str, method: str, path: str, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        taken = self._take(service, lambda item: item.matches(method, path))
        if taken is None:
            await self._plain(writer, 404, service, method, path, unexpected=True)
            return
        item_id, scripted, route = taken
        reply = self._choose(service, scripted, route)
        fault = reply.get("fault")
        status = int(reply.get("code", 0) if fault == "status" else reply.get("status", 200))
        body = base64.b64decode(reply.get("body_b64", ""))
        data = _response(status, b"" if fault == "status" else body)
        self._emit({"service": service, "method": method, "path": path, "route": item_id,
                    "status": status, "fault": fault})
        await self._deliver(reader, writer, reply, data)

    async def _deliver(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       reply: Mapping[str, Any], data: bytes) -> bool:
        """Send ``data`` under the reply's fault; False when the connection is finished."""
        fault = reply.get("fault")
        if fault == "timeout":
            await self._hold(reader)
            return False
        if fault == "slow":
            await self._paced(writer, data, reply["first_byte_ms"] / 1000.0, reply["rate_bps"] / 8.0)
        elif fault == "drop":
            await self._drop(writer, data[:int(reply["after_bytes"])])
            return False
        else:
            writer.write(data)
            await writer.drain()
        return True

    async def _serve_tcp(self, service: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Byte exchanges on one connection: match a prefix, answer, repeat; off-script closes."""
        while True:
            try:
                buf = await asyncio.wait_for(reader.read(4096), IDLE_S)
            except asyncio.TimeoutError:
                return
            if not buf:
                return
            taken = self._take(service, lambda item: item.raw_matches(buf))
            while taken is None and self._could_extend(service, buf):
                try:
                    more = await asyncio.wait_for(reader.read(4096), IDLE_S)
                except asyncio.TimeoutError:
                    more = b""
                if not more:
                    break
                buf += more
                taken = self._take(service, lambda item: item.raw_matches(buf))
            if taken is None:
                self._count("_unexpected")
                self._emit({"service": service, "method": "", "path": "", "route": None, "status": 0,
                            "fault": None})
                return
            item_id, scripted, route = taken
            reply = self._choose(service, scripted, route)
            self._emit({"service": service, "method": "", "path": "", "route": item_id, "status": 0,
                        "fault": reply.get("fault")})
            data = base64.b64decode(reply.get("data_b64", ""))
            if not await self._deliver(reader, writer, reply, data):
                return

    # ---- UDP: one datagram in, at most one datagram out; silence when off-script -----------
    def _udp_ready(self, service: str, sock: socket.socket) -> None:
        while True:
            try:
                data, addr = sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            self._udp_in(service, sock, data, addr)

    def _udp_in(self, service: str, sock: socket.socket, data: bytes, addr: Any) -> None:
        if self._peer is not None and addr[0] != self._peer:
            self._count("_rejected")            # silent, not logged, never counted unexpected
            return
        taken = self._take(service, lambda item: item.raw_matches(data))
        if taken is None:
            self._count("_unexpected")
            self._emit({"service": service, "method": "", "path": "", "route": None, "status": 0, "fault": None})
            return
        item_id, scripted, route = taken
        reply = self._choose(service, scripted, route)
        fault = reply.get("fault")
        self._emit({"service": service, "method": "", "path": "", "route": item_id, "status": 0, "fault": fault})
        if fault == "timeout":
            return
        out = base64.b64decode(reply.get("data_b64", ""))
        delay = reply["first_byte_ms"] / 1000.0 if fault == "slow" else 0.0
        assert self._loop is not None
        if delay > 0:
            self._loop.call_later(delay, self._udp_send, sock, out, addr)
        else:
            self._udp_send(sock, out, addr)

    @staticmethod
    def _udp_send(sock: socket.socket, data: bytes, addr: Any) -> None:
        try:
            sock.sendto(data, addr)
        except OSError:
            pass                                 # socket closed by stop(), or the peer is gone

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
