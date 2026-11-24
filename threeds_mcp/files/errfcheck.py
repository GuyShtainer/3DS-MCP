"""The recovery half of ``n3ds_errf_check`` (KIT-PLAN K2, S9): pure steps over a ``Link`` so tests can drive them with fakes.

Rosalina's error screen ("An error occurred (ErrDisp)") is what a fatal ``err:f`` leaves, and the debugger never sees it.
``errdisp.c`` appends the entry to ``/luma/errdisp.txt`` BEFORE it waits for a key (``ERRF_HandleCommands``: save, then
display, then ``waitInput``), and a key press then reboots the console by itself (``svcKernelSetState(7)``). The plan's three
facts are still UNVERIFIED on hardware (HK1-6), so the order below is the plan's, not the source's:

1. input armed: press A (done by the caller, async) and wait up to ``PRESS_WAIT_S`` for the file to grow;
2. ``Link.reboot(force=True)`` and wait for the new boot count;
3. read ``/luma/errdisp.txt`` if it exists.

"Newer than the run's start" cannot be judged by time: the fork reports every mtime as 0 (``mcp_plat.c``, FS_STAT). The file
only ever grows, so an entry is new when the file is longer than the length the last check saw (``baseline``); with no
baseline any file counts, and the reply says so.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from threeds_mcp.files.errdisp import SEPARATOR
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.screens.image import Pixels
from threeds_mcp.screens.templates import DEFAULT_TOLERANCE, Template, match_score

ERRDISP_PATH = "/luma/errdisp.txt"
TEMPLATE_NAME = "errdisp-top"
SEPARATOR_BYTES = SEPARATOR.encode()
PRESS_WAIT_S = 5.0
POLL_S = 0.5
TAIL_BYTES = 64 * 1024  # the log only grows and the newest entry is at its end: read this much of the tail


def screen_matches(pixels: Pixels, template: Template) -> tuple[bool, float]:
    """Compare the template's region of ``pixels`` with the template (position-fixed, as every template)."""
    score = match_score(pixels.crop(template.region), template.pixels)
    return score <= DEFAULT_TOLERANCE, score


def input_armed(status: object | None) -> bool:
    """True when STATUS byte 110 says the input service is on (1 by hand, 2 by the link); unreadable counts as not armed."""
    byte = getattr(status, "input_arm", None)
    return isinstance(byte, int) and byte not in (0, 0xFF)


@dataclass(frozen=True)
class Recovery:
    """What the recovery found. ``settled`` is the failing step's result when one failed (then nothing else is set)."""

    settled: link.Settled | None = None
    text: bytes | None = None  # errdisp.txt, or None when the console has no such file
    file_size: int | None = None
    appeared_before_reboot: bool = False


def file_size(ops: FsOps, budget_s: float) -> int | None:
    got = ops.stat(ERRDISP_PATH, budget_s)
    if got.kind is link.ResultKind.OK:
        return int(got.value.size)  # type: ignore[union-attr]
    return None


def read_boot_count(lk: link.Link) -> int | None:
    """The console's boot count from STATUS, or None when it cannot be read now (the link is down or the console is restarting)."""
    got = lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())
    value = getattr(got.value, "boot_count", None) if got.kind is link.ResultKind.OK else None
    return value if isinstance(value, int) else None


def recover(lk: link.Link, ops: FsOps, *, pressed: bool, baseline: int | None, budget_s: float,
            read_allowed: Callable[[str], link.Settled | None], boot_before: int | None = None) -> Recovery:
    """Steps 1 (the wait after the press), 2 and 3. ``read_allowed`` is the Mac's read wall (``LinkFiles.read_refusal``).

    ``boot_before`` is the boot count read before the press. errdisp.c reboots the console by itself on the key, so after a
    press the wait is for the link to come back with a higher count: that IS the reboot and none is forced. The reboot is
    forced only when the count did not move (a press that did not reboot, or no press, or no count to compare)."""
    end = lk.clock.now() + budget_s
    appeared = False
    self_rebooted = False
    if pressed:
        wait_end = min(end, lk.clock.now() + PRESS_WAIT_S)
        while True:
            size = file_size(ops, max(wait_end - lk.clock.now(), 0.1))
            if size is not None and size > (baseline or 0):
                appeared = True
            now = read_boot_count(lk) if boot_before is not None else None
            if now is not None and boot_before is not None and now > boot_before:
                self_rebooted = True  # the press's own reboot: the link came back with a higher boot count
                break
            if lk.clock.now() >= wait_end:
                break
            lk.clock.sleep(POLL_S)
    if not self_rebooted:
        left = max(end - lk.clock.now(), 0.0)
        rebooted = lk.reboot(True, left)  # force: the app that threw a fatal error never runs again past that screen
        if rebooted.kind is not link.ResultKind.OK:
            return Recovery(settled=rebooted)
    refusal = read_allowed(ERRDISP_PATH)
    if refusal is not None:
        return Recovery(settled=refusal)
    found = ops.stat(ERRDISP_PATH, max(end - lk.clock.now(), 1.0))
    if found.kind is link.ResultKind.FAILED and found.code == "not_found":
        return Recovery(appeared_before_reboot=appeared)
    if found.kind is not link.ResultKind.OK:
        return Recovery(settled=found)
    size = int(found.value.size)  # type: ignore[union-attr]
    offset = max(size - TAIL_BYTES, 0)
    got = ops.read_range(ERRDISP_PATH, offset, size - offset)
    if got.kind is link.ResultKind.FAILED and got.code == "not_found":
        return Recovery(appeared_before_reboot=appeared)
    if got.kind is not link.ResultKind.OK:
        return Recovery(settled=got)
    data: bytes = got.value  # type: ignore[assignment]
    if offset > 0:  # the cut falls inside an entry: start at the first whole one
        cut = data.find(SEPARATOR_BYTES)
        data = data[cut + len(SEPARATOR_BYTES):] if cut >= 0 else data
    return Recovery(text=data, file_size=size, appeared_before_reboot=appeared)


_HEX_RUN = re.compile(r"(?:0[xX])?[0-9a-fA-F]{2,}(?:[ ,:;-]+(?:0[xX])?[0-9a-fA-F]{2,})*")
MAX_HEX_DIGITS = 32  # R7: no reply holds a run of more than 16 bytes of hex


def scrub_hex(text: str) -> str:
    """Replace any run of hex words (``0x`` prefixes and separators allowed) holding more than 16 bytes of digits (R7)."""
    def one(match: re.Match[str]) -> str:
        digits = re.sub(r"0[xX]|[^0-9a-fA-F]", "", match.group(0))
        return "[hex run removed]" if len(digits) > MAX_HEX_DIGITS else match.group(0)

    return _HEX_RUN.sub(one, text)


def describe(report: object) -> str:
    """One line for an ``ErrReport``: type, process, result code, pc, message (each only when the entry had it)."""
    parts: list[str] = [str(getattr(report, "error_type", None) or "error")]
    process = getattr(report, "process", None)
    if process:
        parts.append(f"in {process}")
    code = getattr(report, "result_code", None)
    if code is not None:
        parts.append(f"result 0x{code:08x}")
    pc = getattr(report, "pc", None)
    if pc is not None:
        parts.append(f"at 0x{pc:08x}")
    message = getattr(report, "message", None)
    text = " ".join(parts)
    return f"{text}: {scrub_hex(message[:200])}" if message else text
