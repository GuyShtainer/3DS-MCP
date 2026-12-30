"""Assembly and ``3ds-mcp serve``: the real console (``wiring.build_wiring``), the calibration acceptance,
the gate, the registry and the stdio loop.

stdout belongs to the protocol: logging goes to stderr only, and the SDK's stdio transport
diverts fd 1 to stderr while serving so a stray ``print`` cannot corrupt a frame.
"""

from __future__ import annotations

import logging
import os
import secrets
import string
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import ONE_CONSOLE_ID, console_state_dir, ir_port, resolve_host, state_dir
from threeds_mcp.explore.tools import ExploreServices, build_explore_tools
from threeds_mcp.netfix.api import NetStop
from threeds_mcp.recipes.session import RecipeServices
from threeds_mcp.recipes.tools import build_recipe_tools
from threeds_mcp.recipes.sheettool import build_sheet_tool
from threeds_mcp.recipes.soak import build_soak_tools
from threeds_mcp.run.diff import build_diff_tools
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.server.presence import Presence
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.calaccept import is_accepted, not_accepted_reason
from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S
from threeds_mcp.server import switches
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import Gate, ServerIdentity, chat_running, held_consoles, keeper_now, note_seat
from threeds_mcp.server.groupslots import group_spec
from threeds_mcp.server.together import together_spec
from threeds_mcp.server.latchfiles import POWER_CLASS
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.linkwatch import LinkWatch
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.spec import ToolSpec
from threeds_mcp.server.tools import StatusExtras, build_small_tools
from threeds_mcp.server.wiring import Wiring, build_wiring
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended import seats

LOG = logging.getLogger("threeds_mcp.server")
VIEW_MARK_S = 1.0
TURN_IDLE_S = 120.0  # a chat that another waits for gives its console up after this long without a call
IDLE_CHECK_S = 60.0
EXIT_DISARM_EACH_S = 10.0  # one console's DISARM at the server's exit
EXIT_DISARM_TOTAL_S = 20.0  # all consoles together


class DirectNeutralSender:
    """Neutral straight to the console over UDP (``cli.send_neutral``), off the event loop.

    ``build_wiring`` calls ``bind(host)`` with the console host it resolved once at server start, the same
    value GDB, vFile and FTP use (SR-6). Unbound (only a bare call outside a built server), it falls back to
    reading ``console.toml``."""

    def __init__(self) -> None:
        self._host: str | None = None

    def bind(self, host: str) -> None:
        """Pin the console host this sender targets."""
        self._host = host

    async def __call__(self) -> int:
        from threeds_mcp.cli import send_neutral  # late: cli imports this package for `serve`

        host = self._host if self._host is not None else resolve_host(None)
        port = ir_port(host)
        return await anyio.to_thread.run_sync(send_neutral, host, port)


direct_neutral = DirectNeutralSender()


def default_console(guard: AsyncGuard | None = None) -> Console:
    """The real console (every lane wired; see ``wiring.build_wiring``)."""
    return build_wiring(guard, neutral=direct_neutral).console


def new_identity() -> ServerIdentity:
    """This process, with a fresh 4-letter bind code (``n3ds_status`` prints it too)."""
    code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
    return ServerIdentity(os.getpid(), "3ds-mcp serve", code)


async def accept_calibration(console: Console, console_id: str = ONE_CONSOLE_ID) -> bool:
    """True when the calibration may be used: it changes nothing from the defaults, or a human accepted its
    digest in the guard window (``python -m threeds_mcp accept-calibration``; PLAN 2.1, R2-m6). Never waits."""
    return is_accepted(console.calibration, console_state_dir(console_id))


def assemble(
    console: Console,
    *,
    identity: ServerIdentity | None = None,
    extra_specs: Sequence[ToolSpec] = (),
    directory: Path | None = None,
    status_extras: StatusExtras | None = None,
    presence: Callable[[], Awaitable[Presence]] | None = None,
    link: LinkWatch | None = None,
    overrides_left: Callable[[], list[str]] | None = None,
    effects_left: Callable[[], list[str]] | None = None,
    console_id: str = ONE_CONSOLE_ID,
    net_stop: Callable[[str], NetStop | None] | None = None,
) -> tuple[Registry, Gate]:
    """Wire a gate, a registry, the small tools and the run tools around ``console``. Lanes pass ``extra_specs``."""
    ident = identity or new_identity()
    registry: Registry
    def group_hint(name: str) -> str | None:
        """Gate step 1: a tool the group hides says how to see it (``Registry.tools_status()["hint"]``)."""
        return registry.tools_status().get("hint") if name in registry.hidden_by_group() else None

    gate = Gate(console, registered=lambda: registry.names(), identity=ident, directory=directory, link=link,
                not_registered_hint=group_hint, console_id=console_id)  # fmt: skip
    registry = Registry(gate, console.calibration)
    registry.add(*build_small_tools(console, gate, ident, registry.names, status_extras, registry.tools_status, presence))
    registry.add(*build_run_tools(console, gate.latch_reason, overrides_left=overrides_left,
                                  effects_left=effects_left, status_latch=gate.status_latch, net_stop=net_stop))
    registry.add(*build_diff_tools(lambda: getattr(console.run, "runs_root", None) or (directory or state_dir()) / "runs",
                                   lambda: console.calibration.param("shot_noise")))
    registry.add(*build_soak_tools(lambda: getattr(console.run, "runs_root", None) or (directory or state_dir()) / "runs"))
    registry.add(group_spec())  # MC-3: n3ds_group; the dispatcher runs it (its hook), a registry with none refuses
    registry.add(together_spec())  # mc-together: run by the dispatcher, as above
    registry.add(*extra_specs)
    return registry, gate


async def catch_idle_tick(gate: Gate, wiring: Wiring, now: float | None = None) -> bool:
    """R1.6: end a RUNNING catch idle for ``LOCK_IDLE_RELEASE_S`` with a checked detach. Skipped while a tool holds the gate's
    mutex; a stopped session never ends here. True when a session ended."""
    client = wiring.client
    session = client.catch_session if client is not None else None
    if session is None or session.ended is not None:
        return False
    async with gate.idle_catch_guard() as free:
        if not free:
            return False
        return await session.idle_check(time.monotonic() if now is None else now, LOCK_IDLE_RELEASE_S)


async def idle_release_tick(gate: Gate) -> None:
    """Free a latched console's lock that a job or a catch kept (it has ended since), then let the machine lock go after
    ``LOCK_IDLE_RELEASE_S`` without a console tool (``Gate.let_go``). It never raises."""
    try:
        gate._free_if_latched()  # noqa: SLF001 - before the pin is looked at: a pinned latched console is freed too
        if await _chats_tick(gate):
            return
        if gate.pin() is None and gate.lock.idle_due(gate.busy):  # S4, R2-N8: a pinned console keeps its lock
            released = await gate.let_go()
            if released.cls is ResultClass.OK:
                LOG.warning("machine lock released after %.0f min idle", LOCK_IDLE_RELEASE_S / 60)
    except Exception:  # noqa: BLE001 - one bad tick never stops the releaser
        LOG.exception("idle release failed")


def _nothing_open(gate: Gate) -> bool:
    return not (gate.busy or gate.still_runs() or gate.recipe_probe() or gate.pin() is not None
                or gate.console.run.current() is not None or gate.latch_reason() is not None)


async def _turn_due(gate: Gate) -> bool:
    """Under a keeper: another chat waits for this console, can have a place, and this chat had no call for ``TURN_IDLE_S``
    and has nothing open on it (TOGGLES-PLAN 5)."""
    mark = seats.next_waiting(gate.console_id)
    if mark is None or mark["chat"] == seats.chat_id() or gate.lock.idle_for() < TURN_IDLE_S or not _nothing_open(gate):
        return False
    limit, seated = pos.load().chats, seats.seats()
    if limit and len(seated) >= limit and all(seat["chat"] != mark["chat"] for seat in seated):
        return False
    return await keeper_now(gate.console.guard)


async def _chats_tick(gate: Gate) -> bool:
    """The 60 s look for the chats: an ended chat lets go at once, a chat whose console another waits for after
    ``TURN_IDLE_S``, and a chat with no console and no call for ``LOCK_IDLE_RELEASE_S`` gives up its place. True when
    this tick has dealt with the lock."""
    gone = switches.ended()
    due = gate.lock.held and (not gate.busy and gate.pin() is None if gone else await _turn_due(gate))
    if due:
        released = await gate.let_go()
        if released.cls is ResultClass.OK:
            LOG.warning("machine lock released: %s", "Guy ended this chat" if gone else "another chat's turn")
    running = chat_running()
    note_seat(running)
    mine = next((seat for seat in seats.seats() if seat["chat"] == seats.chat_id()), None)
    idle = mine is not None and time.time() - mine["last"] >= LOCK_IDLE_RELEASE_S  # no console call for that long
    if not held_consoles() and not running and not gate.busy and (gone or idle):
        seats.leave()
    return due


async def _view_marker(gate: Gate) -> None:
    """Tell the screens window's live view when a job or this server's stream ended between two calls."""
    while True:
        await anyio.sleep(VIEW_MARK_S)
        try:
            gate.refresh_view()
        except OSError:  # the lock file could not be written: the view stays aside until the next call
            LOG.warning("the live view's mark could not be written")


async def _idle_releaser(gate: Gate, wiring: Wiring | None = None) -> None:
    while True:
        await anyio.sleep(IDLE_CHECK_S)
        if wiring is not None:
            try:
                await catch_idle_tick(gate, wiring)
            except Exception:  # noqa: BLE001 - the idle end never stops the releaser
                LOG.exception("catch idle end failed")
        await idle_release_tick(gate)


def assemble_wiring(wiring: Wiring, *, identity: ServerIdentity | None = None) -> tuple[Registry, Gate]:
    """``assemble`` around a built ``Wiring``: its lane specs, status sections and link watch. A console other than ``n1`` keeps its
    latch files, ledger and machine lock in its own folder (``<state>/consoles/<id>/``)."""
    folder = None if wiring.console_id == ONE_CONSOLE_ID else console_state_dir(wiring.console_id)
    registry, gate = assemble(wiring.console, identity=identity, extra_specs=wiring.specs, directory=folder,
                              status_extras=wiring.status_extras, presence=wiring.presence, link=wiring.link, overrides_left=wiring.overrides_left,
                              effects_left=wiring.effects_left, console_id=wiring.console_id, net_stop=wiring.net_stop)  # fmt: skip
    wiring.bind_gate(gate)
    gate.recipe_probe = registry.recipe_open
    gate.bind_validator(registry.validate_args)  # S5: recipe steps are checked against the tool specs; unbound, every step is refused
    gate.bind_health_picture(registry.spec("n3ds_screenshot"))
    if wiring.emu_binding is not None:
        wiring.emu_binding.bind(lambda: RecipeServices.from_wiring(wiring, gate, registry))  # K13-BIND: the emulator tool's resolve and hardware seams
    registry.add(*build_recipe_tools(lambda: RecipeServices.from_wiring(wiring, gate, registry), open_probe=registry.set_recipe_probe))  # K7-3: needs the registry, so after assemble
    registry.add(*build_sheet_tool(lambda: RecipeServices.from_wiring(wiring, gate, registry), wiring.console))  # AT6
    registry.add(*build_explore_tools(lambda: ExploreServices.from_wiring(wiring, gate, registry)))  # B2: after the recipe tools
    return registry, gate


def bare_neutral_for(console_id: str) -> DirectNeutralSender:
    """A direct neutral sender for a configured console that has no slot (disabled): built from its config, nothing else."""
    sender = DirectNeutralSender()
    sender.bind(resolve_host(None, console_id))
    return sender


async def _prepare_slot(slot: Any) -> None:
    """One slot's start: the calibration (inert or accepted) and the route detection, run for that console."""
    wiring = slot.wiring
    console = wiring.console
    if console.calibration.inert:
        LOG.warning("server inert (%s): %s", slot.console_id, console.calibration.reason)
    elif not await accept_calibration(console, slot.console_id):
        LOG.warning("calibration not accepted (%s); staying inert", slot.console_id)
        console.calibration = console.calibration.as_inert(not_accepted_reason(console.calibration))
    slot.registry.set_calibration(console.calibration)
    if wiring.routes is not None and not console.calibration.inert:
        try:  # PLAN 9.2: look for the fork at server start (later: at the start of the next routed call, before its budget is read; never inside a settle window or a reply wait); the answer is cached
            await anyio.to_thread.run_sync(wiring.routes.refresh)
        except Exception:  # noqa: BLE001 - detection is a convenience: a failure leaves "not detected yet" (stock)
            LOG.exception("route detection failed")


async def _disarm_at_exit(guard: AsyncGuard, slot: Any, budget_s: float) -> None:
    """With nobody at the window, stop what the link armed on a console this server holds the lock of. At a latch nothing is
    sent: what stands there is evidence, and an app may be standing still. The guard is asked who is there now, and the time
    that takes counts against ``budget_s``."""

    def ours() -> bool:
        return slot.gate.lock.held and slot.gate.latch_reason() is None

    if not ours():
        return
    if budget_s > 0:
        asked = time.monotonic()
        if not await keeper_now(guard) or not ours():  # ``ours`` again: the idle tick may have let go meanwhile
            return
        budget_s -= time.monotonic() - asked
    if budget_s <= 0:
        LOG.warning("console %s: exit DISARM skipped, the time for it is used up", slot.console_id)
        return
    did = await anyio.to_thread.run_sync(slot.wiring.shutdown_disarm, budget_s)
    if did is not None:
        LOG.warning("console %s: %s", slot.console_id, did)


async def _serve_async() -> None:
    from threeds_mcp import consoles  # noqa: PLC0415 - consoles imports server.results; kept out of the import cycle at module load
    from threeds_mcp.config import using_console  # noqa: PLC0415
    from threeds_mcp.server.slots import build_slots  # noqa: PLC0415

    guard = AsyncGuard()
    audit = consoles.audit()  # MULTI-CONSOLE 2.1: two ids on one host or one key get no slot until a human fixes the files
    for problem in audit.problems:
        LOG.warning("console set: %s", problem.text)
    for record in consoles.stray_latches():
        LOG.warning("console %s has a latched record (%s): %s", record.console_id, record.name, record.reason)
    dispatcher = build_slots(guard, neutral_factory=lambda cid: direct_neutral if cid == ONE_CONSOLE_ID else DirectNeutralSender(),
                             neutral_for=bare_neutral_for, identity=new_identity(), audit=audit)  # fmt: skip
    dispatcher.rebuilding = True  # R2-N3: stop and neutral are served from here on; CONSOLE tools wait for the rebuild below
    for slot in dispatcher.slots.values():
        with using_console(slot.console_id):
            await _prepare_slot(slot)
    primary = dispatcher.primary
    registry, gate = primary.registry, primary.gate
    registry.check_groups()  # a built tool with no TOOL_GROUP entry stops the start (not inside build_mcp: tests add fakes)
    server = registry.build_mcp()
    ident = gate.identity
    for slot in dispatcher.slots.values():  # L5 (B3, R2-S3): a record a killed server left is judged once, before any console tool runs
        await judge_release_at_start(slot)
        await judge_power_at_start(slot)
    rebuild_groups(dispatcher.group_runs.session)  # L2, R2-S7: the open groups of a dead server are marked UNPROVEN before any call
    dispatcher.rebuilding = False
    async with anyio.create_task_group() as tasks:
        for slot in dispatcher.slots.values():
            with using_console(slot.console_id):
                slot.wiring.start_catch(tasks.start_soon)
                tasks.start_soon(_idle_releaser, slot.gate, slot.wiring)
                tasks.start_soon(_view_marker, slot.gate)
        try:
            await guard.hello(pid=ident.pid, name=ident.name, code=ident.code)
            await registry.serve_stdio(server)
        finally:
            with anyio.CancelScope(shield=True):
                for slot in dispatcher.slots.values():  # B5: a network fixture ends first, while the gates can still latch
                    with using_console(slot.console_id):
                        try:
                            stop = slot.wiring.net_stop("server exit")
                            if stop is not None:
                                await stop()
                        except Exception as exc:  # noqa: BLE001 - the exit must go on; only the type: a socket error can name the host
                            LOG.error("console %s: network fixture stop failed: %s", slot.console_id, type(exc).__name__)
                disarm_left_s = EXIT_DISARM_TOTAL_S
                for slot in dispatcher.slots.values():
                    with using_console(slot.console_id):
                        try:  # R1.10: the catch session first (stopped: latch; running: checked D), before the guard and the files close
                            await slot.wiring.shutdown_catch()
                        except Exception:  # noqa: BLE001 - the exit must go on
                            LOG.exception("catch shutdown failed")
                        try:  # a folder copy still writing when the server exits: cancel it, wait a few seconds, latch if a change is out
                            await anyio.to_thread.run_sync(slot.wiring.shutdown_jobs)
                        except Exception:  # noqa: BLE001 - the exit must go on; the log says what was missed
                            LOG.exception("folder copy shutdown failed")
                        started = time.monotonic()
                        try:  # while it is still ours: before the guard closes and the lock goes, so no other server starts in between
                            await _disarm_at_exit(guard, slot, min(EXIT_DISARM_EACH_S, disarm_left_s))
                        except Exception as exc:  # noqa: BLE001 - the exit must go on; only the type: a socket error can name the host
                            LOG.error("console %s: exit DISARM step failed: %s", slot.console_id, type(exc).__name__)
                        disarm_left_s -= time.monotonic() - started
                await guard.aclose()
            for slot in dispatcher.slots.values():
                slot.gate.lock.release()
                close = getattr(slot.wiring.console.files, "close", None)
                if close is not None:
                    close()  # drop the vFile connection
            seats.leave()  # this chat closes: its place is free
            tasks.cancel_scope.cancel()


def serve() -> int:
    """Run the MCP server on stdio until the client disconnects; returns the exit code."""
    level = logging.DEBUG if os.environ.get("THREEDS_MCP_LOG", "").lower() == "debug" else logging.WARNING
    logging.basicConfig(stream=sys.stderr, level=level, format="3ds-mcp: %(levelname)s %(message)s")
    anyio.run(_serve_async)
    return 0


async def judge_release_at_start(slot: Any) -> None:
    """Judge ``release-pending.json`` of one slot at server start: back (deleted), still away (REFUSED released stays), or UNKNOWN
    latched ("did not return after the release"). A slot without a watch (a test's) is skipped."""
    from threeds_mcp.config import using_console  # noqa: PLC0415

    watch = getattr(slot.wiring, "release", None)
    if watch is None or not watch.away():
        return

    async def latch(text: str) -> None:
        await slot.gate.latch_from_task(slot.console_id, Reason.LINK_UNSETTLED, text)

    with using_console(slot.console_id):
        await watch.judge(latch)


async def judge_power_at_start(slot: Any) -> None:
    """Judge a ``sending`` ``power-off.json`` a dead server left (POWER-OFF-PLAN 6): the console answers and the record goes, or it is
    latched ``power``. A slot without a watch (a test's) is skipped."""
    from threeds_mcp.config import using_console  # noqa: PLC0415

    watch = getattr(slot.wiring, "power", None)
    if watch is None:
        return

    async def latch(text: str) -> None:
        await slot.gate.latch_from_task(slot.console_id, Reason.LINK_UNSETTLED, text, cls=POWER_CLASS)

    with using_console(slot.console_id):
        await watch.judge_at_start(latch)


def rebuild_groups(session: str) -> list[str]:
    """Read every group file at start: one another session opened is marked ``unproven`` ("server restarted") and stays open (its pins and
    derived latch hold from the files); an unreadable one is logged. Returns the gids marked."""
    from threeds_mcp.server import groupfiles  # noqa: PLC0415

    _, bad = groupfiles.list_groups()
    for text in bad:
        LOG.warning("group file unreadable (%s): its members are not known; look at <state>/groups/", text)
    try:
        marked = groupfiles.mark_restarted(None, session)
    except OSError:
        LOG.exception("could not mark the open groups as restarted")
        return []
    for gid in marked:
        LOG.warning("group %s was open when the last server ended: marked UNPROVEN (server restarted)", gid)
    return marked
