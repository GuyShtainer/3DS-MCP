"""The rules that stand in for the person at the guard window when nobody is there (UNATTENDED-PLAN revision 4, 3.1, 3.2).

``KeeperRules`` is what ``GuardEngine(rules=...)`` asks; ``PolicyRules`` is the real one. Every source is injected.
Nothing here raises: an inner error is a refusal ``rules_error: <error type>``. No refusal repeats a path, an address or
a title id.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.script import Step
from threeds_mcp.unattended import positions as switches
from threeds_mcp.unattended.park import read_park, status_summary
from threeds_mcp.unattended.policy import (
    Policy,
    PolicyError,
    allows,
    check_console_host,
    check_gateway,
    covers,
    days_left,
    warns,
)

SERVER_NAME = "3ds-mcp serve"  # the only program that may say hello to a keeper
GATEWAY_MAX_AGE_S = 90.0


@dataclass(frozen=True)
class Peer:
    """The process on the other end of a connection; ``uid`` or ``cwd`` None means it could not be read."""

    pid: int
    uid: int | None
    cwd: str | None


class KeeperRules(Protocol):
    """What the engine asks instead of a person. No method raises."""

    def admit(self, peer: Peer | None, name: str) -> str:
        """"" when this program may connect, else ``<code>: <text>``."""

    def judge(self, console_id: str, host: str, *, play: bool = False) -> str:
        """"" when the console may be served (with ``play``: may get input), else ``<code>: <text>``."""

    def reachable(self, console_id: str, host: str) -> str:
        """"" when the console is one the policy takes and can be spoken to from here, else ``<code>: <text>``."""

    def check_script(self, console_id: str, steps: Sequence[Step]) -> str:
        """"" when the validated script holds no menu combo, else ``menu_combo: <text>``."""

    def console_status(self, console_id: str, host: str) -> dict[str, Any]:
        """``{"refused": judge(...), "park": <park summary, or None when it cannot be read>}``."""

    def policy_status(self) -> dict[str, Any]:
        """``{"code": "" or a PolicyError code, "days_left": int or None, "warn": bool}``."""


def _rules_error(exc: Exception) -> str:
    return f"rules_error: {type(exc).__name__}"


def _refusal(exc: PolicyError) -> str:
    return f"{exc.code}: {exc}"


def _inside(cwd: str, folder: str) -> bool:
    """True when the real path of ``cwd`` is ``folder``'s or below it, compared part by part."""
    parts = Path(os.path.realpath(folder)).parts
    return Path(os.path.realpath(cwd)).parts[: len(parts)] == parts


class PolicyRules:
    """The rules of the installed policy file."""

    def __init__(
        self,
        *,
        load: Callable[[], Policy],
        consoles: Callable[[], Mapping[str, str]],
        folder: Callable[[str], Path],
        read_mac: Callable[[str], str],
        combo: Callable[[str], str],
        sleep_clock: Callable[[], float],
        uid: int,
        positions: Callable[[], switches.Positions] = switches.load,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """``load()`` returns the installed policy and is read at every use; ``consoles()`` returns ``{id: host}`` of the
        enabled paired consoles; ``folder(id)`` is a console's state folder; ``read_mac(host)`` reads the router (slow);
        ``combo(id)`` is the menu combo text of that console's ``console.toml``; ``sleep_clock`` counts seconds and must
        go on while the machine sleeps; ``uid`` is the only user that may connect; ``positions()`` returns the guard
        app's switches and is read at every use; ``wall()`` is the time of day."""
        self._load = load
        self._consoles = consoles
        self._folder = folder
        self._read_mac = read_mac
        self._combo = combo
        self._sleep_clock = sleep_clock
        self._uid = uid
        self._positions = positions
        self._wall = wall
        self._gateways: dict[str, tuple[str, float]] = {}  # host -> (router address, when read); never shown

    def admit(self, peer: Peer | None, name: str) -> str:
        """This user, the MCP server, and started inside a project of the policy; "" or the first thing that fails."""
        try:
            if peer is None or peer.uid != self._uid:
                return "wrong_user: the program does not belong to this user"
            if name != SERVER_NAME:
                return f"wrong_name: only {SERVER_NAME} may connect"
            projects = self._load().projects
            cwd = peer.cwd
            if cwd is None or not os.path.isabs(cwd) or not any(_inside(cwd, folder) for folder in projects):
                return "wrong_folder: the program was not started inside a project of the policy"
            return ""
        except PolicyError as exc:
            return _refusal(exc)
        except Exception as exc:  # noqa: BLE001 - the contract: an inner error refuses
            return _rules_error(exc)

    def reachable(self, console_id: str, host: str) -> str:
        """The first of these that refuses, "" when none does: policy, covered, same host, private host, home router. No
        park and no switch is looked at. It reads files and never waits for the router."""
        try:
            policy = self._load()
            consoles = self._consoles()
            if not covers(policy, console_id, consoles):
                return "not_covered: the policy does not take this console"
            if consoles[console_id] != host:
                return "console_changed: the console's host is not the one this keeper was started with"
            check_console_host(host)
            kept = self._gateways.get(host)
            if kept is None or self._sleep_clock() - kept[1] > GATEWAY_MAX_AGE_S:
                return "gateway_unreadable: the home router has not been read lately"
            check_gateway(policy, kept[0])
            return ""
        except PolicyError as exc:
            return _refusal(exc)
        except Exception as exc:  # noqa: BLE001 - the contract: an inner error refuses
            return _rules_error(exc)

    def judge(self, console_id: str, host: str, *, play: bool = False) -> str:
        """The first rule that refuses, in this order: ``reachable`` (policy, covered, same host, private host, home
        router), park, and with ``play`` the rules' input switch, the guard app's switches and its time (over by more
        than ``GRACE_S``; a call that started in time may finish). It reads files and never waits for the router."""
        try:
            refused = self.reachable(console_id, host)
            if refused:
                return refused
            park = read_park(self._folder(console_id))
            if park is not None:
                return f"parked: {park.reason}: {park.hand_step}"
            if not play:
                return ""
            if not allows(self._load(), console_id, "input"):
                return "switched_off: the policy does not allow input"
            positions = self._positions()
            return self._switch_refusal(positions, console_id) or self._time_refusal(positions)
        except PolicyError as exc:
            return _refusal(exc)
        except Exception as exc:  # noqa: BLE001 - the contract: an inner error refuses
            return _rules_error(exc)

    def switches_refusal(self, console_id: str) -> str:
        """Why the guard app's switches refuse input on this console now, "" when they do not; the time is not looked at.
        An inner error is a refusal."""
        try:
            return self._switch_refusal(self._positions(), console_id)
        except PolicyError as exc:
            return _refusal(exc)
        except Exception as exc:  # noqa: BLE001 - the contract: an inner error refuses
            return _rules_error(exc)

    def _switch_refusal(self, positions: switches.Positions, console_id: str) -> str:
        """No file is refused only under full control (without it, as before there were switches); a broken one always."""
        policy = self._load()
        if positions.state == switches.MISSING:
            return "switches_unset: The guard app's switches are not set yet." if policy.full_control else ""
        if positions.state == switches.BROKEN:
            return "switches_unset: The guard app's switches cannot be read."
        if switches.level(positions, policy, console_id, "press", True) == switches.OFF:
            return f'switched_off: the guard app\'s switch "{switches.SWITCHES["press"].label}" is off'
        return ""

    def _time_refusal(self, positions: switches.Positions) -> str:
        """Refused only when the time was closed ``GRACE_S`` ago too."""
        if positions.state != switches.SET:
            return ""
        now = self._wall()
        said = switches.time_says(positions, now, 0)
        return f"time_over: {said}" if said and switches.time_says(positions, now - switches.GRACE_S, 0) else ""

    def refresh_gateway(self) -> None:
        """Read the router of every console's host and keep it; a failed read forgets that host's. The only call that
        starts a program (up to 15 s a host), so only the keeper's own thread runs it."""
        try:
            hosts = set(self._consoles().values())
        except Exception:  # noqa: BLE001 - no consoles: nothing kept, so judge refuses
            self._gateways = {}
            return
        for host in hosts:
            started = self._sleep_clock()  # the age counts from before the read
            try:
                self._gateways[host] = (self._read_mac(host), started)
            except Exception:  # noqa: BLE001 - judge says gateway_unreadable
                self._gateways.pop(host, None)

    def check_script(self, console_id: str, steps: Sequence[Step]) -> str:
        """No step of any script may hold the console's menu combo or Rosalina's default one; an unreadable config
        refuses."""
        try:
            # imported here: the input package imports every tool
            from threeds_mcp.input._rules import forbidden_combos, held_set, refuse_combo
            from threeds_mcp.server.results import Refused

            try:
                combos = forbidden_combos(lambda: self._combo(console_id))
                for index, step in enumerate(steps):
                    refuse_combo(index, held_set(step), combos)
            except Refused as exc:
                return f"menu_combo: {exc.text}"
            return ""
        except Exception as exc:  # noqa: BLE001 - the contract: an inner error refuses
            return _rules_error(exc)

    def console_status(self, console_id: str, host: str) -> dict[str, Any]:
        """What the status says of one console: why it is refused ("" when not) and its park."""
        refused = self.judge(console_id, host)
        try:
            park = status_summary(read_park(self._folder(console_id)))
        except Exception as exc:  # noqa: BLE001 - unknown is not "not parked"
            return {"refused": refused or _rules_error(exc), "park": None}
        return {"refused": refused, "park": park}

    def policy_status(self) -> dict[str, Any]:
        """The policy's own state: its refusal code, the days left and whether to warn."""
        try:
            policy, today = self._load(), date.today()
            return {"code": "", "days_left": days_left(policy, today), "warn": warns(policy, today)}
        except PolicyError as exc:
            return {"code": exc.code, "days_left": None, "warn": False}
        except Exception:  # noqa: BLE001 - the contract: an inner error refuses
            return {"code": "rules_error", "days_left": None, "warn": False}
