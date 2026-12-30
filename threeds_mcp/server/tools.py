"""The small tools: status, now, stopwatch, stop, neutral, release and the unattended switch (the run tools are lane W2's ``run.tools``).

None of them sends to the console except ``n3ds_stop`` / ``n3ds_neutral`` (Kind.SAFETY, which
use the guard's abort and the direct neutral path). ``n3ds_status`` NEVER connects to the
console: it asks the local guard socket and reads files and caches.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable, Mapping
from typing import Any, Literal

import anyio

from threeds_mcp.config import ConfigError
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import Gate, GateSession, ServerIdentity, held_consoles
from threeds_mcp.server.presence import Presence, context_fields
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended import seats

STOP_BUDGET = ToolBudget(10.0, 0.0)  # abort + neutral; no lease is needed to stop


SWITCH_BUDGET = ToolBudget(120.0, 0.0)  # `on` waits 30 s for the keeper's first answer, `off` 60 s for its end
SWITCH_WAIT_S = 110.0  # inside the budget: a slower switch is answered, not cut off; its thread goes on


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.UTC).isoformat(timespec="milliseconds")


class Stopwatches:
    """Named stopwatches on the host monotonic clock."""

    def __init__(self, mono: Callable[[], float]) -> None:
        self._mono = mono
        self._started: dict[str, float] = {}
        self._laps: dict[str, float] = {}

    def apply(self, action: str, name: str) -> ToolResult:
        """Run ``start`` / ``lap`` / ``stop`` / ``reset`` on stopwatch ``name``."""
        now = self._mono()
        if action == "start":
            self._started[name] = self._laps[name] = now
            return ok(f"stopwatch {name} started", name=name, elapsed_s=0.0)
        if action == "reset":
            self._started.pop(name, None)
            self._laps.pop(name, None)
            return ok(f"stopwatch {name} cleared", name=name)
        if name not in self._started:
            return refused(Reason.BAD_ARGUMENT, f"stopwatch {name} is not running")
        elapsed = now - self._started[name]
        lap = now - self._laps[name]
        self._laps[name] = now
        if action == "stop":
            del self._started[name], self._laps[name]
        return ok(f"{name}: {elapsed:.3f} s", name=name, elapsed_s=round(elapsed, 3), lap_s=round(lap, 3))


StatusExtras = Callable[..., Mapping[str, Any]]  # takes the Presence when a ``presence`` asker is given too


def build_small_tools(
    console: Console,
    gate: Gate,
    identity: ServerIdentity,
    tool_names: Callable[[], list[str]],
    status_extras: StatusExtras | None = None,
    tools_status: StatusExtras | None = None,
    presence: Callable[[], Awaitable[Presence]] | None = None,
) -> list[ToolSpec]:
    """Return the specs of the small tools, bound to ``console`` and ``gate``.

    ``status_extras`` adds sections to ``n3ds_status`` (the wiring's manifests, files and link state); it must
    not touch the console and must not raise. ``tools_status`` (``Registry.tools_status``) is the ``tools`` section: the
    tool group, where it came from, how many tools are shown and which are hidden (or why the server started narrow).
    ``presence`` pings the console: the reply's text and ``on_network`` / ``module`` / ``module_age_s`` come from it."""
    stopwatches = Stopwatches(console.clock.mono)

    async def n3ds_status() -> ToolResult:
        """Is the console there, then the server's state: latch, fence, lock, guard, lease, last-seen Luma, flags, run.

        Each call pings the console (ICMP only, at most about 2 s, no TCP, no frame to the module). "On the network" means only that the
        ping was answered, never that the module works or is ready. What is known of the module is from earlier and carries its age.
        """
        from threeds_mcp.unattended import switch  # noqa: PLC0415 - deferred: the keeper's modules load with their first use

        seen = None if presence is None else await presence()
        guard = await console.guard.status()
        record = gate.peek_latch()
        guard_latch = gate.status_latch(guard)  # this console's own (R2-S1)
        latch = guard_latch or record or gate.memory_latch or gate.group_latch_reason()
        luma = console.gdb.last_luma()
        holder = gate.lock.holder()
        run = console.run.current()
        data = {
            "latch": {"set": latch is not None, "reason": latch, "guard": guard_latch, "record": record},
            **({"ftp_left": list(gate.ftp_left)} if gate.ftp_left else {}),
            "fence": console.fence.hint(),
            "lock": None if holder is None else {k: v for k, v in dataclasses.asdict(holder).items() if k != "last_used_wall"},
            "guard": {
                "reachable": guard.reachable, "protocol": guard.protocol, "bound": guard.bound,
                "lease_s": guard.lease_s, "playing": guard.playing, "error": guard.error,
            },  # fmt: skip
            "luma": None if luma is None else {
                "version": luma.version, "debugger_on": luma.debugger_on,
                "age_s": round(console.clock.mono() - luma.seen_mono, 1),
            },  # fmt: skip
            "calibration": console.calibration.describe(),
            "run": None if run is None else dataclasses.asdict(run),
            "unknown_pending": console.run.unknown_pending(),
            "context": context_fields(dataclasses.asdict(console.context.current()), console.clock.mono(), None if seen is None else seen.on_network),
            "server": {"pid": identity.pid, "code": identity.code, "tools": tool_names()},
        }
        data["unattended"] = switch.status_fields()
        data.update(_switches_status(gate, guard.unattended))
        if tools_status is not None:
            data["tools"] = dict(tools_status())
        if status_extras is not None:
            data.update(status_extras() if seen is None else status_extras(seen))
        if seen is not None:
            data.update(seen.fields())
        if guard.reachable:
            data["guard"]["mode"] = guard.mode
        if guard.unattended:
            data["guard"].update(policy=guard.policy, refused=guard.refusal_of(gate.console_id),
                                 park=(guard.parks or {}).get(gate.console_id))  # fmt: skip
        radio = None if gate.radio is None else await gate.radio.status_section()  # WO-3: a connect-only try, no frame at all; the gate settles the record under the lock
        if radio:
            data["radio"] = radio
        away = None if gate.release is None else gate.release.away_until()  # L5: a console away on a release; local state, no frame
        if away is not None:
            data["away_until"] = away
        off = None if gate.power is None else gate.power.status_line()  # local state, no frame: it never says plain "off"
        if off is not None:
            data["power_off"] = off
        pinned = gate.pin()  # S4, R2-N8: the lock is held by an open group, a release or a wireless-off; "away" is the word for the last two
        if pinned is not None:
            data["pinned"] = pinned[1]
        text = "server status" if seen is None else f"{gate.console_id}: {seen.words()}"
        return ToolResult(ResultClass.OK, None, text, data, latch)

    async def n3ds_now() -> ToolResult:
        """Host time and, when a good clock sample is young enough, the console's estimated time. The console is not asked."""
        wall = console.clock.wall()
        estimate = console.clock.console_time()
        console_part = (
            {"console_utc": None, "console_note": "no clock sample young enough"} if estimate is None else
            {"console_utc": _iso(estimate.utc), "console_age_s": round(estimate.age_s, 1), "console_source": estimate.source,
             "console_note": "estimated from an earlier clock sample; the console was not asked"}
        )  # fmt: skip
        return ok(f"host {_iso(wall)}", host_utc=_iso(wall), host_epoch=round(wall, 3), **console_part)

    async def n3ds_stopwatch(action: Literal["start", "lap", "stop", "reset"], name: str = "default") -> ToolResult:
        """A host-side stopwatch: start, lap, stop or reset the named one."""
        return stopwatches.apply(action, name)

    async def n3ds_neutral(session: GateSession) -> ToolResult:
        """Send neutral input straight to the console (not through the guard)."""
        return await _send_neutral(console, abort=False, console_id=gate.console_id)

    async def n3ds_stop(session: GateSession) -> ToolResult:
        """Abort whatever the guard is playing, then send neutral straight to the console. It does not stop a running folder copy (n3ds_job_cancel does)."""
        return await _send_neutral(console, abort=True, console_id=gate.console_id)

    async def n3ds_unattended_switch(session: GateSession, on: bool) -> ToolResult:
        """Switch unattended mode on or off: the keeper on this Mac that serves the console while nobody is there.

        It needs no console. A person may forbid agents this switch (in the menu bar icon); then go on with other work.
        Off is refused while something plays or when the keeper does not answer. The first on needs the person's rules file: the person installs it, never
        an agent. A sub-agent does not call this; it asks its main agent. n3ds_status shows the setting, whether the
        keeper is wanted and who switched last.
        """
        return await _switch_unattended(on)

    async def n3ds_release() -> ToolResult:
        """Release the machine-wide console lock (only when no console tool is running; the latch is untouched)."""
        result = await gate.let_go()
        if result.cls is ResultClass.OK and not held_consoles():
            seats.leave()  # the last console: this chat's place is free for another
        return result

    return [
        ToolSpec("n3ds_status", n3ds_status, Kind.LOCAL, n3ds_status.__doc__ or "", inert_ok=True),
        ToolSpec("n3ds_now", n3ds_now, Kind.LOCAL, n3ds_now.__doc__ or "", inert_ok=True),
        ToolSpec("n3ds_stopwatch", n3ds_stopwatch, Kind.LOCAL, n3ds_stopwatch.__doc__ or "", inert_ok=True),
        ToolSpec("n3ds_release", n3ds_release, Kind.LOCAL, n3ds_release.__doc__ or "", read_only=False),
        ToolSpec("n3ds_neutral", n3ds_neutral, Kind.SAFETY, n3ds_neutral.__doc__ or "", STOP_BUDGET, inert_ok=True),
        ToolSpec("n3ds_stop", n3ds_stop, Kind.SAFETY, n3ds_stop.__doc__ or "", STOP_BUDGET, inert_ok=True),
        ToolSpec("n3ds_unattended_switch", n3ds_unattended_switch, Kind.SAFETY, n3ds_unattended_switch.__doc__ or "",
                 SWITCH_BUDGET, inert_ok=True, reasons=frozenset({Reason.SWITCH_FORBIDDEN})),
    ]


def _switches_status(gate: Gate, unattended: bool) -> dict[str, Any]:
    """The guard app's switches as they hold for this console, the questions that wait and the chats with a place."""
    positions = pos.load()
    policy = gate.rules() if unattended else None
    levels = {} if positions.state == pos.MISSING else {
        key: pos.level(positions, policy, gate.console_id, key, unattended) for key in pos.SWITCHES}
    return {
        "switches": {"state": positions.state, "levels": levels, "ended": seats.chat_id() in positions.ended},
        "asks": pos.asks(),
        "chats": {"this": seats.chat_id(), "seats": seats.seats()},
    }


async def _switch_unattended(on: bool) -> ToolResult:
    """The unattended switch as an agent. REFUSED when the switch never reached ``on`` or ``off``; FAILED when they said
    no or are still at work (no reason code fits, and none of it latches). An exception ends FAILED at the gate."""
    from threeds_mcp.unattended import switch  # noqa: PLC0415 - deferred, as in n3ds_status
    from threeds_mcp.unattended.caller import Caller  # noqa: PLC0415

    done = None
    with anyio.move_on_after(SWITCH_WAIT_S):
        # never ``tee``: stdout belongs to the protocol
        done = await anyio.to_thread.run_sync(
            lambda: switch.switch(on, Caller.AGENT, folder=switch.folder_here()), abandon_on_cancel=True
        )
    data = {"on": on, "lines": [] if done is None else list(done.lines), **switch.status_fields()}
    if done is None:
        return ToolResult(ResultClass.FAILED, None, "still switching; look at n3ds_status", data)
    text = "; ".join(done.lines)
    if done.why == "":
        return ok(text, **data)
    if done.why == "refused":
        return ToolResult(ResultClass.FAILED, None, text, data)
    reason = Reason.SWITCH_FORBIDDEN if done.why == "forbidden" else Reason.BUSY  # "playing" or "busy"
    result = refused(reason, text)
    return dataclasses.replace(result, data=data)


ABORT_TIMEOUT_S = 1.0  # a wedged guard must not delay the direct neutral


async def _bounded_abort(console: Console) -> bool:
    """Ask the guard to abort, giving up after ``ABORT_TIMEOUT_S``."""
    with anyio.move_on_after(ABORT_TIMEOUT_S):
        return await console.guard.abort()
    return False


async def _send_neutral(console: Console, *, abort: bool, console_id: str) -> ToolResult:
    """The direct neutral burst FIRST (it needs nothing from the guard), then, for stop, a bounded guard
    abort and a second burst for anything the guard played in between."""
    aborted: bool | None = None
    try:
        count = await console.neutral()
    except ConfigError as exc:
        if abort:
            aborted = await _bounded_abort(console)
        return failed(Reason.BAD_ARGUMENT, f"no console configured: {exc}", guard_aborted=aborted)
    except OSError as exc:
        if abort:
            aborted = await _bounded_abort(console)
        try:
            console.guard.latch_pending(console_id, f"direct neutral failed: {exc}")
        except OSError as write_exc:
            return unknown(Reason.INTERNAL, f"neutral could not be sent: {exc}; latch not written: {write_exc}",
                           guard_aborted=aborted)  # fmt: skip
        return unknown(Reason.INTERNAL, f"neutral could not be sent: {exc}", guard_aborted=aborted)
    if abort:
        aborted = await _bounded_abort(console)
        try:
            await console.neutral()
        except (ConfigError, OSError):
            pass  # the first burst already went out
    return ok(f"{count} neutral packets sent", packets=count, guard_aborted=aborted)

