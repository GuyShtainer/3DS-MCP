"""Parser for ``/luma/errdisp.txt``, the log Rosalina's error display appends to (KIT-PLAN K2).

Written from ``sysmodules/rosalina/source/errdisp.c`` (``ERRF_FormatError`` with ``isLogFile`` true, and
``ERRF_SaveErrorToFile``, which appends one entry per error and ends it with a line of dashes)::

    Reported on:      <date>
    System booted on: <date>

    Error type:       exception (data abort) | generic | result failure | ...
    Process ID:       <n>
    Process name:     <name>
    Process title ID: <16 hex digits>

    Address:          0x<pc>        (generic) -- or a register dump (exception) -- or
    Error code:       0x<result>    "Reason:           <message>" (result failure)
    <user string, when one was set>
    -------------------------------------

The parser reads the LAST entry (the newest) and never raises on an odd one: fields it cannot find stay None.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SEPARATOR = "-" * 37
MAX_TEXT_BYTES = 256 * 1024
_REG = re.compile(r"\b(r\d{1,2}|sp|lr|pc|cpsr|far|fsr|fpexc|fpinst2?)\s+([0-9a-f]{8})\b")
_LINE = re.compile(r"^(Reported on|System booted on|Error type|Process ID|Process name|Process title ID|Address|Error code|Reason):\s*(.*)$")


@dataclass(frozen=True)
class ErrReport:
    """The newest entry of errdisp.txt. ``pc`` is the Address line, or the register dump's ``pc``."""

    error_type: str | None
    result_code: int | None
    pc: int | None
    process_id: int | None
    process: str | None
    title_id: str | None
    message: str | None  # the failure "Reason:" text, else the user string
    registers: dict[str, int] = field(default_factory=dict)
    reported_on: str | None = None
    entries: int = 1


def _hex(text: str | None) -> int | None:
    try:
        return int(text, 16) if text else None
    except ValueError:
        return None


def parse_errdisp(text: str) -> ErrReport:
    """Parse the newest entry of ``text``; an empty or foreign text gives a report with every field None."""
    text = text[-MAX_TEXT_BYTES:].replace("\r\n", "\n")
    parts = [p for p in text.split(SEPARATOR) if p.strip()]
    entry = parts[-1] if parts else ""
    fields: dict[str, str] = {}
    registers: dict[str, int] = {}
    free: list[str] = []
    for line in entry.splitlines():
        match = _LINE.match(line)
        if match:
            fields.setdefault(match.group(1), match.group(2).strip())
            continue
        found = _REG.findall(line)
        if found:
            for name, value in found:
                registers.setdefault(name, int(value, 16))
        elif line.strip():
            free.append(line.strip())
    pid = fields.get("Process ID")
    title = fields.get("Process title ID")
    pc = _hex(fields.get("Address")) if "Address" in fields else registers.get("pc")
    message = fields.get("Reason") or (" ".join(free) or None)
    return ErrReport(
        fields.get("Error type"), _hex(fields.get("Error code")), pc, int(pid) if pid and pid.isdigit() else None,
        fields.get("Process name") or None, title.upper() if title and re.fullmatch(r"[0-9a-fA-F]{16}", title) else None,
        message, registers, fields.get("Reported on"), len(parts) or 1,
    )  # fmt: skip
