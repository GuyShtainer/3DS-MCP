"""The "off until" record of a Wi-Fi off the Mac asked for (WIRELESS-OFF.md 26.4, review 2 B2).

``<state dir>/radio-off.json`` says: the console's Wi-Fi was turned off by MCP and should come back by ``until`` (Mac wall-clock
seconds). Every session and a restarted server read it. It holds the times, the op id, the boot count and the two STATUS bytes
read before the call, and nothing else: no address, no name of the console.

``RadioGate`` is the one place that uses it: before a console tool runs (and in ``n3ds_status``), one connect-only try (a TCP
connect and nothing sent, so AUTH is never reached and the try is safe to abandon) says whether the console is back. It passes
and the record ends (a hand-on early end gives the console back at once); it fails and the tool is refused with the time.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.link import client as link
from threeds_mcp.server.results import Reason, ToolResult, refused

LOG = logging.getLogger(__name__)
RECORD_FILE = "radio-off.json"


@dataclass(frozen=True)
class Record:
    """The record's content, exactly these keys."""

    until: float
    asked_s: int
    written: float
    op_id: str  # hex
    boot: int
    pre: tuple[int | None, int | None]  # STATUS bytes 130 and 131 before the call


def _path(directory: Path) -> Path:
    return directory / RECORD_FILE


def write_record(directory: Path, record: Record) -> None:
    """Write the record atomically (a temp file and a rename, as ``latchfiles.write_pending`` does)."""
    directory.mkdir(parents=True, exist_ok=True)
    target = _path(directory)
    temp = directory / (RECORD_FILE + ".tmp")
    body = {"until": record.until, "asked_s": record.asked_s, "written": record.written, "op_id": record.op_id,
            "boot": record.boot, "pre": list(record.pre)}
    temp.write_text(json.dumps(body), encoding="utf-8")
    os.replace(temp, target)


def read_record(directory: Path) -> Record | None:
    """The record, or None when there is none or it cannot be read (a record that cannot be read says nothing about the console)."""
    try:
        raw = json.loads(_path(directory).read_text(encoding="utf-8"))
        pre = raw["pre"]
        return Record(float(raw["until"]), int(raw["asked_s"]), float(raw["written"]), str(raw["op_id"]), int(raw["boot"]),
                      (None if pre[0] is None else int(pre[0]), None if pre[1] is None else int(pre[1])))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        LOG.warning("the radio-off record cannot be read; it is dropped")
        delete_record(directory)
        return None


def delete_record(directory: Path) -> None:
    """Remove the record (safe when it is not there)."""
    try:
        _path(directory).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        LOG.warning("the radio-off record could not be removed: %s", exc)


def connect_only(host: str, port: int, timeout_s: float = link.CONNECT_TIMEOUT_S) -> bool:
    """One TCP connect, then close. Nothing is sent."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def local_time_text(epoch: float) -> str:
    """The clock time ``epoch`` falls on, as the person at the Mac reads it ("14:05")."""
    return time.strftime("%H:%M", time.localtime(epoch))


def off_words(until: float) -> str:
    return (f"the console's Wi-Fi was turned off by MCP until about {local_time_text(until)}; it comes back by itself, or as soon as "
            "someone at the console turns Wi-Fi on")


class RadioGate:
    """The record's reader for the gate and ``n3ds_status``. ``target`` returns the ``LinkTarget`` (or None); ``on_back`` runs when a
    try passes (the route table detects again); ``wall`` is the Mac wall clock (a test sets it)."""

    def __init__(self, directory: Callable[[], Path], target: Callable[[], Any], on_back: Callable[[str], None],
                 *, wall: Callable[[], float] = time.time, connect: Callable[[str, int], bool] = connect_only,
                 settle: Callable[[Record, Any], Any] | None = None) -> None:
        self._directory = directory
        self._target = target
        self._on_back = on_back
        self._wall = wall
        self._connect = connect
        self._settle = settle  # (record, target) -> dict for n3ds_status: the op id settled, or None

    def _live(self) -> tuple[Record, Any] | None:
        """The record while it is in force and a target exists; a record past its end is deleted."""
        directory = self._directory()
        record = read_record(directory)
        if record is None:
            return None
        if self._wall() >= record.until:
            delete_record(directory)
            return None
        target = self._target()
        return None if target is None else (record, target)

    async def _back(self, target: Any) -> bool:
        return await anyio.to_thread.run_sync(self._connect, target.host, target.port)

    async def check(self) -> ToolResult | None:
        """For a console tool, before it runs: None to go on, or the REFUSED result. A pass ends the record and detects again."""
        live = self._live()
        if live is None:
            return None
        record, target = live
        if await self._back(target):
            delete_record(self._directory())
            self._on_back("the console answered again before the end of its Wi-Fi off")
            return None
        return refused(Reason.LINK_UNREACHABLE, f"radio_off: {off_words(record.until)}")

    async def status_section(self) -> dict[str, Any]:
        """For ``n3ds_status``: ``{}`` with no record in force; the try fails: the "unreachable" words and the time; the try passes:
        the op id settled first (a ``wait=false`` off), then the record ends."""
        live = self._live()
        if live is None:
            return {}
        record, target = live
        if not await self._back(target):
            return {"wifi_off_by_mcp": f"Wi-Fi off by MCP until about {local_time_text(record.until)}", "unreachable": True,
                    "until": local_time_text(record.until)}
        section: dict[str, Any] = {"wifi_off_by_mcp": "ended: the console answered again", "unreachable": False}
        if self._settle is not None:
            settled = await anyio.to_thread.run_sync(self._settle, record, target)
            if settled:
                section["settled"] = settled
        delete_record(self._directory())
        self._on_back("the console answered again before the end of its Wi-Fi off")
        return section


def settle_record(record: Record, target: Any, factory: Callable[[Any], Any]) -> dict[str, Any] | None:
    """Ask the console how the off of ``record`` ended (a ``wait=false`` off: nobody waited for it) and class it as the tool would.
    Blocking: run it in a worker thread."""
    from threeds_mcp.server import radioreport  # noqa: PLC0415

    asked = radioreport.Asked(record.asked_s, bytes.fromhex(record.op_id), record.boot, record.pre[0], record.pre[1], None)
    with factory(target) as lk:
        got = lk.radio_ask(asked.op_id, record.boot, 20.0)
    if got.kind is not link.ResultKind.OK or not isinstance(got.value, link.RadioFacts):
        return {"class": "UNKNOWN", "text": "the off's outcome could not be read: " + (got.message or got.code)}
    verdict = radioreport.classify(asked, got.value)
    return {"class": verdict.cls, "code": verdict.code, "text": verdict.text, **verdict.data}


def build_radio_gate(routes: Any, directory: Callable[[], Path], *, target: Callable[[], Any] | None = None,
                     factory: Callable[[Any], Any] | None = None, wall: Callable[[], float] = time.time) -> RadioGate:
    """The gate's reader for the real server: the link target of the config folder, the route table's ``mark_lost`` on a pass."""
    from threeds_mcp.server.linkrun import default_link_factory  # noqa: PLC0415

    make = factory or default_link_factory
    where = target or link.default_link_target

    def safe_target() -> Any:
        try:
            return where()
        except Exception:  # noqa: BLE001 - an unreadable config means no record can be tried
            return None

    return RadioGate(directory, safe_target, routes.mark_lost, wall=wall, settle=lambda record, tgt: settle_record(record, tgt, make))
