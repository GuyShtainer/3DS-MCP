"""Fake guard: an async stand-in for the guard socket, implementing ``GuardFacade``.

Copied from ``probe_fakes.FakeGuard`` (``unreachable``, ``fail_next``, ``plays``, ``aborts``, the
status shape) and extended with what Phase 1 needs: protocol/binding/lease/latch, a play hook,
a mid-play loss, a hang (for cancellation) and a count of closed "sockets".
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

import anyio

from threeds_mcp.script import Step
from threeds_mcp.server.facade import ConfirmResult, GuardStatus, PlayOutcome

PlayHook = Callable[["FakeGuard", int], Awaitable[None]]


class FakeGuard:
    """Records everything sent to it; every behaviour is a plain attribute a test sets."""

    def __init__(self, *, protocol: int = 2, bound: bool = True, lease_s: float | None = 3600.0,
                 reachable: bool = True, mode: str = "window", policy: dict | None = None,
                 refused: dict[str, str] | None = None, parks: dict[str, dict] | None = None) -> None:  # fmt: skip
        self.mode = mode
        self.policy = policy
        self.refused = refused
        self.parks = parks
        self.protocol = protocol
        self.bound = bound
        self.lease_s = lease_s
        self.reachable = reachable          # probe_fakes: `unreachable` (inverted)
        self.latch_reason: str | None = None
        self.plays: list[list[Step]] = []   # probe_fakes: `plays`
        self.aborts = 0                     # probe_fakes: `aborts`
        self.person_stops = 0               # the e, n and q keys pressed in the guard window
        self.hellos: list[tuple[int, str, str]] = []
        self.hello_binds = True             # does a hello bind this client?
        self.hello_count = 0                # the accepted hellos, as AsyncGuard counts them (``hellos`` lists every try)
        self.latch_calls: list[str] = []
        self.pending: list[str] = []
        self.latch_ids: list[str] = []
        self.pending_ids: list[str] = []
        self.confirm_answer = True
        self.confirms: list[tuple[str, str]] = []
        self.fail_next = 0                  # probe_fakes: `fail_next`
        self.lose_next_play = False         # request sent, no reply: the guard "died"
        self.hang: anyio.Event | None = None  # play waits on it (cancellation tests)
        self.on_play: PlayHook | None = None  # runs inside play #n (e.g. to set the latch mid-macro)
        self.play_s = 0.0                   # real sleep inside play
        self.playing = False                # a play is in flight (the real guard answers 'busy')
        self.sockets_closed = 0             # one per play that ended, however it ended
        self.log: list[str] = []            # order of calls, for "no packet" assertions

    async def status(self) -> GuardStatus:
        self.log.append("status")
        if not self.reachable:
            return GuardStatus(reachable=False, error="guard unreachable")
        return GuardStatus(True, self.protocol, self.bound, self.lease_s, self.latch_reason, self.playing,
                           mode=self.mode, policy=self.policy, refused=self.refused, parks=self.parks,
                           person_stops=self.person_stops)  # fmt: skip

    async def hello(self, *, pid: int, name: str, code: str) -> bool:
        self.log.append("hello")
        self.hellos.append((pid, name, code))
        if not self.reachable:
            return False
        if self.hello_binds:
            self.bound = True
            self.hello_count += 1
        return self.hello_binds

    async def play(self, script: Sequence[Step]) -> PlayOutcome:
        if not self.reachable:
            return PlayOutcome(False, "guard unreachable", reached=False)
        # The real guard refuses these (guard.start_play; lane K adds bound and latch): no packet is sent.
        refusal = ""
        if self.mode != "unattended" and (not self.lease_s or self.lease_s <= 0):  # a keeper grants no minutes
            refusal = "no lease"
        elif not self.bound:
            refusal = "client not bound"
        elif self.latch_reason is not None:
            refusal = "latched"
        elif self.playing:
            refusal = "busy: a script is already playing"
        if refusal:
            self.log.append("play_refused")
            return PlayOutcome(False, refusal)
        self.log.append("play")
        self.plays.append(list(script))
        number = len(self.plays)
        self.playing = True
        try:
            if self.hang is not None:
                await self.hang.wait()
            if self.play_s:
                await anyio.sleep(self.play_s)
            if self.on_play is not None:
                await self.on_play(self, number)
            if self.lose_next_play:
                self.lose_next_play = False
                self.reachable = False
                return PlayOutcome(False, "guard gave no usable reply", lost=True)
            if self.fail_next:
                self.fail_next -= 1
                return PlayOutcome(False, "refused")
            return PlayOutcome(True, "", [0.0 for _ in script], 1_800_000_000.0, 1000.0)
        finally:
            self.playing = False
            self.sockets_closed += 1

    async def abort(self) -> bool:
        self.log.append("abort")
        self.aborts += 1
        return self.reachable

    async def confirm(self, question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
        self.log.append("confirm")
        self.confirms.append((question, tool))
        return ConfirmResult(self.confirm_answer, "" if self.confirm_answer else "no")

    async def latch(self, console_id: str, reason: str, *, cls: str = "other") -> bool:
        self.log.append("latch")
        self.latch_calls.append(reason)
        self.latch_ids.append(console_id)
        if not self.reachable:
            return False
        self.latch_reason = reason
        return True

    def latch_pending(self, console_id: str, reason: str, *, cls: str = "other") -> None:
        self.log.append("latch_pending")
        self.pending.append(reason)
        self.pending_ids.append(console_id)
