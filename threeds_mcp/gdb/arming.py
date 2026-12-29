"""One owner of the link's debugger arming for every launch (KIT-PLAN R1.11).

``armed_by_link`` used to be a local set of ``build_gdb_tools``. It lives here now, built once in the wiring and handed to every
place that starts or ends a debugged app: ``n3ds_launch``, ``n3ds_kill``, ``n3ds_catch_attach``, ``n3ds_catch_end`` and, later, the
kit app client (K10), K4b's homebrew start, K11, K12 and the recipe runner (K7). No other module calls ``LinkHooks.arm`` or ``disarm``
(``tests/test_launch_arming.py::test_no_arm_call_outside_arming`` greps the package).

* ``launch`` / ``attach``: arm the debugger through the link when it is off, record the arm, then call the client.
* ``owe_disarm``: send the one DISARM the arm owes (one per arm; a second call is a no-op).
* ``mark_owed`` (N4): a lost session only MARKS the DISARM owed; it never sends it, because the console may sit at Luma's crash screen.
* ``bits`` / ``load_owed`` (R1.13): the owed arm survives a killed server in the catch record; the restarted server loads it here.

State changes run under one ``anyio.Lock``. ``mark_owed`` is synchronous (the session calls it from ``_mark_lost`` before any await) and
only touches two sets, which no other task can interleave with inside one synchronous call.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import anyio

from threeds_mcp.gdb.hostfence import is_host
from threeds_mcp.testapp import TEST_APP_NAME

if TYPE_CHECKING:
    from threeds_mcp.gdb.client import AppStart, GdbClient
    from threeds_mcp.gdb.tools import LinkHooks
    from threeds_mcp.server.facade import Manifest, ProcessInfo
    from threeds_mcp.server.gate import GateSession

APPLICATION_HIGH = 0x00040000  # a title id whose high word is this is an application (LF-4's launch route)
ARMED_BIT = 1  # the one bit the catch record keeps: "the link armed the debugger and owes a DISARM"


class LaunchArming:
    """See the module docstring. ``hooks`` is None for a server without the link: nothing is armed or disarmed then."""

    def __init__(self, client: GdbClient, hooks: LinkHooks | None = None) -> None:
        self._client = client
        self._hooks = hooks
        self._lock = anyio.Lock()
        self._armed: set[str] = set()  # manifest names whose debugger the LINK started (state 1)
        self._owed: set[str] = set()  # the subset a lost session marked (its DISARM was not sent)
        self._orphan = False  # a killed server's record said a DISARM was owed (load_owed)
        self.disarms_sent = 0

    # -- state ------------------------------------------------------------------------------------------------------------
    @property
    def hooks(self) -> LinkHooks | None:
        return self._hooks

    @property
    def armed(self) -> frozenset[str]:
        return frozenset(self._armed)

    @property
    def left_on(self) -> bool:
        """True while the link-armed debugger is left on with a DISARM owed (``n3ds_status`` says so)."""
        return bool(self._owed) or self._orphan

    def bits(self) -> int:
        """The bits the catch record stores (R1.13): ``ARMED_BIT`` while any arm of ours is outstanding."""
        return ARMED_BIT if self._armed or self._orphan else 0

    def load_owed(self, bits: int) -> None:
        """At start, from a stale catch record's bits: the first ``owe_disarm`` after the latch is cleared sends one DISARM."""
        if bits & ARMED_BIT:
            self._orphan = True

    def mark_owed(self, name: str) -> None:
        """A lost or idle-ended session: the DISARM is owed, never sent here (N4)."""
        try:
            name = self._client.resolve_target(name).name  # the session knows the process name; arms are kept by manifest name
        except Exception:  # noqa: BLE001 - a name no manifest knows: keep it as given
            pass
        if name in self._armed:
            self._owed.add(name)

    def describe(self) -> str | None:
        """The status line about a debugger the link left on, or None."""
        if not self.left_on:
            return None
        return "debugger left on by the link: n3ds_catch_end sends the DISARM"

    # -- the arm -----------------------------------------------------------------------------------------------------------
    async def _armed_call(self, session: GateSession, name: str, call: Callable[[], Awaitable[ProcessInfo]], *, arm: bool = True) -> ProcessInfo:
        """Arm when off, record it (before the call, so the catch record's bits already hold it), run ``call``. An error that proves
        the app did not start disarms again; an UNKNOWN keeps the arm owed (the app may be running)."""
        from threeds_mcp.server.results import Unknown  # noqa: PLC0415 - gdb/ imports server/results lazily here only

        started = False
        if self._hooks is not None and arm:
            started = await self._hooks.arm(session)
        elif self._hooks is not None and getattr(session, "debugger_started_by_link", False):
            started = True  # an uncaught launch arms nothing itself, but this call's check 7 did (LF-6a, review finding 6): the DISARM is owed
        if started:
            async with self._lock:
                self._armed.add(name)
        try:
            return await call()
        except Unknown:
            raise  # the app may be running: the kill or catch end still owes the DISARM
        except BaseException:
            if started and self._hooks is not None:
                async with self._lock:
                    self._armed.discard(name)
                    self._owed.discard(name)
                with anyio.CancelScope(shield=True):
                    await self._hooks.disarm(session)
            raise

    def link_route(self, manifest: Manifest) -> bool:
        """LF-4: True when the launch and the close of ``manifest`` go through the link's APP_LAUNCH / APP_CLOSE: both hooks are wired,
        the calibration flag ``link_launch_app`` is cleared (off until a passed S-LF ledger), and the manifest's title id is an application."""
        hooks = self._hooks
        if is_host(manifest):  # K4b: the homebrew host starts by vRun inside the run's fence, never by APP_LAUNCH
            return False
        if hooks is None or hooks.launch_app is None or hooks.close_app is None or not self._client.link_launch_enabled:
            return False
        try:
            return int(manifest.title_id, 16) >> 32 == APPLICATION_HIGH
        except (TypeError, ValueError):
            return False

    async def launch(self, session: GateSession, manifest: Manifest, *, catch: bool = False) -> ProcessInfo:
        """Arm if needed, then ``GdbClient.launch`` (R1.11's ``arming.launch``). On the link route: APP_LAUNCH, then (catch) BASE+3."""
        app = TEST_APP_NAME if manifest.process_name == TEST_APP_NAME else manifest.name
        if self.link_route(manifest):
            hooks = self._hooks
            assert hooks is not None and hooks.launch_app is not None  # noqa: S101 - link_route checked it
            title, launch_app = manifest.title_id.upper(), hooks.launch_app

            async def frame() -> AppStart:
                return await launch_app(session, title, catch)

            # the debugger is armed only for a catch (BASE+3 needs it); an uncaught launch never touches the debugger
            return await self._armed_call(
                session, manifest.name,
                lambda: self._client.launch_app(app, catch=catch, frame=frame, close_app=self.close_hook(session, manifest)),
                arm=catch,
            )  # fmt: skip
        return await self._armed_call(session, manifest.name, lambda: self._client.launch(app, catch=catch))

    async def launch_unwatched(self, session: GateSession, manifest: Manifest) -> int:
        """An uncaught open on the link route that touches no debugger (``GdbClient.launch_app_unwatched``)."""
        hooks = self._hooks
        assert hooks is not None and hooks.launch_app is not None  # noqa: S101 - the caller checked link_route
        title, launch_app = manifest.title_id.upper(), hooks.launch_app

        async def frame() -> AppStart:
            return await launch_app(session, title, False)

        app = TEST_APP_NAME if manifest.process_name == TEST_APP_NAME else manifest.name
        return await self._client.launch_app_unwatched(app, title=int(title, 16), frame=frame, running=session.running_title)

    def close_hook(self, session: GateSession, manifest: Manifest) -> Callable[[], Awaitable[None]]:
        """The close hook of ``manifest`` as a no-argument coroutine (the catch session and ``GdbClient.kill_app`` call it). With the real
        hooks it raises REFUSED close_from_home and sends nothing (LF-CLOSE); a hook that does close returns when the app is proven gone;
        Refused, Failed or Unknown propagate."""
        hooks = self._hooks
        assert hooks is not None and hooks.close_app is not None  # noqa: S101 - callers check link_route first
        close_app, title = hooks.close_app, manifest.title_id.upper()

        async def close() -> None:
            await close_app(session, title)

        return close

    @property
    def close_refusal(self) -> str:
        """LF-CLOSE: the text every close is refused with (its hooks' field); "" with no hooks or when closes are sent."""
        return self._hooks.close_refusal if self._hooks is not None else ""

    async def kill(self, session: GateSession, manifest: Manifest) -> bool:
        """LF-CLOSE: ``n3ds_kill`` on the link route sends nothing when closes are refused (``close_refusal``): it returns True only when a
        fresh process list shows the app gone (the human closed it from HOME), else raises REFUSED ``close_from_home``. With no refusal
        set (a fake hook) it is LF-4's close through APP_CLOSE, True when the process list proves it gone."""
        if self.close_refusal:
            return await self._client.confirm_closed(manifest.process_name, self.close_refusal)
        return await self._client.kill_app(manifest.process_name, self.close_hook(session, manifest))

    @property
    def hand_close_on(self) -> bool:
        """CLOSE-SWITCH part B: True when the hooks carry ``hand_close`` (``app_close = true`` in console.toml)."""
        return self._hooks is not None and self._hooks.hand_close is not None

    async def close_by_hand(self, session: GateSession, manifest: Manifest) -> str:
        """CLOSE-SWITCH part B: ``"already"``, ``"closed"`` or ``"listed"`` (see ``GdbClient.close_by_hand``). From the moment the order was
        accepted the call carries the effect mark, so a deadline, a cancel or an error before the fresh process list ends UNKNOWN and latches;
        the mark is cleared only after that list was read (not in a ``finally``)."""
        from threeds_mcp.server.results import Reason  # noqa: PLC0415 - gdb/ imports server/results lazily here only

        hooks = self._hooks
        assert hooks is not None and hooks.hand_close is not None  # noqa: S101 - callers check hand_close_on first
        hand_close, title = hooks.hand_close, manifest.title_id.upper()

        async def close() -> None:
            await hand_close(session, title)
            session.mark_effect_pending("APP_CLOSE was accepted; that the app is gone is not proven yet", Reason.LINK_UNSETTLED)

        how = await self._client.close_by_hand(manifest.process_name, self.close_refusal, close)
        session.clear_effect_pending()
        return how

    async def attach(self, session: GateSession, manifest: Manifest, before: frozenset[int]) -> ProcessInfo:
        """Arm if needed, then ``GdbClient.attach`` (R1.9): the debugger the attach needs is the link's."""
        return await self._armed_call(session, manifest.name, lambda: self._client.attach(manifest.name, before))

    # -- the disarm --------------------------------------------------------------------------------------------------------
    async def owe_disarm(self, session: GateSession, name: str) -> str | None:
        """Send the one DISARM the arm of ``name`` owes. None when none is owed (a second call, a hand-armed debugger, no link);
        else the note for the reply ('' when it went as planned). One DISARM per arm, whatever it answers."""
        async with self._lock:
            owed = name in self._armed
            if owed:
                self._armed.discard(name)
                self._owed.discard(name)
            elif self._orphan:
                owed = True  # a killed server's arm: the first end after the latch is cleared pays it
            if not owed or self._hooks is None:
                return None
            self._orphan = False
        self.disarms_sent += 1
        return await self._hooks.disarm(session)
