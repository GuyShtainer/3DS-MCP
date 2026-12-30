"""The route table (PLAN 9.2): which road a routed tool takes, fixed when the call starts.

``RouteTable`` keeps the last ``Detection`` (``link/detect.py``). ``decide`` is a pure function of the requested route
(``auto | link | stock``), the detection, the capability bit the tool needs and whether the tool has a stock route at all:

=============================  ==============================================  =====================================
detection                      ``auto``                                        ``link``
=============================  ==============================================  =====================================
none yet (never detected)      stock (a link-only tool: tries the link)        tries the link
stock (no answer, inert, ...)  stock with a note (link-only: REFUSED + fix)    REFUSED with the code's reason + fix
link, bit set or none needed   link                                            link
link, bit missing              stock with a note (link-only: REFUSED)          REFUSED ``link_unsupported``
=============================  ==============================================  =====================================

``stock`` always means stock; a link-only tool refuses it. The returned ``RouteDecision`` is frozen: a tool body reads its
route from it and nowhere else, so a refresh or a link loss in the middle of a call cannot move the call to another road. A link
failure inside a call is that call's result; nothing here re-runs a call on the stock route. The next call decides again.

Detection runs at server start (``refresh``), again after a link call found the connection lost (``mark_lost``), and again when a
cached "no" is old (``redetect_due``: 10 s for an asleep or unreachable console, 30 s for a pairing problem): at the
start of the next routed call, inside its body, before the tool reads its budget; never inside a settle window or a reply wait. ``describe`` is the ``route`` section of ``n3ds_status``: it reads what was cached
and never connects. Whether the console is there NOW is not the route table's to say: ``server/presence.py`` pings for that.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anyio

from threeds_mcp.link import frames
from threeds_mcp.link.armstate import arm_notice, armed_bits
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused, unknown

if TYPE_CHECKING:  # link.client reaches screens.image, which this module is imported from: no runtime import at the top
    from threeds_mcp.link import client as link
    from threeds_mcp.link.detect import Detection
    from threeds_mcp.server.presence import Presence

Requested = Literal["auto", "link", "ftp", "stock"]
ROUTES = ("auto", "link", "ftp", "stock")

_REASON_OF_CODE: dict[str, Reason] = {
    "not_paired": Reason.LINK_NOT_PAIRED, "inert": Reason.LINK_INERT, "bad_key": Reason.LINK_BAD_KEY,
    "unsupported": Reason.LINK_UNSUPPORTED, "version": Reason.LINK_UNSUPPORTED, "no_budget": Reason.DEADLINE,
    "no_route": Reason.LINK_UNREACHABLE, "local_network_blocked": Reason.LINK_UNREACHABLE,
}  # fmt: skip

# C1-HANDSFREE 3.1: a cached "stock" detection is looked at again by the next routed call once it is this old. Codes that are
# not listed (inert, version, refused, no_host) change only after ``mark_lost`` or a restart.
RETRY_FAST = frozenset({"unreachable", "no_route", "lost", "busy", "local_network_blocked"})
RETRY_SLOW = frozenset({"not_paired", "bad_key", "protocol"})
REDETECT_FAST_S = 10.0
REDETECT_SLOW_S = 30.0
RECENT_S = 5.0  # how old a STATUS may be and still stand for what the console holds now
# FTP-PLAN 3.1: before FTP is chosen, an "inert" or "refused" detection this old is detected again (the sets above do not change:
# the tidy watchers read them too).
FTP_REDETECT_S = 30.0
FTP_REDETECT_CODES = frozenset({"inert", "refused"})
# FTP-PLAN 3.4: a refused, unanswered or non-ftpd port 5000 is remembered this long.
FTP_NO_MEMORY_S = 10.0

# What the plan asks of n3ds_status (PROTOCOL.md 8.1), by group: the STATUS fields each group needs. A group is "not reported
# yet" until the payload holds every one of its fields whole. "module_headroom" is not a group: the manifest, not STATUS
# byte 104, is its only source, so describe() states it once under its own key (a value, or "not known"), never also as
# "not reported yet" or "not read" (M1c-1 nit n1).
STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "battery_charging": ("battery_pct", "charging"), "sd_free": ("sd_free",),
    "timers": ("quiet_ms_left", "keep_awake_ms_left", "release_ms_left"), "running_title": ("running_title",),
    "cpu_clock": ("cpu_mhz",), "permissions": ("permissions", "delete_setting"),
    "armed": ("input_arm", "debugger_arm"), "grants": ("granted_folders",), "staged_update": ("staged_update", "staged_sha4"),
    "stream": ("stream",),
}  # fmt: skip
# Fields kept out of the n3ds_status data: the title id would reach the AI, which may quote it (privacy; nit r4 is open).
STATUS_DATA_HIDDEN = frozenset({"running_title", "radio_end", "radio_count", "radio_ms"})  # the radio bytes are shown as radio_last
RADIO_END_WORDS = {0: "none this boot", 1: "timer", 2: "hand", 3: "page", 4: "not_confirmed", 5: "cut_by_reboot", 6: "hand_off",
                   7: "network_held", 8: "park_timeout", 9: "note_failed"}  # STATUS byte 130 (WIRELESS-OFF.md 26.5)


def not_reported_yet(status: frames.Status) -> list[str]:
    """The groups of ``STATUS_GROUPS`` the console did not carry in this STATUS."""
    return [group for group, names in STATUS_GROUPS.items() if not all(n in status.carried for n in names)]


@dataclass(frozen=True)
class RouteDecision:
    """The road one call takes. ``refusal`` is set when the call must end as REFUSED with nothing sent."""

    route: str  # "link", "stock" or "ftp" (the caller named it; nothing else answers "ftp" here)
    requested: str
    note: str = ""
    refusal: ToolResult | None = None

    @property
    def try_ftp(self) -> bool:
        """True when FTP may be the road of this call: it was named, or ``auto`` found the link is not the road (FTP-PLAN 3.1).
        Whether port 5000 really answers, and whether changes are allowed, is for ``FtpLook`` and ``ftp_standing`` to say."""
        return self.requested == "ftp" or (self.requested == "auto" and self.route != "link")


def check_requested(requested: object) -> str:
    """``requested`` as one of ``ROUTES``; anything else is a bad argument (the caller raises ``Refused``)."""
    if requested not in ROUTES:
        raise ValueError(f"route must be one of {', '.join(ROUTES)}")
    return str(requested)


def _refuse_link(detection: Detection, tool: str) -> ToolResult:
    from threeds_mcp.link.detect import FIXES  # noqa: PLC0415

    reason = _REASON_OF_CODE.get(detection.code, Reason.LINK_UNREACHABLE)
    return refused(reason, f"{tool} needs the Rosalina-MCP link: {detection.note or FIXES.get(detection.code, '')}")


def decide(requested: str, detection: Detection | None, *, bit: int | None, link_only: bool, tool: str) -> RouteDecision:
    """The table above. Pure: no I/O, no clock. ``requested="ftp"`` is answered ``ftp`` for every tool, link-only or not; the look at
    port 5000 and ``ftp_standing`` are the caller's (FTP-PLAN 3.1, 3.3)."""
    if requested == "ftp":
        return RouteDecision("ftp", requested)
    if requested == "stock":
        if link_only:
            return RouteDecision("stock", requested, refusal=refused(Reason.BAD_ARGUMENT, f"{tool} has no stock route"))
        return RouteDecision("stock", requested)
    if detection is None:
        if requested == "link" or link_only:
            return RouteDecision("link", requested, "the link was not detected yet; trying it")
        return RouteDecision("stock", requested, "the link was not detected yet")
    if detection.route != "link":
        if requested == "link" or link_only:
            return RouteDecision("stock", requested, refusal=_refuse_link(detection, tool))
        return RouteDecision("stock", requested, f"stock route: {detection.note}")
    if bit is not None and not detection.has(bit):
        from threeds_mcp.link.detect import CAP_NAMES  # noqa: PLC0415

        name = CAP_NAMES.get(bit, f"bit {bit}")
        text = f"the console's fork does not report the capability {name}"
        if detection.hello is not None:
            text += f" (fork build {detection.hello.build}; a newer fork build adds it)"
        if requested == "link" or link_only:
            return RouteDecision("stock", requested, refusal=refused(Reason.LINK_UNSUPPORTED, f"{tool}: {text}"))
        return RouteDecision("stock", requested, f"stock route: {text}")
    return RouteDecision("link", requested)


# What the link said decides what FTP may do (FTP-PLAN 3.1 table). Codes of ``link/detect.py``.
_FTP_ALLOWED_CODES = frozenset({"unreachable", "no_route", "lost", "local_network_blocked", "inert"})
_FTP_NOT_PROVEN_CODES = frozenset({"bad_key", "busy", "version", "protocol", "refused"})
NOT_PROVEN_NOTE = "FTP cannot prove which console this is"


@dataclass(frozen=True)
class FtpStanding:
    """What FTP may do, by what the link said (FTP-PLAN 3.1 and 4.7). ``look`` False: no look at all (no address, or nothing detected).
    ``changes`` False: a change is REFUSED ``ftp_not_proven`` and ``why`` says which row. ``read_note`` is carried by a read.
    ``needs_tag``: a change also needs the card tag on the connection that makes it (FULL-FTP-PLAN 4.6)."""

    look: bool
    changes: bool
    why: str = ""
    read_note: str = ""
    needs_tag: bool = False


def ftp_standing(detection: Detection | None, *, holds_key: bool, consoles: int = 1, link_fresh: bool = True) -> FtpStanding:
    """The table of FTP-PLAN 3.1, plus the two-consoles rule of 4.7. Pure: no I/O, no clock. ``holds_key``: this Mac holds a link key
    for the console; ``consoles``: how many consoles are configured; ``link_fresh``: a "link" answer is less than 30 s old.
    A code that is not listed is treated as not proven.

    With two or more consoles (FULL-FTP-PLAN 4.6) a change needs a fresh "link" answer, or, only when the link does not answer
    at all, the card tag. Any other answer of the link refuses, whatever the tag says."""
    if detection is None or detection.code == "no_host":
        return FtpStanding(False, False, "no address to look at" if detection is not None else "the link was not detected yet")
    if detection.route == "link" or detection.code in _FTP_ALLOWED_CODES:
        changes, why = True, ""
    elif detection.code == "not_paired" and not holds_key:
        changes, why = True, ""
    elif detection.code == "not_paired":
        changes, why = False, "this Mac holds a link key for this console but the console says it is not paired: it may be another console"
    else:
        changes, why = False, f"the link answered {detection.code or 'unexpectedly'} and not as this console should: FTP cannot prove it is the same one"
    note = "" if changes else NOT_PROVEN_NOTE
    needs_tag = False
    if consoles >= 2:
        note = NOT_PROVEN_NOTE
        if detection.route == "link" and not link_fresh:
            changes, why = False, "two or more consoles are configured and the link's answer is older than 30 s"
        elif detection.route != "link":
            needs_tag = changes  # the answers that let one console be changed: the link is silent, so the card must say which it is
    return FtpStanding(True, changes, why, note, needs_tag)


class FtpLook:
    """What the last look at port 5000 found (FTP-PLAN 3.4): the memory of the one look at a silent listener and of a "no".

    ``now`` is the clock; ``answers`` returns a value that changes when the link's or the debugger's answer changes (a silent
    listener is looked at again then); ``pushing`` says an FBI push of this server is open to the console (no look at all)."""

    def __init__(self, now: Callable[[], float], *, answers: Callable[[], object] = lambda: None,
                 pushing: Callable[[], bool] = lambda: False) -> None:
        self._now = now
        self._answers = answers
        self._pushing = pushing
        self._no_until = 0.0
        self._silent = False
        self._silent_answers: object = None
        self._found: bool | None = None  # what the last look found: True ftpd, False not, None no look yet
        self.looks = 0  # counted for tests and status: how many looks were allowed

    def pushing(self) -> bool:
        """True while this server has an FBI push open to the console."""
        return self._pushing()

    def may_look(self, forced: bool) -> bool:
        """True when a look at port 5000 may be made now. Never while a push is open; ``forced`` (``route="ftp"``) looks again
        otherwise, even at a silent listener or inside the 10 s of a remembered "no"."""
        if self._pushing():
            return False
        if forced:
            return True
        if self._now() < self._no_until:
            return False
        return not (self._silent and self._answers() == self._silent_answers)

    def record(self, kind: str) -> None:
        """Remember a look: ``found``, ``unreachable``, ``not_ftpd`` or ``silent`` (the ``Fault`` kinds of the client)."""
        self.looks += 1
        self._found = kind == "found"
        if kind == "found":
            self._no_until, self._silent = 0.0, False
        elif kind in ("unreachable", "not_ftpd"):
            self._no_until = self._now() + FTP_NO_MEMORY_S
        elif kind == "silent":
            self._silent, self._silent_answers = True, self._answers()

    @property
    def found(self) -> bool | None:
        """True when the last look found ftpd, False when it found nothing like it, None before any look."""
        return self._found

    @property
    def silent(self) -> bool:
        """True when the last look found a listener that stayed silent."""
        return self._silent


class RouteTable:
    """The last detection, and when to detect again. ``detector`` is a blocking call that returns a ``Detection`` (None: no
    detection is possible, as in a server with no console address; every ``auto`` call is then stock)."""

    def __init__(self, detector: Callable[[], Detection] | None, now: Callable[[], float], build_dir: Path | None = None,
                 *, lan_host: str | None = None, lan_check: Callable[[str], bool | None] | None = None) -> None:
        self._detector = detector
        self._lan_host = lan_host  # the console's address, for ``describe``'s Local Network check only (never shown)
        self._lan_check = lan_check
        self._build_dir = build_dir  # where MANIFEST.json is read for the headroom; None: the install's default
        self._now = now
        self._detection: Detection | None = None
        self._stale = False
        self._lost_why = ""
        self._status: frames.Status | None = None
        self._status_at = 0.0
        self._heard_at: float | None = None  # when the module last answered anything
        self._lost_since_heard = False  # the link was lost, or the console restarted, after that answer
        self.refreshes = 0
        self._lost_hooks: list[Callable[[], None]] = []
        self._status_hooks: list[Callable[[frames.Status], None]] = []
        self._arm_check_due = True  # the next STATUS is the first since a loss (or since the server started): look for a leftover arm
        self.arm_notice: str | None = None  # M5-1 B: words for the user when a service the link started is still on after a loss
        self._notice_unshown = False  # the notice was made and no tool result has carried it yet (S3)
        self._ftp: tuple[FtpLook, str] | None = None  # the FTP look and the words ``describe`` shows when it found ftpd

    def attach_ftp(self, look: FtpLook, notice: str) -> None:
        """Let ``describe`` report what ``look`` last found, with ``notice`` (the FTP runner calls this when it is built)."""
        self._ftp = (look, notice)

    def _describe_ftp(self, data: dict[str, Any]) -> None:
        """Add the ``ftp`` entry when the last look found ftpd. Reads the memory of that look only: it never connects."""
        if self._ftp is not None and self._ftp[0].found:
            data["ftp"] = {"found": True, "notice": self._ftp[1]}

    @property
    def detection(self) -> Detection | None:
        """The cached detection, or None before the first."""
        return self._detection

    def refresh(self) -> Detection | None:
        """Detect now (blocking: run it in a worker thread). Returns the new detection."""
        if self._detector is None:
            return None
        found = self._detector()
        self.refreshes += 1
        self._detection, self._stale, self._lost_why = found, False, ""
        self._lost_since_heard = False  # a new look replaces what the loss left open
        if found.route == "link" or found.hello is not None:
            self._heard_at = found.at
        if found.status is not None:
            self.note_status(found.status)
        return found

    def mark_lost(self, why: str) -> None:
        """A link call found the connection lost (or the console rebooted): detect again before the next call."""
        self._stale = True
        self._lost_why = why
        self._lost_since_heard = True
        self._arm_check_due = True
        for hook in self._lost_hooks:
            hook()

    def renew(self) -> None:
        """The machine lock was away: another session may have used or restarted the console. Detect again before the next call,
        drop the kept STATUS and run the lost hooks. Nothing was lost, so unlike ``mark_lost`` no STATUS is checked for a service
        left on and no notice is made."""
        self._stale, self._lost_why = True, "the machine lock was away"
        self._status, self._status_at = None, 0.0
        for hook in self._lost_hooks:
            hook()

    def add_lost_hook(self, hook: Callable[[], None]) -> None:
        """Call ``hook`` whenever ``mark_lost`` runs (the grant view empties itself: PLAN 6.3a)."""
        self._lost_hooks.append(hook)

    def add_status_hook(self, hook: Callable[[frames.Status], None]) -> None:
        """Call ``hook`` with each STATUS ``note_status`` takes (the restart note is settled by it)."""
        self._status_hooks.append(hook)

    @property
    def last_boot_count(self) -> int | None:
        """The boot count of the newest STATUS any link call read, or None."""
        return getattr(self._status, "boot_count", None)

    @property
    def heard_age_s(self) -> float | None:
        """Seconds since this server last heard the console's module, or None."""
        return None if self._heard_at is None else self._now() - self._heard_at

    def note_status(self, status: frames.Status | None) -> None:
        """Remember the newest STATUS any link call read, for ``describe``."""
        if status is not None:
            self._status, self._status_at = status, self._now()
            self._heard_at, self._lost_since_heard = self._status_at, False
            if self._arm_check_due:
                self._arm_check_due = False
                self.arm_notice = arm_notice(status)  # PLAN 4.4: the link ended by itself (low memory) and left a service on
                self._notice_unshown = self.arm_notice is not None
            elif self.arm_notice is not None and not armed_bits(status):
                self.arm_notice, self._notice_unshown = None, False  # it was stopped (by hand, or by the Mac's own DISARM)
            for hook in self._status_hooks:
                hook(status)

    @property
    def lan_host(self) -> str | None:
        """The console's address, for the status ping only: never put in a reply."""
        return self._lan_host

    def module_memory(self, on_network: bool | None) -> tuple[str, float | None, float | None]:
        """What is remembered of the module: ``(module, seconds since it last answered, seconds since it was looked for)``, ``module`` as
        in ``presence.Presence``. ``on_network`` False (no ping answer now): an old answer or code is ``not_looked``, never present."""
        from threeds_mcp.server import presence  # noqa: PLC0415 - presence imports the link package

        found, heard, now = self._detection, self._heard_at, self._now()
        age = None if heard is None else now - heard
        looked = None if found is None else now - found.at
        if self._lost_since_heard:
            module = presence.NOT_LOOKED
        elif found is None or found.route == "link" or (heard is not None and heard > found.at):
            module = presence.NOT_LOOKED if heard is None else presence.ANSWERED
        elif found.code == "no_route" and on_network:
            module = "local_network_blocked"  # the console answers ping and this process gets no route (plan 3.2)
        else:
            module = presence.NO_ANSWER if found.code in ("unreachable", "no_route", "lost") else found.code
        if on_network is False and module != presence.NO_ANSWER:
            module = presence.NOT_LOOKED
        return module, age, looked

    def forget_recent(self) -> None:
        """What the console holds is no longer known (a ``DISARM`` not proven by the STATUS after it): make the remembered STATUS
        too old for ``recent_input_arm`` and ``recent_title``, so the next call reads its own. It stays for ``describe`` and
        ``last_boot_count``."""
        self._status_at = min(self._status_at, self._now() - RECENT_S - 1.0)

    def take_notice(self) -> str | None:
        """The arm notice once: the first tool result after a loss carries it (PLAN 4.4, S3); ``n3ds_status`` shows it for as long
        as the service stays on. ``None`` when there is none or a result has carried it already."""
        if not self._notice_unshown:
            return None
        self._notice_unshown = False
        return self.arm_notice

    def recent_input_arm(self, max_age_s: float = RECENT_S) -> int | None:
        """STATUS byte 110 from a read at most ``max_age_s`` old, but only a reading that says input is on (1 or 2): a 0, a byte that
        is not carried or no recent read gives ``None`` and the caller reads STATUS itself."""
        if self._status is None or self._now() - self._status_at > max_age_s:
            return None
        byte = self._status.input_arm
        return byte if byte in (1, 2) else None

    def recent_title(self, max_age_s: float = RECENT_S) -> int | None:
        """The running title of a STATUS read at most ``max_age_s`` old: 0 is none; None is no recent read or a build that does
        not say. For the transcript's ``place`` note only: the id never reaches the AI."""
        if self._status is None or self._now() - self._status_at > max_age_s:
            return None
        return self._status.running_title

    def redetect_due(self) -> bool:
        """True when the next routed call detects again: after ``mark_lost``, or when a cached "stock" answer is old enough
        (``RETRY_FAST`` after ``REDETECT_FAST_S``, ``RETRY_SLOW`` after ``REDETECT_SLOW_S``). Pure: reads the cache and the clock,
        never connects. The tidy watchers ask this so they never start a detection themselves."""
        if self._detector is None:
            return False
        if self._stale:
            return True
        found = self._detection
        if found is None or found.route != "stock":
            return False
        age = self._now() - found.at
        if found.code in RETRY_FAST:
            return age >= REDETECT_FAST_S
        return found.code in RETRY_SLOW and age >= REDETECT_SLOW_S

    def _ftp_detect_due(self) -> bool:
        """FTP-PLAN 3.1: before FTP is chosen, nothing detected yet, or an ``inert``/``refused`` answer older than 30 s, is detected
        again. Pure: reads the cache and the clock."""
        if self._detector is None:
            return False
        found = self._detection
        if found is None:
            return True
        return found.route == "stock" and found.code in FTP_REDETECT_CODES and self._now() - found.at >= FTP_REDETECT_S

    def ftp_change_detect_due(self) -> bool:
        """FTPFIX m6: a change asked over ``ftp`` goes to whatever answers at the console's address, so a cached "link" answer older than
        ``FTP_REDETECT_S`` is not trusted. Pure: reads the cache and the clock."""
        found = self._detection
        return self._detector is not None and found is not None and found.route == "link" and self._now() - found.at >= FTP_REDETECT_S

    async def redetect_for_ftp_change(self) -> None:
        """Detect again (in a worker thread) when :meth:`ftp_change_detect_due`; the caller is a forced FTP change about to start."""
        if self.ftp_change_detect_due():
            await anyio.to_thread.run_sync(self.refresh)

    async def resolve(self, requested: str, *, bit: int | None = None, link_only: bool = False, tool: str) -> RouteDecision:
        """Decide the road for one call that is starting. Detects first when ``redetect_due`` (a loss, or an old cached no)."""
        if self.redetect_due() or (requested in ("auto", "ftp") and self._ftp_detect_due()):
            await anyio.to_thread.run_sync(self.refresh)
        return decide(requested, self._detection, bit=bit, link_only=link_only, tool=tool)

    def _headroom(self, status: frames.Status) -> str:
        """PLAN 3.5: the headroom of the manifest (of the three, "Which manifests") whose `build_number` is STATUS byte 0, else "not known"."""
        from threeds_mcp.rosalina import install  # noqa: PLC0415

        found = install.headroom_for_number(self._build_dir, status.build)
        return "not known" if found is None else install.headroom_text(found)

    def _debug_set(self, status: frames.Status) -> str:
        """Which debug set the running build is: the matched manifest's `debug_set` (STATUS byte 0), else "not known"."""
        from threeds_mcp.rosalina import install  # noqa: PLC0415

        return install.set_for_number(self._build_dir, status.build) or "not known"

    def describe(self, presence: Presence | None = None) -> dict[str, Any]:
        """The ``route`` section of ``n3ds_status``. ``presence`` is what was just asked: its ping answer replaces ``lan_check``, and
        with no answer everything here is marked as old. Without it, a cached ``no_route`` asks ``lan_check`` (one ICMP echo cached for
        60 s). Never connects; no address, key or code appears in it."""
        data = self._describe(presence)
        if presence is None:
            return data
        data.update(presence.fields())
        if presence.on_network is False and self._detection is not None:
            data["last_current"], data["current"] = data["current"], "unknown"
            data["old"] = "no ping answer now: the rest of this section is from an earlier look, not the console's state now"
        return data

    def _describe(self, presence: Presence | None) -> dict[str, Any]:
        found = self._detection
        data: dict[str, Any] = {"current": "unknown" if found is None else found.route, "detections": self.refreshes,
                                "redetect_due": self.redetect_due(), "lost_why": self._lost_why}  # fmt: skip
        if found is None:
            data["note"] = "the link has not been looked for yet" if self._detector else "no console address: stock only"
            self._describe_ftp(data)
            return data
        code, note = found.code, found.note
        blocked = False
        if code == "no_route" and self._lan_host is not None:
            if presence is not None:
                blocked = presence.on_network is True
            elif self._lan_check is not None:
                blocked = bool(self._lan_check(self._lan_host))
        if blocked:
            from threeds_mcp.link.detect import FIXES  # noqa: PLC0415

            code = "local_network_blocked"
            note = f"{FIXES[code]} (Python {sys.version_info.major}.{sys.version_info.minor})"
        data.update(code=code, note=note, age_s=round(self._now() - found.at, 1), problems=list(found.problems))
        if found.hello is not None:
            hello = found.hello
            data["fork"] = {"build": hello.build, "protocol": hello.version, "luma": f"{hello.luma_major}.{hello.luma_minor}"}
            data["capabilities"] = {"bits": hello.caps, "names": found.cap_names()}
            data["state_flags"] = found.flag_names()
        if self._status is not None:
            s = self._status
            data["console"] = {
                "age_s": round(self._now() - self._status_at, 1), "boot_count": s.boot_count, "uptime_s": s.uptime_s,
                "free_system": frames.memory_shown(s.free_system), "free_base": frames.memory_shown(s.free_base),
                "free_application": frames.memory_shown(s.free_application),
                "floor": s.floor, "job": s.job, "job_done": s.job_done, "job_total": s.job_total,
                "seconds_in_current_call": s.call_seconds, "last_error": s.last_error,
            }  # fmt: skip
            if s.low_memory is not None:
                data["console"]["low_memory"] = s.low_memory
            if self.arm_notice is not None:
                data["console"]["arm_notice"] = self.arm_notice
                self._notice_unshown = False  # n3ds_status showed it: the next link result does not repeat it (N-6)
            if s.enc_core is not None:
                data["console"]["encoder"] = "encoder core 3" if s.enc_core == 3 else "encoder core 1 (fallback)"
            data["not_reported_yet"] = not_reported_yet(s)
            data["console"].update({name: _shown(getattr(s, name)) for name in sorted(s.carried - STATUS_DATA_HIDDEN - {"module_headroom"})
                                    if name not in s.unread})  # headroom: once, top level only  # fmt: skip
            data["not_read"] = sorted(s.unread - STATUS_DATA_HIDDEN - {"module_headroom"})  # carried, but the console could not read them
            data["module_headroom"] = self._headroom(s)
            data["debug_set"] = self._debug_set(s)
            if s.anomalies:
                data["anomalies"] = list(s.anomalies)
            from threeds_mcp.link.detect import CAP_RADIO_OFF  # noqa: PLC0415

            if found.has(CAP_RADIO_OFF):
                if "radio_end" in s.carried and s.radio_end is not None:
                    data["radio_last"] = {"ended_by": RADIO_END_WORDS.get(s.radio_end, f"code {s.radio_end}"), "off_ms": s.radio_ms}
                if s.radio_count is not None:
                    data["radio_off_count"] = s.radio_count
            else:
                data["radio"] = "not on this console"
        self._describe_ftp(data)
        return data


def _shown(value: Any) -> Any:
    """A STATUS value as JSON: the 4-byte staged hash as hex."""
    return value.hex() if isinstance(value, bytes) else value


def settled_result(settled: link.Settled, what: str, **data: Any) -> ToolResult:
    """A ``Settled`` (link/client.py) as the tool result of PLAN 9.3: OK, REFUSED, FAILED or UNKNOWN (which the gate latches).
    The kind is never weakened: UNKNOWN stays UNKNOWN."""
    from threeds_mcp.link import client as link  # noqa: PLC0415

    kind = settled.kind
    if kind is link.ResultKind.OK:
        return ok(f"{what}: done", proof=settled.proof, **data)
    if kind is link.ResultKind.REFUSED:
        reason = _REASON_OF_CODE.get(settled.code, Reason.BAD_ARGUMENT if settled.code == "bad_request" else Reason.LINK_ERROR)
        return refused(reason, f"{what}: {settled.message or settled.code}")
    if kind is link.ResultKind.FAILED:
        if settled.code == "unreachable":
            return refused(Reason.LINK_UNREACHABLE, f"{what}: {settled.message}")  # nothing was sent
        if settled.code == "link_lost":
            return failed(Reason.LINK_LOST, f"{what}: {settled.message}", proof=settled.proof, **data)
        return failed(Reason.LINK_ERROR, f"{what}: {settled.message or settled.code}", code=settled.code, proof=settled.proof, **data)
    return unknown(Reason.LINK_UNSETTLED, f"{what}: {settled.message or settled.code}", code=settled.code, **data)
