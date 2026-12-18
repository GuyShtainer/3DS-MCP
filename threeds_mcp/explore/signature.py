"""What counts as the same failure (B2 plan section 3): the signature of a stop, a hang or an emulator fault.

A ``Signature`` is a plain tuple compared by equality. It carries function names, never raw addresses where a name is known, and
never the offset inside a function, so a rebuild or a different path to the same crash gives the same signature. Only frames the
unwinder is sure of enter it: the walk's guessed frames are stack words that merely look like return addresses (``gdb/unwind.py``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

Signature = tuple[Any, ...]

WAIT_WRAPPERS = frozenset(
    {
        "svcWaitSynchronization",
        "svcWaitSynchronizationN",
        "svcArbitrateAddress",
        "syncArbitrateAddress",
        "LightLock_Lock",
        "LightEvent_Wait",
        "threadJoin",
        "svcSleepThread",
    }
)
WAIT_PREFIXES = ("__libc_",)  # the C library's own waits
MATCHES = ("frames", "pc")
USER_BREAK_R0 = 2  # svcBreak(USERBREAK_USER): continuable, the test app's own break

# One frame line as the catch tool prints it: optional "#n", optional "0x... " address, "name+0xOFF" or "name + N", optional
# "(file:line)", optional "[how]" mark. A bare address or "?" has no name, so it matches nothing.
_FRAME = re.compile(
    r"""^\s*(?:\#\d+\s+)?(?:0x[0-9a-fA-F]+\s+)?
        (?P<name>[A-Za-z_.$][\w.$@<>:~]*)
        \s*(?:\+\s*(?:0x[0-9a-fA-F]+|\d+))?
        \s*(?:\([^)]*\))?
        \s*(?:\[(?P<how>\w+)\])?\s*$""",
    re.VERBOSE,
)


def _is_wait(name: str) -> bool:
    return name in WAIT_WRAPPERS or name.startswith(WAIT_PREFIXES)


def frame_names(frames: Sequence[str]) -> list[str]:
    """The function names of the sure frames, in order, offsets stripped. The walk stops at the first guessed frame or the first
    line that names no function (an address, ``?``)."""
    names: list[str] = []
    for line in frames:
        found = _FRAME.match(line)
        if found is None or found.group("how") == "guessed":
            break
        names.append(found.group("name"))
    return names


def _check_match(match: str) -> None:
    if match not in MATCHES:
        raise ValueError(f"match must be one of {MATCHES}, not {match!r}")


def from_stop(summary: Mapping[str, Any], registers: Mapping[str, Any], match: str = "frames") -> Signature:
    """The signature of a collected stop.

    ``summary`` is the catch session's ``last_summary`` (``kind``, ``signal``, ``pc``, ``frames``); ``registers`` gives ``r0`` for a
    ``svcbreak``. Fault: ``("fault", signal, f1[, f2])``. ``svcbreak`` with r0 2: ``("user_break", f1)``; any other r0:
    ``("panic", r0, f1)``. With no sure frame name, or ``match="pc"``, the pc stands where the names would.
    """
    _check_match(match)
    kind, pc = str(summary.get("kind")), int(summary.get("pc") or 0)
    names = frame_names(summary.get("frames") or []) if match == "frames" else []
    where: tuple[Any, ...] = tuple(names[:2]) if names else (pc,)
    if kind == "fault":
        return ("fault", summary.get("signal"), *where)
    if kind == "svcbreak":
        r0 = registers.get("r0")
        if r0 == USER_BREAK_R0:
            return ("user_break", *where[:1])
        return ("panic", r0, *where[:1])
    return ("stop", kind, summary.get("signal"), *where[:1])


def _int(value: Any) -> int:
    """``value`` when it is a real int, else 0 (a missing or bool register)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def from_hang(rows: Sequence[Mapping[str, Any]]) -> Signature:
    """The signature of a probe hang: per thread, the first frame outside the wait wrappers; the sorted set of those names.

    Rows are ``gdb/hang.py`` ``thread_report`` rows. A thread with no registers, or only waits, adds nothing. When no row has frames at
    all (no symbols), the sorted pcs (``pc:0x...``) are the name set, so two unrelated symbol-less hangs never match; with no pcs either
    the name set is empty, which is never a target finding (the caller logs ``suspected_hang``)."""
    found: set[str] = set()
    for row in rows:
        for name in frame_names(row.get("frames") or []):
            if not _is_wait(name):
                found.add(name)
                break
    if not found and not any(row.get("frames") for row in rows):  # no symbols: the sorted pcs name the hang (B2 fix C m1)
        found = {f"pc:{_int(row.get('pc')):#x}/lr:{_int(row.get('lr')):#x}" for row in rows if _int(row.get("pc"))}  # (pc, lr): the lr names the wait wrapper's caller (N4)
    return ("hang", "probe", tuple(sorted(found)))


def from_emulator(fault: Mapping[str, Any], symbolize: Callable[[int], str | None]) -> Signature:
    """The signature of an emulator stop. ``fault`` carries ``pc`` (the approximate pc of the guest fault) or ``guest_error`` (a
    message). Emulator signatures are never compared with console ones."""
    message = fault.get("guest_error")
    if message:
        words = str(message).split()
        return ("guest_error", words[0] if words else "")
    pc = int(fault.get("pc") or 0)
    name = symbolize(pc)
    return ("fault", name if name else pc)
