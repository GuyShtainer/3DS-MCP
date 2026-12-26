"""The network fixture's script loader (B5 plan 2.2 and Appendix B).

``load(path)`` reads a TOML script, validates it and returns the JSON plan the stub serves: bodies inlined as base64,
every fault checked against its protocol and its parameter range. Any fault, key or value that does not fit is
refused as ``bad_argument`` naming the script line. ``load_replay(path)`` reads a developer-written JSONL of
exchanges. Host-side only (``tomllib``); the stub reads the JSON and never this module.
"""

from __future__ import annotations

import base64
import json
import re
import tomllib
from pathlib import Path
from typing import Any

from threeds_mcp.server.results import Reason, Refused

FORMAT = 1
MAX_SERVICES = 4
MAX_REPLY_BYTES = 256 * 1024
MAX_SCRIPT_BYTES = 2 * 1024 * 1024
DEFAULT_MINUTES, MAX_MINUTES = 30, 120
PORT_RANGE = (1024, 65535)
STATUS_RANGE, FAULT_STATUS_RANGE = (100, 599), (400, 599)
FAULTS = ("status", "timeout", "slow", "drop", "refuse")
FAULT_KINDS = {"status": {"http"}, "timeout": {"http", "tcp", "udp"}, "slow": {"http", "tcp", "udp"},
               "drop": {"http", "tcp"}, "refuse": {"http", "tcp"}}  # fmt: skip
FAULT_PARAMS = {"status": {"code": FAULT_STATUS_RANGE}, "timeout": {},
                "slow": {"first_byte_ms": (0, 60000), "rate_bps": (64, 10_000_000)},
                "drop": {"after_bytes": (0, MAX_REPLY_BYTES * 8)}, "refuse": {}}  # fmt: skip
UDP_SLOW_PARAMS = {"first_byte_ms"}  # "delay only"
METHODS = ("*", "GET", "POST", "PUT", "DELETE", "HEAD", "PATCH", "OPTIONS")
THEN = ("repeat_last",)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z")
_HEADER = re.compile(r"\s*\[\[?\s*([A-Za-z_.]+)\s*\]\]?")
_KEY = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")

TOP_KEYS = {"format", "max_minutes", "service", "phase"}
SERVICE_KEYS = {"name", "kind", "port", "route", "exchange"}
ROUTE_KEYS = {"method", "path", "replies", "then"}
EXCHANGE_KEYS = {"name", "expect", "expect_hex", "replies", "then"}
PHASE_KEYS = {"name", "service", "fault", "code", "first_byte_ms", "rate_bps", "after_bytes"}
REPLY_KEYS = {"status", "body", "body_file", "data", "fault", "code", "first_byte_ms", "rate_bps", "after_bytes"}


class _Lines:
    """Where each table and key sits in the script text (``tomllib`` keeps no line numbers)."""

    def __init__(self, text: str) -> None:
        self.table: dict[tuple, int] = {(): 1}
        self.key: dict[tuple, int] = {}
        counts: dict[str, int] = {}
        current: tuple = ()
        service = -1
        for number, line in enumerate(text.splitlines(), start=1):
            head = _HEADER.match(line)
            if head and line.lstrip().startswith("["):
                name = head.group(1)
                index = counts.get(name, 0)
                counts[name] = index + 1
                if name == "service":
                    service, counts["service.route"], counts["service.exchange"] = index, 0, 0
                    current = ("service", index)
                elif name in ("service.route", "service.exchange"):
                    current = ("service", service, name.split(".")[1], index)
                else:
                    current = (name, index)
                self.table[current] = number
                continue
            key = _KEY.match(line)
            if key:
                self.key.setdefault(current + (key.group(1),), number)

    def of(self, table: tuple, key: str | None = None) -> int:
        for name in (key, "replies"):  # a key inside an inline reply sits on the replies line
            if name is not None and table + (name,) in self.key:
                return self.key[table + (name,)]
        return self.table.get(table, 1)


class _Plan:
    """One load: collects the bytes counted against the script cap and the text of the refusals."""

    def __init__(self, text: str, folder: Path) -> None:
        self.lines, self.folder, self.total_bytes = _Lines(text), folder.resolve(), 0

    def refuse(self, table: tuple, key: str | None, message: str) -> Refused:
        return Refused(Reason.BAD_ARGUMENT, f"script line {self.lines.of(table, key)}: {message}")

    def check_keys(self, table: tuple, got: dict[str, Any], allowed: set[str], what: str) -> None:
        for key in got:
            if key not in allowed:
                raise self.refuse(table, key, f"unknown key {key!r} in a {what}")

    def integer(self, table: tuple, key: str, value: Any, low: int, high: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise self.refuse(table, key, f"{key} must be a whole number from {low} to {high}")
        return value

    def text(self, table: tuple, key: str, value: Any) -> str:
        if not isinstance(value, str):
            raise self.refuse(table, key, f"{key} must be text")
        return value

    def name(self, table: tuple, key: str, value: Any) -> str:
        if not isinstance(value, str) or not _NAME.match(value):
            raise self.refuse(table, key, f"{key} must be 1-32 letters, digits, - or _")
        return value

    def payload(self, table: tuple, data: bytes) -> str:
        if len(data) > MAX_REPLY_BYTES:
            raise self.refuse(table, None, f"a reply body is over {MAX_REPLY_BYTES // 1024} KiB")
        self.total_bytes += len(data)
        if self.total_bytes > MAX_SCRIPT_BYTES:
            raise self.refuse(table, None, f"the bodies are over {MAX_SCRIPT_BYTES // (1024 * 1024)} MiB in all")
        return base64.b64encode(data).decode("ascii")

    def body_file(self, table: tuple, name: Any) -> bytes:
        name = self.text(table, "body_file", name)
        target = (self.folder / name).resolve()
        if Path(name).is_absolute() or not target.is_relative_to(self.folder):
            raise self.refuse(table, "body_file", "body_file must stay inside the script's folder")
        if not target.is_file():
            raise self.refuse(table, "body_file", f"body_file {name!r} is not a file in the script's folder")
        if target.stat().st_size > MAX_REPLY_BYTES:
            raise self.refuse(table, "body_file", f"body_file {name!r} is over {MAX_REPLY_BYTES // 1024} KiB")
        return target.read_bytes()

    def fault(self, table: tuple, kind: str, item: dict[str, Any], *, in_reply: bool) -> dict[str, Any]:
        """The fault of a reply or a phase with its params; refused when it does not fit ``kind`` or a range."""
        fault = item["fault"]
        if fault not in FAULTS:
            raise self.refuse(table, "fault", f"fault {fault!r} is not one of {', '.join(FAULTS)}")
        if kind not in FAULT_KINDS[fault]:
            raise self.refuse(table, "fault", f"fault {fault!r} does not fit a {kind} service")
        ranges = FAULT_PARAMS[fault]
        for key in ("code", "first_byte_ms", "rate_bps", "after_bytes"):
            if key in item and key not in ranges:
                raise self.refuse(table, key, f"{key} does not belong to fault {fault!r}")
            if key in item and kind == "udp" and fault == "slow" and key not in UDP_SLOW_PARAMS:
                raise self.refuse(table, key, "a udp slow fault is a delay only (first_byte_ms)")
        out: dict[str, Any] = {"fault": fault}
        for key, (low, high) in ranges.items():
            if key in item:
                out[key] = self.integer(table, key, item[key], low, high)
        if fault == "status" and "code" not in out or fault == "drop" and "after_bytes" not in out:
            raise self.refuse(table, "fault", f"fault {fault!r} needs {'code' if fault == 'status' else 'after_bytes'}")
        if fault == "slow" and not {"first_byte_ms", "rate_bps"} & set(out):
            raise self.refuse(table, "fault", "fault 'slow' needs first_byte_ms or rate_bps")
        if fault == "slow":  # the stub wants both: the one left out is no delay, or the highest rate
            out.setdefault("first_byte_ms", 0)
            out.setdefault("rate_bps", FAULT_PARAMS["slow"]["rate_bps"][1])
        if in_reply and fault == "refuse":
            raise self.refuse(table, "fault", "fault 'refuse' is a phase fault, not a reply")
        return out

    def reply(self, table: tuple, kind: str, item: Any) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise self.refuse(table, "replies", "a reply must be an inline table")
        self.check_keys(table, item, REPLY_KEYS, "reply")
        out: dict[str, Any] = {}
        if "fault" in item:
            out.update(self.fault(table, kind, item, in_reply=True))
        elif {"code", "first_byte_ms", "rate_bps", "after_bytes"} & set(item):
            raise self.refuse(table, None, "a fault parameter without a fault")
        body_keys = [key for key in ("body", "body_file", "data") if key in item]
        if kind == "http":
            if "data" in item:
                raise self.refuse(table, "data", "an http reply carries body or body_file, not data")
            if out.get("fault") == "status":
                if "status" in item or body_keys:
                    raise self.refuse(table, "fault", "a status fault has only its code")
            elif out.get("fault") == "timeout":
                if "status" in item or body_keys:
                    raise self.refuse(table, "fault", "a timeout fault never answers")
            else:
                out["status"] = self.integer(table, "status", item.get("status", 200), *STATUS_RANGE)
                if len(body_keys) > 1:
                    raise self.refuse(table, "body", "give body or body_file, not both")
                raw = b""
                if "body" in item:
                    raw = self.text(table, "body", item["body"]).encode("utf-8")
                elif "body_file" in item:
                    raw = self.body_file(table, item["body_file"])
                out["body_b64"] = self.payload(table, raw)
        else:
            if "status" in item or "body" in item or "body_file" in item:
                raise self.refuse(table, None, f"a {kind} reply carries data, not status or a body")
            if out.get("fault") != "timeout":
                if "data" not in item:
                    raise self.refuse(table, "replies", "a reply needs data")
                out["data_b64"] = self.payload(table, self.text(table, "data", item["data"]).encode("utf-8"))
        return out

    def replies(self, table: tuple, kind: str, item: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        raw = item.get("replies")
        if not isinstance(raw, list) or not raw:
            raise self.refuse(table, "replies", "replies must be a non-empty list")
        then = item.get("then", "repeat_last")
        if then not in THEN:
            raise self.refuse(table, "then", f"then must be one of {', '.join(THEN)}")
        return [self.reply(table, kind, one) for one in raw], then

    def route(self, table: tuple, item: dict[str, Any]) -> dict[str, Any]:
        self.check_keys(table, item, ROUTE_KEYS, "route")
        method = item.get("method", "*")
        if method not in METHODS:
            raise self.refuse(table, "method", f"method must be one of {', '.join(METHODS)}")
        path = self.text(table, "path", item.get("path"))
        if not path.startswith("/") or any(ch in path for ch in " \r\n?#"):
            raise self.refuse(table, "path", "path must start with / and hold no space, ? or #")
        replies, then = self.replies(table, "http", item)
        return {"id": f"{method} {path}", "method": method, "path": path, "then": then, "replies": replies}

    def exchange(self, table: tuple, kind: str, item: dict[str, Any]) -> dict[str, Any]:
        self.check_keys(table, item, EXCHANGE_KEYS, "exchange")
        name = self.name(table, "name", item.get("name"))
        if ("expect" in item) == ("expect_hex" in item):
            raise self.refuse(table, None, "an exchange needs exactly one of expect or expect_hex")
        if "expect" in item:
            expect_hex = self.text(table, "expect", item["expect"]).encode("utf-8").hex()
        else:
            expect_hex = self.text(table, "expect_hex", item["expect_hex"]).lower()
            if not re.fullmatch(r"(?:[0-9a-f]{2})+", expect_hex):
                raise self.refuse(table, "expect_hex", "expect_hex must be pairs of hex digits")
        replies, then = self.replies(table, kind, item)
        return {"id": name, "expect_hex": expect_hex, "then": then, "replies": replies}

    def service(self, index: int, item: dict[str, Any]) -> dict[str, Any]:
        table = ("service", index)
        self.check_keys(table, item, SERVICE_KEYS, "service")
        name = self.name(table, "name", item.get("name"))
        kind = item.get("kind")
        if kind not in ("http", "tcp", "udp"):
            raise self.refuse(table, "kind", "kind must be http, tcp or udp")
        port = 0 if "port" not in item else self.integer(table, "port", item["port"], *PORT_RANGE)
        out: dict[str, Any] = {"name": name, "kind": kind, "port": port}
        if kind == "http":
            if "exchange" in item:
                raise self.refuse(table, "exchange", "an http service has routes, not exchanges")
            routes = [self.route(table + ("route", i), r) for i, r in enumerate(item.get("route", []))]
            self._unique(table, [r["id"] for r in routes], "route")
            out["routes"] = routes
        else:
            if "route" in item:
                raise self.refuse(table, "route", f"a {kind} service has exchanges, not routes")
            exchanges = [self.exchange(table + ("exchange", i), kind, e) for i, e in enumerate(item.get("exchange", []))]
            self._unique(table, [e["id"] for e in exchanges], "exchange")
            out["exchanges"] = exchanges
        return out

    def _unique(self, table: tuple, ids: list[str], what: str) -> None:
        for one in ids:
            if ids.count(one) > 1:
                raise self.refuse(table, None, f"two {what}s are called {one!r}")

    def phase(self, index: int, item: dict[str, Any], kinds: dict[str, str]) -> dict[str, Any]:
        table = ("phase", index)
        self.check_keys(table, item, PHASE_KEYS, "phase")
        name = self.name(table, "name", item.get("name"))
        service = self.text(table, "service", item.get("service"))
        if service not in kinds:
            raise self.refuse(table, "service", f"phase service {service!r} is not a service of this script")
        if "fault" not in item:
            raise self.refuse(table, None, "a phase needs a fault")
        return {"name": name, "service": service, **self.fault(table, kinds[service], item, in_reply=False)}


def load_text(text: str, folder: Path) -> dict[str, Any]:
    """Validate script ``text`` (its ``body_file`` names resolve inside ``folder``) and return the JSON plan."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        match = re.search(r"line (\d+)", str(error))
        raise Refused(Reason.BAD_ARGUMENT, f"script line {match.group(1) if match else 1}: not valid TOML: {error}") from error
    plan = _Plan(text, Path(folder))
    plan.check_keys((), data, TOP_KEYS, "script")
    if data.get("format") != FORMAT:
        raise plan.refuse((), "format", f"format must be {FORMAT}")
    minutes = plan.integer((), "max_minutes", data.get("max_minutes", DEFAULT_MINUTES), 1, MAX_MINUTES)
    raw_services = data.get("service", [])
    if not 1 <= len(raw_services) <= MAX_SERVICES:
        raise plan.refuse((), None, f"a script has 1 to {MAX_SERVICES} services")
    services = [plan.service(i, item) for i, item in enumerate(raw_services)]
    plan._unique((), [s["name"] for s in services], "service")
    kinds = {s["name"]: s["kind"] for s in services}
    phases = [plan.phase(i, item, kinds) for i, item in enumerate(data.get("phase", []))]
    plan._unique((), [p["name"] for p in phases], "phase")
    return {"format": FORMAT, "max_s": minutes * 60, "services": services, "phases": phases}


def load(path: str | Path) -> dict[str, Any]:
    """Load the script file at ``path``; ``body_file`` resolves inside its folder."""
    script = Path(path)
    try:
        text = script.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(Reason.BAD_ARGUMENT, f"the script cannot be read: {type(error).__name__}") from error
    return load_text(text, script.parent)


def load_replay(path: str | Path) -> list[dict[str, Any]]:
    """Load a developer-written replay file: one JSON object per line, served in order per service.

    http line: ``{"service", "method", "path", "status", "body"}``; tcp/udp line: ``{"service", "expect", "data"}``.
    Returns one row per line: ``{"service", "seq", "reply"}`` plus ``method`` + ``path`` (http) or ``expect_hex``.
    """
    rows: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    total = 0
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(Reason.BAD_ARGUMENT, f"the replay file cannot be read: {type(error).__name__}") from error

    def refuse(number: int, message: str) -> Refused:
        return Refused(Reason.BAD_ARGUMENT, f"replay line {number}: {message}")

    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as error:
            raise refuse(number, "not valid JSON") from error
        if not isinstance(item, dict) or not isinstance(item.get("service"), str):
            raise refuse(number, "a line is an object with a service name")
        service = item["service"]
        row: dict[str, Any] = {"service": service, "seq": seen.get(service, 0)}
        seen[service] = row["seq"] + 1
        if "path" in item:
            method, status, body = item.get("method", "*"), item.get("status", 200), item.get("body", "")
            if method not in METHODS or not str(item["path"]).startswith("/"):
                raise refuse(number, "method or path is not valid")
            if isinstance(status, bool) or not isinstance(status, int) or not STATUS_RANGE[0] <= status <= STATUS_RANGE[1]:
                raise refuse(number, "status is out of range")
            raw = str(body).encode("utf-8")
            row.update(method=method, path=item["path"], reply={"status": status, "body_b64": base64.b64encode(raw).decode()})
        elif "expect" in item and "data" in item:
            raw = str(item["data"]).encode("utf-8")
            row.update(expect_hex=str(item["expect"]).encode("utf-8").hex(), reply={"data_b64": base64.b64encode(raw).decode()})
        else:
            raise refuse(number, "a line has path (http) or expect and data (tcp, udp)")
        total += len(raw)
        if len(raw) > MAX_REPLY_BYTES or total > MAX_SCRIPT_BYTES:
            raise refuse(number, "the replies are over the size cap")
        rows.append(row)
    return rows
