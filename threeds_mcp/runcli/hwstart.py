"""The hardware start of ``3ds-mcp run --hardware`` (B4 plan 2.3 steps 0 and 2-10; step 1, select and load, is the caller's).

Builds the slots with the recipe runner's own fence, takes the machine lock, refuses on every guard, latch, calibration and
plan problem BEFORE the first ``hello``, and only then asks the guard to bind this runner and waits for ``g``.

It never copies the serve start (no ``_prepare_slot``, no ``judge_release_at_start``, no ``rebuild_groups``, no idle releaser,
no catch start): the runner starts nothing a human did not ask for. Every refusal is an ``HwRefusal`` whose text carries no path,
address, title ID or status dict. Any refusal, error or cancel after the build runs ``HardwareStart.close()`` first."""

from __future__ import annotations

import json
import logging
import os
import secrets
import string
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread

from threeds_mcp import consoles
from threeds_mcp.config import ONE_CONSOLE_ID, console_state_dir, state_dir, using_console
from threeds_mcp import guard as guard_process
from threeds_mcp.gdb.catchrecord import pid_alive
from threeds_mcp.guardapp import words
from threeds_mcp.run.effects import LIVE_PREFIX, LIVE_SUFFIX
from threeds_mcp.run.transcript import OPEN_MARKER, _safe_pid
from threeds_mcp.runcli import lease
from threeds_mcp.runcli.fence import RecipeRunnerFence
from threeds_mcp.server.facade import GUARD_PROTOCOL
from threeds_mcp.server.gate import ServerIdentity, module_update_latch
from threeds_mcp.server.latchfiles import POWER_CLASS, read_latch
from threeds_mcp.server.results import Reason, Refused, ResultClass
from threeds_mcp.stress.fence import NoTty, require_tty

LOG = logging.getLogger("threeds_mcp.runcli")

RUNNER_NAME = "3ds-mcp run"
CODE_LETTERS = 4
STIMULUS_TOOLS = frozenset({"n3ds_show_picture", "n3ds_play_sound"})  # each needs a consent the fence never passes
CAUSES = frozenset({"claudecode", "tty", "console", "lock", "pin", "run_open", "guard", "latch", "lease_other", "calibration",
                    "plan", "lease_cap", "bind", "lease_short"})  # fmt: skip


class HwRefusal(Exception):
    """The hardware start cannot go on. ``code`` is the exit code (2: the command cannot run; 3: a latch; 4: the machine or the
    guard is not ready). ``cause`` is a short closed word; ``text`` is one plain line safe to print."""

    def __init__(self, code: int, cause: str, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.cause = cause
        self.text = text


@dataclass
class HardwareStart:
    """What a bound hardware start hands to the batch: the dispatcher and the chosen slot, the guard, the runner's fence and
    identity, the plans in selection order, the lease the batch needs, the runs folder, the accepted manifest names (for the
    scrub) and how many effect records a dead server left."""

    dispatcher: Any
    slot: Any
    console_id: str
    guard: Any
    fence: RecipeRunnerFence
    identity: ServerIdentity
    plans: list[Any]
    need_s: float
    runs_root: Path
    manifest_names: tuple[str, ...]
    recovered_effects: int
    _closed: bool = field(default=False, repr=False)

    async def close(self) -> None:
        """Idempotent and shielded: the guard connection, then every slot's machine lock, then each slot's file client (the stress
        runner's order)."""
        if self._closed:
            return
        self._closed = True
        with anyio.CancelScope(shield=True):
            try:
                await self.guard.aclose()
            finally:
                for slot in self.dispatcher.slots.values():
                    slot.gate.lock.release()
                    closer = getattr(slot.wiring.console.files, "close", None)
                    if closer is not None:
                        closer()


def runner_identity() -> ServerIdentity:
    """This process, named ``3ds-mcp run``, with a fresh 4-letter bind code (built like ``new_identity``, never by calling it)."""
    code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(CODE_LETTERS))
    return ServerIdentity(os.getpid(), RUNNER_NAME, code)


def _who(pid: int) -> str:
    return f"pid {pid}" if pid > 0 else "an unknown process"


def _open_run_pid(runs_root: Path) -> int | None:
    """The pid in the run folder's ``.open.json``, read without a lock; None for a missing, unreadable or dead owner."""
    try:
        data = json.loads((runs_root / OPEN_MARKER).read_text(encoding="utf-8"))
        pid = _safe_pid(data.get("pid")) if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    if pid is None or pid == os.getpid() or not pid_alive(pid):
        return None
    return pid


def _slot_for(dispatcher: Any, console: str | None) -> Any:
    slots = dispatcher.slots
    if console is None:
        from threeds_mcp.server.slots import _switched_off  # noqa: PLC0415, PLC2701 - the slot builder's own "enabled = false" rule

        known = [cid for cid in consoles.configured_ids() if not _switched_off(cid)]
        first = slots.get(ONE_CONSOLE_ID)  # n1 is always a slot, set up or not
        if ONE_CONSOLE_ID not in known and first is not None and not first.wiring.console.calibration.inert:
            known.insert(0, ONE_CONSOLE_ID)
        if len(known) > 1:
            raise HwRefusal(2, "console", "several consoles are set up; name one with --console")
        if not known:
            return dispatcher.primary
        console = known[0]
    slot = slots.get(console)
    if slot is None:
        raise HwRefusal(2, "console", "that console id is not set up; run 3ds-mcp doctor")
    return slot


def _dead_effect_pids() -> dict[tuple[str, str, str], int]:
    """(console id, kind, title) to the pid of the server that left the record, read before ``build_wiring`` removes the files."""
    pids: dict[tuple[str, str, str], int] = {}
    for path in state_dir().glob(f"{LIVE_PREFIX}*{LIVE_SUFFIX}"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            console_id = path.name[len(LIVE_PREFIX) : -len(LIVE_SUFFIX)]
            for entry in data["entries"]:
                pids[console_id, str(entry["kind"]), str(entry["title"])] = int(entry.get("pid", data["server_pid"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # recover_at_start skips the same file
    return pids


def _keep_recovered_effects(dispatcher: Any, pids: Mapping[tuple[str, str, str], int]) -> int:
    """``build_wiring`` deleted a dead server's effects files and kept the entries in that slot's ledger; put each back so the next
    server still sees it, with the dead server's pid, so this runner's own close of the same kind and title never drops it.
    Returns the count (never a title)."""
    count = 0
    for slot in dispatcher.slots.values():
        ledger = slot.wiring.effects
        for entry in list(getattr(ledger, "stale", ())):
            row = {"kind": entry.kind, "title": entry.title, "pid": pids.get((entry.console_id, entry.kind, entry.title), 0)}
            rows = ledger._read_entries(entry.console_id)  # noqa: SLF001 - the ledger has no call that keeps a row's owner
            if row not in rows:
                ledger._write_entries(entry.console_id, [*rows, row])  # noqa: SLF001
            count += 1
    return count


async def _front(guard: Any) -> str:
    """Which guard answers on this runner's socket, for the words that say what to click or press."""
    return await anyio.to_thread.run_sync(guard_process.current_front, getattr(guard, "path", None))


async def start_hardware(
    selected: Sequence[Any],
    inputs: Mapping[str, str],
    *,
    console: str | None,
    take_over: bool,
    bind_wait_s: float,
    environ: Mapping[str, str],
    isatty: Callable[[int], bool],
    guard: Any,
    clock: Any,
    say: Callable[[str], None],
    on_root: Callable[[Path], None] | None = None,
) -> HardwareStart:
    """Steps 0 and 2-10 of the plan's section 2.3, in order. Raises ``HwRefusal``; anything raised after the build closes first.
    ``on_root`` gets the chosen console's runs folder as soon as it is known, before the lock and any guard call."""
    if "CLAUDECODE" in environ:
        raise HwRefusal(2, "claudecode", "this command is started by a person at a terminal, never from inside Claude Code")
    try:
        require_tty(0, 2, isatty=isatty)
    except NoTty as exc:
        raise HwRefusal(2, "tty", "hardware runs need a terminal on stdin and stderr; start it from a terminal yourself") from exc
    identity = runner_identity()
    fence = RecipeRunnerFence()
    from threeds_mcp.server.app import DirectNeutralSender, bare_neutral_for, direct_neutral  # noqa: PLC0415 - app pulls in the SDK
    from threeds_mcp.server.slots import build_slots  # noqa: PLC0415

    dead_pids = _dead_effect_pids()
    dispatcher = build_slots(guard, neutral_factory=lambda cid: direct_neutral if cid == ONE_CONSOLE_ID else DirectNeutralSender(),
                             neutral_for=bare_neutral_for, identity=identity, fence=fence)  # fmt: skip
    started = HardwareStart(dispatcher, None, "", guard, fence, identity, [], 0.0, Path(), (), 0)
    try:
        started.recovered_effects = _keep_recovered_effects(dispatcher, dead_pids)
        if started.recovered_effects:
            say(f"{started.recovered_effects} effect record(s) from a dead server were kept for the next start")
        await _admit(started, selected, inputs, console, take_over, bind_wait_s, guard, clock, say, on_root)
    except BaseException:
        await started.close()
        raise
    return started


async def _judge_power(slot: Any, console_id: str, guard: Any) -> None:
    """The gate's own check of a power off record: a console that is back loses it and the start goes on."""
    watch = slot.gate.power
    if watch is None:
        return
    with using_console(console_id):
        gone = await watch.gate_check()
        if gone is None:
            return
        if gone.cls is not ResultClass.UNKNOWN:
            raise HwRefusal(4, "pin", "that console was sent a power off and is not back; a person switches it on, then start again")
        await slot.gate.latch_from_task(console_id, Reason.LINK_UNSETTLED, gone.latch or gone.text, cls=POWER_CLASS)
        watch.latched()
    raise HwRefusal(3, "latch", f"a latch is set; {words.unlock(await _front(guard))}, then start again")


async def _admit(started: HardwareStart, selected: Sequence[Any], inputs: Mapping[str, str], console: str | None, take_over: bool,
                 bind_wait_s: float, guard: Any, clock: Any, say: Callable[[str], None],
                 on_root: Callable[[Path], None] | None = None) -> None:
    """Steps 3-10: fills ``started`` in place and raises ``HwRefusal`` on the first problem."""
    slot = _slot_for(started.dispatcher, console)
    console_id = slot.console_id
    if slot.wiring.console.calibration.inert:
        raise HwRefusal(4, "console", "that console is not set up (no address or key); run 3ds-mcp doctor")
    if on_root is not None:
        on_root(console_state_dir(console_id) / "runs")
    holder = slot.gate.lock.acquire()
    if holder is not None:
        raise HwRefusal(4, "lock", f"the console is held by {_who(holder.pid)}: n3ds_release in that session, or wait for its idle release")
    if slot.gate.pin() is not None:
        slot.gate.lock.release()
        raise HwRefusal(4, "pin", "the console is pinned (an open group, a release or wireless-off in force); end that first")
    runs_root = console_state_dir(console_id) / "runs"
    other = _open_run_pid(runs_root)
    if other is not None:
        raise HwRefusal(4, "run_open", f"a run is open in pid {other}")
    status = await guard.status()
    need_protocol = 3 if getattr(guard, "needs_protocol_3", False) else GUARD_PROTOCOL
    if not status.reachable or status.protocol < need_protocol:
        raise HwRefusal(4, "guard", "the guard is not running or is too old; start the guard app, or the guard window (3ds-mcp guard)")
    if status.latch or slot.gate.status_latch(status) or read_latch(slot.gate.directory):
        how = words.unlock(await _front(guard))
        raise HwRefusal(3, "latch", f"a latch is set; {how}, then start again")
    if module_update_latch(slot.gate.directory):  # its reason may name a file, so it is not printed
        raise HwRefusal(3, "latch", "a module update is open or its record cannot be read; run `3ds-mcp rosalina update --settle`, "
                                    "then start again")
    await _judge_power(slot, console_id, guard)
    text = lease.takeover_refusal(status, take_over)
    if text is not None:
        raise HwRefusal(4, "lease_other", text)
    with using_console(console_id):
        from threeds_mcp.server.app import accept_calibration  # noqa: PLC0415

        wiring_console = slot.wiring.console
        if wiring_console.calibration.inert or not await accept_calibration(wiring_console, console_id):
            raise HwRefusal(4, "calibration", "the calibration is not accepted; run 3ds-mcp accept-calibration")
        slot.registry.set_calibration(wiring_console.calibration)
        from threeds_mcp.recipes.session import RecipeServices  # noqa: PLC0415
        from threeds_mcp.recipes.tools import plan_of  # noqa: PLC0415
        from threeds_mcp.runcli.select import own_inputs  # noqa: PLC0415

        services = RecipeServices.from_wiring(slot.wiring, slot.gate, slot.registry)
        plans = []
        for chosen, own in zip(selected, own_inputs(selected, inputs), strict=True):
            try:
                plan = plan_of(services, chosen.loaded, own)
            except Refused as exc:
                raise HwRefusal(2, "plan", f"a recipe cannot be planned: {exc.reason.value}") from exc
            if STIMULUS_TOOLS & set(plan.tools_called):
                raise HwRefusal(2, "plan", f"{chosen.label}: a picture or sound step needs a person's yes (n3ds_sitting_consent), which "
                                           "this runner never gives; run this recipe with n3ds_recipe_start in a session, or leave "
                                           "it out of the batch")
            plans.append(plan)
        need_s = lease.batch_need_s(plans)
        if lease.over_cap(need_s):
            raise HwRefusal(4, "lease_cap", f"split the batch: one grant covers at most {lease.LEASE_MAX_MINUTES} min")
        if slot.wiring.routes is not None:
            try:
                await anyio.to_thread.run_sync(slot.wiring.routes.refresh)
            except Exception:  # noqa: BLE001 - detection is a convenience, as at serve start
                say("route: not detected")
    started.slot, started.console_id, started.runs_root = slot, console_id, runs_root
    started.plans, started.need_s = plans, need_s
    started.manifest_names = tuple(dict.fromkeys(p.manifest_name for p in plans))
    identity = started.identity
    await guard.hello(pid=identity.pid, name=identity.name, code=identity.code)
    minutes = max(1, int(-(-need_s // 60)))
    front = await _front(guard)
    ask = words.give_time(front, minutes, RUNNER_NAME)
    say(f"bind code {identity.code}: {ask}")
    if take_over and not status.bound and (status.lease_s or 0) > 0:
        say("the other client's lease will end when this runner binds")
    waited = await lease.wait_bound(guard, need_s, bind_wait_s, clock, say, words.give_time(front, minutes))
    if waited.ok:
        return
    if waited.why == "latched":
        raise HwRefusal(3, "latch", f"a latch was set while waiting; {words.unlock(front)}, then start again")
    if waited.why == "unreachable":
        raise HwRefusal(4, "guard", "the guard stopped answering while waiting")
    last = waited.status
    if last is not None and last.bound:
        have = int((last.lease_s or 0) // 60)
        raise HwRefusal(4, "lease_short", f"lease short: {have} min granted, {minutes} min needed")
    nobody = "nobody clicked in time" if front == words.APP else "nobody pressed g in time"
    raise HwRefusal(4, "bind", f"{nobody}; start again and {words.give_time(front, minutes)}")
