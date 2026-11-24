"""What ``n3ds_wireless_off`` tells the AI once the console is back (WIRELESS-OFF.md 26.4, "Report"): a pure function from what
the Mac asked and what the console said (``RadioFacts``) to a verdict. No I/O. The words are the ones the spec gives, because the
AI acts on them (who turned the Wi-Fi off, whether the radio is on, what to do next).

The reason codes of this tool's results (``radio_off``, ``radio_off_failed``, ``not_received``, ``cut_by_reboot``, ``no_return``)
are the ``code`` of the data and the first word of the text; the result's ``Reason`` is an existing one (``link_unreachable``,
``link_error``, ``link_unsettled``, ``busy``), so the kit's reason table does not grow for one tool.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from threeds_mcp.link import frames
from threeds_mcp.link.armstate import DEBUGGER_BIT, INPUT_BIT
from threeds_mcp.link.client import RadioFacts

OK, FAILED, UNKNOWN = "OK", "FAILED", "UNKNOWN"
ENDED_BY = {1: "timer", 2: "hand", 3: "page"}  # STATUS byte 130 for an off that ended as asked
STOP_NAMES = ((frames.RADIO_STOP_STREAM, "the stream"), (frames.RADIO_STOP_INPUT, "input"), (frames.RADIO_STOP_DEBUGGER, "the debugger"))
_DISARMED_AFTER = {3, 4, 7, 8}  # byte 130 values whose post had already disarmed: the re-arm runs (0x1D04, 0x1D06, 0x1D07, not confirmed, page)

# FAILED ``radio_off_failed``, the words of STATUS byte 130 (the reply was OK, the post failed: OP_QUERY gives no detail).
_NOT_OFF = "the radio was not turned off; the link was back within seconds"
FAILED_WORDS = {
    7: f"another Rosalina user held the network (the menu's time set, or a service that did not stop); {_NOT_OFF}",
    8: f"the console could not close the network in time; {_NOT_OFF}",
    9: f"the console could not write its radio note; {_NOT_OFF}",
    4: "the off did not take; the console turned the radio on again",
    3: "the page's A was pressed before the off landed",
}
BUSY_WORDS = ("the console refused before changing anything: a file job, another off, input or the debugger started by hand, or a "
              "forced wireless connection. Nothing changed; ask again to see which")
NO_RETURN_WORDS = (
    "1. Someone at the console may have turned Wi-Fi off by hand; then it stays off until it is turned on there (HOME Menu "
    "settings, Wireless Communication; or the Rosalina menu, System configuration, Toggle Wireless). 2. If the Rosalina menu is "
    "open, close it: the link waits for the menu to close. 3. The console may not have rejoined its network. 4. If the MCP page "
    "says low memory, close the open applet and press A."
)
CLEAR_LATCH = "clear the latch in the guard window once the console answers"
CUT_BY_REBOOT_WORDS = ("the console restarted during the off time (by hand, or a crash); the radio is on again; what "
                       "was armed is off; the stream stopped")
NOT_RECEIVED_WORDS = "the console did not act"
BUSY_REPLY_WORDS = {  # a direct BUSY reply carries the detail (WIRELESS-OFF.md 26.3)
    0x1D01: "a bulk job (a file or install job) is running on the console; wait for it or cancel it, then ask again",
    0x1D02: "a wireless off is already in force; wait until it ends",
    0x1D03: ("input redirection or the debugger was started by hand in the Rosalina menu. Turn it off there (Rosalina menu, then the "
             "item that started it), then ask again"),
    0x1D05: ("a forced wireless connection is set in the Rosalina menu; after a Wi-Fi off the console might join another network or "
             "none. Disable it (Rosalina menu, System configuration), then ask again"),
}


@dataclass(frozen=True)
class Asked:
    """What the Mac knew when it sent the frame (it is also what the "off until" record carries, apart from the pre-read services)."""

    seconds: int
    op_id: bytes
    boot: int
    pre_end: int | None  # STATUS byte 130 before the call
    pre_count: int | None  # byte 131 before the call
    stops: int | None  # the reply's stop bits, None when the reply was not read
    pre_input: bool = False  # input started by the link before the call
    pre_debugger: bool = False
    pre_stream: bool = False


@dataclass(frozen=True)
class Verdict:
    """The class (OK, FAILED or UNKNOWN), a code word, the text and data; ``rearm`` the ARM bits the tool re-arms (input 1, debugger 2)."""

    cls: str
    code: str
    text: str
    data: dict[str, object] = field(default_factory=dict)
    rearm: int = 0


def stopped_names(asked: Asked) -> list[str]:
    """What the off stopped: from the reply's bits, else (a lost reply) what the pre-read says was running, as "may have"."""
    if asked.stops is not None:
        return [name for bit, name in STOP_NAMES if asked.stops & bit]
    out = []
    if asked.pre_stream:
        out.append("the stream")
    if asked.pre_input:
        out.append("input")
    if asked.pre_debugger:
        out.append("the debugger")
    return out


def rearm_bits(asked: Asked, status: frames.Status | None) -> int:
    """The ARM bits (input 1, debugger 2) to re-arm: the reply's stop bits when the reply was read; else the services the pre-read
    said the link had on that STATUS no longer shows as the link's."""
    if asked.stops is not None:
        return (INPUT_BIT if asked.stops & frames.RADIO_STOP_INPUT else 0) | (DEBUGGER_BIT if asked.stops & frames.RADIO_STOP_DEBUGGER else 0)
    bits = 0
    if asked.pre_input and (status is None or status.input_arm != 2):
        bits |= INPUT_BIT
    if asked.pre_debugger and (status is None or status.debugger_arm != 2):
        bits |= DEBUGGER_BIT
    return bits


def stop_advice(names: list[str], *, lost: bool) -> str:
    """The words about what was stopped (the stream is never restarted by the tool)."""
    if not names:
        return ""
    lead = "may have been stopped" if lost else "were stopped" if len(names) > 1 else "was stopped"
    advice = "; start the stream again with n3ds_stream_start" if "the stream" in names else ""
    return f"{' and '.join(names)} {lead}{advice}"


BACKSTOP_CODE = 0xFE  # `done` written by the core when the firmware gave no verdict in the off's seconds + 28 s (not an MCP_E_ code)


def classify(asked: Asked, facts: RadioFacts) -> Verdict:
    """Class what the console said after the off. ``done ok`` gets the full check (end reason 1 to 3 and the count one higher) and
    ``started`` or ``pending`` after the re-ask is UNKNOWN, on every path (rev2 amendment of 26.4, review S2): with the link up the
    radio cannot really be off."""
    status = facts.status
    stopped = stopped_names(asked)
    base: dict[str, object] = {"asked_s": asked.seconds, "back_after_s": round(facts.back_after_s, 1), "stopped": stopped}
    if facts.op_state is None:  # the boot count moved: the op id says nothing, every part of the state is read back
        seen_end = "not read" if status.radio_end is None else str(status.radio_end)
        return Verdict(FAILED, "cut_by_reboot", f"cut_by_reboot: {CUT_BY_REBOOT_WORDS} (end reason read: {seen_end})", base,
                       rearm_bits(asked, status))
    state, end, count = facts.op_state, status.radio_end, status.radio_count
    seen = f"end reason {end}, off count {count} (before the call: {asked.pre_end}, {asked.pre_count})"
    if state in (frames.OpState.NOT_SEEN, frames.OpState.CANCELLED):
        return Verdict(FAILED, "not_received", f"not_received: {NOT_RECEIVED_WORDS}", base)
    if state is frames.OpState.UNKNOWN:
        return Verdict(UNKNOWN, "op_unknown", f"the console cannot say what became of the off; {seen}", base)
    if state is frames.OpState.DONE_ERROR and facts.op_code == BACKSTOP_CODE:  # the core's backstop: it cannot say whether the radio came back
        return Verdict(UNKNOWN, "radio_backstop", f"the console's own time limit for the off ran out with no verdict, so it cannot say whether the "
                       f"radio came back; {seen}", base)
    if state is frames.OpState.DONE_ERROR:
        return _failed_after_ok(asked, facts, base, seen)
    if state in (frames.OpState.STARTED, frames.OpState.PENDING):
        return Verdict(UNKNOWN, "still_started", f"the off still reads {state.name.lower()} on the console after 60 s; {seen}", base)
    plus_one = asked.pre_count is not None and count == (asked.pre_count + 1) & 0xFF  # no pre-read: nothing to compare (N2)
    if end in ENDED_BY and plus_one:
        data = {**base, "off_ms": status.radio_ms, "ended_by": ENDED_BY[end]}
        return Verdict(OK, "ok", "", data, rearm_bits(asked, status))
    return Verdict(UNKNOWN, "off_unconfirmed", f"the console says the off is done, but its status does not confirm it: {seen}", base,
                   rearm_bits(asked, status))


def _failed_after_ok(asked: Asked, facts: RadioFacts, base: dict[str, object], seen: str) -> Verdict:
    """OP_QUERY 3 (done with an error): IO takes the words of byte 130, BUSY the generic words, anything else its name."""
    name = frames.error_name(facts.op_code)
    end, count = facts.status.radio_end, facts.status.radio_count
    if name == "BUSY":
        return Verdict(FAILED, "radio_off_failed", f"radio_off_failed: {BUSY_WORDS}", base)
    if name == "IO" and end in FAILED_WORDS:
        words = FAILED_WORDS[end]
    elif name == "IO":
        words = f"the off failed with end reason {end} as the console reads it; the radio is on"
    else:
        words = f"the console ended the off with the error {name}; {seen}"
    if asked.pre_count is not None and count == asked.pre_count and end in (7, 8, 9):
        words += " (the off count did not change: nothing was off)"
    rearm = rearm_bits(asked, facts.status) if end in _DISARMED_AFTER and name == "IO" else 0
    return Verdict(FAILED, "radio_off_failed", f"radio_off_failed: {words}", {**base, "end_reason": end}, rearm)


def no_return_verdict(asked: Asked, until_text: str) -> Verdict:
    """UNKNOWN: the console did not answer again within the time allowed (a deadline is never FAILED)."""
    return Verdict(UNKNOWN, "no_return",
                   f"no_return: the console did not come back by {until_text}. Why, likeliest first: {NO_RETURN_WORDS} Then {CLEAR_LATCH}",
                   {"asked_s": asked.seconds, "stopped": stopped_names(asked)})
