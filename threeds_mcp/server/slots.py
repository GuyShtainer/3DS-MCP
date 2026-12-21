"""Building the slots (MULTI-CONSOLE 2.2): ``build_slots`` turns the set audit into one ``ConsoleSlot`` per enabled console and a
``Dispatcher`` around them, with one shared ``HookFence`` and one ``AsyncGuard``.

``n1`` always has a slot unless the audit barred it or its ``console.toml`` says ``enabled = false`` (today's server runs a
console with no link key); a barred or disabled ``n1`` still gets a slot that is inert, so the Mac-only tools and the fence have
an owner and every console tool refuses. Every other id needs a host and a key (``consoles.enabled_ids``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from threeds_mcp import consoles
from threeds_mcp.config import ONE_CONSOLE_ID, state_dir, using_console
from threeds_mcp.fence.proof import HookFence
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher, NeutralFor
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.facade import DirectNeutral, FenceFacade
from threeds_mcp.server.wiring import build_wiring


def build_slots(
    guard: AsyncGuard,
    *,
    neutral_factory: Callable[[str], DirectNeutral],
    neutral_for: NeutralFor | None = None,
    identity: ServerIdentity | None = None,
    audit: consoles.Audit | None = None,
    configured: Sequence[str] | None = None,
    directory: Path | None = None,
    fence: FenceFacade | None = None,
) -> Dispatcher:
    """One slot per id the audit lets through, plus ``n1``'s when it is the only one or is barred (inert). The shared fence is on the
    root state folder unless ``fence`` is given (the stress runner's own, MC-3). ``neutral_factory`` makes each slot's own direct-neutral sender (each is bound to its own host)."""
    from threeds_mcp.server.app import assemble_wiring  # noqa: PLC0415 - app imports this module's caller

    audit = audit or consoles.audit()
    known = list(configured) if configured is not None else consoles.configured_ids()
    fence = fence or HookFence(directory or state_dir())
    if isinstance(guard, AsyncGuard):  # the hosts the slots use, kept only to turn into the guard's digests (B1); never printed
        guard.hosts = {cid: host for cid in audit.slots if (host := consoles.host_of(cid)) is not None}
        guard.expected_ids = tuple(audit.slots)
    ids = list(audit.slots)
    inert_reason: dict[str, str] = {}
    if ONE_CONSOLE_ID not in ids:
        barred = [p for p in audit.problems if ONE_CONSOLE_ID in p.ids]
        if barred:
            inert_reason[ONE_CONSOLE_ID] = barred[0].text
            ids.insert(0, ONE_CONSOLE_ID)
        elif ONE_CONSOLE_ID in known and not consoles.is_enabled(ONE_CONSOLE_ID) and consoles.host_of(ONE_CONSOLE_ID) is not None and _switched_off(ONE_CONSOLE_ID):
            inert_reason[ONE_CONSOLE_ID] = "n1 is switched off in its console.toml"
            ids.insert(0, ONE_CONSOLE_ID)
        else:  # no n1 files at all, or n1 without a link key: today's server (inert without a host, the old route without a key)
            ids.insert(0, ONE_CONSOLE_ID)
    slots: list[ConsoleSlot] = []
    dispatcher_ref: list[Dispatcher] = []
    for console_id in ids:
        with using_console(console_id):
            wiring = build_wiring(guard, neutral=neutral_factory(console_id), console_id=console_id, fence=fence,
                                  directory=directory if console_id == ONE_CONSOLE_ID else None,
                                  inert_reason=inert_reason.get(console_id))  # fmt: skip
            wiring.extras.append(lambda: dispatcher_ref[0].status_section() if dispatcher_ref else {})
            registry, gate = assemble_wiring(wiring, identity=identity)
        slots.append(ConsoleSlot(console_id, wiring, registry, gate))
    dispatcher = Dispatcher(slots, configured=known, neutral_for=neutral_for, problems=[p.text for p in audit.problems])
    dispatcher_ref.append(dispatcher)
    slots[0].registry.bind_dispatcher(dispatcher)  # the primary's registry is the one served; the others are run by name (``Registry.invoke``)
    return dispatcher


def _switched_off(console_id: str) -> bool:
    """True when ``console_id``'s ``console.toml`` says ``enabled = false``."""
    try:
        data = consoles._toml_data(console_id)  # noqa: SLF001 - the same file the audit reads
    except Exception:  # noqa: BLE001 - an unreadable file is the audit's problem, not a reason to switch off
        return False
    return data is not None and data.get("enabled") is False
