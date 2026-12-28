"""The async twin of ``guardclient``: the same JSON-lines ops over an anyio Unix stream.

``AsyncGuard`` implements ``facade.GuardFacade``. Cancelling a call closes its socket on the
way out (the guard aborts a play whose client disconnects); the gate then sends ``abort`` in
a shielded cleanup. ``hello``, ``confirm`` and ``latch`` are guard protocol 2 (lane K); a
protocol-1 guard answers "unknown op", which the client reports as a plain refusal (``False`` / "no").
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import console_state_dir, guard_socket_path
from threeds_mcp.guardclient import CONNECT_TIMEOUT_S, REPLY_SLACK_S
from threeds_mcp.hostdigest import digests_equal, host_digest
from threeds_mcp.script import SCRIPT_MAX_MS, Step, script_to_json
from threeds_mcp.server.facade import ConfirmResult, GuardStatus, PlayOutcome
from threeds_mcp.server.latchfiles import ONE_CONSOLE_ID, OTHER_CLASS, check_console_id, write_pending

STATUS_TIMEOUT_S = CONNECT_TIMEOUT_S * 3
HELLO_ERROR_CHARS = 300  # the most of a refused hello's text that is kept
MAX_REPLY_BYTES = 1 << 20
CONFIRM_EXCHANGE_S = 130.0  # a confirm without ``timeout_s``: the guard's default wait plus its slack (unchanged since lane K)
CONFIRM_EXCHANGE_MARGIN_S = 10.0  # PLAN 19 X7 v5: with ``timeout_s`` the exchange waits ``timeout_s`` + 10


class GuardUnreachable(OSError):
    """Nothing was connected: no packet and no request was sent."""


class GuardLost(OSError):
    """The request was sent but no usable reply came back."""


async def _read_line(stream: anyio.abc.ByteStream) -> bytes:
    buffer = b""
    while b"\n" not in buffer:
        buffer += await stream.receive(65536)  # EndOfStream when the guard closes
        if len(buffer) > MAX_REPLY_BYTES:
            raise ValueError("guard reply too large")
    return buffer.split(b"\n", 1)[0]


def _parse(line: bytes) -> dict[str, Any]:
    reply = json.loads(line)
    if not isinstance(reply, dict):
        raise ValueError("guard sent a non-object reply")
    return reply


def _finite_seconds(raw: object) -> float | None:
    """A finite number of seconds, else None (NaN, infinity, huge ints, bools and strings are no lease)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        value = float(raw)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _count(raw: object) -> int:
    """A whole number from a status reply; 0 for anything else (a guard that does not send it)."""
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _latch_of(reply: dict[str, Any], protocol: int) -> str | None:
    """Fail closed: only the literal JSON false/true is understood; anything else (absent, null, 1,
    "yes") reads as latched. A protocol-1 guard has no latch concept, so its status is not read this way
    (the gate refuses it as too old)."""
    flag = reply.get("latched")
    if flag is False:
        return None
    if flag is None and protocol < 2:
        return None
    reason = reply.get("latch_reason")
    if flag is True:
        return str(reason or "latched")
    return str(reason or "latched (the guard's latched field was not true/false)")


def _keeper_entries(raw_ids: object) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """``(refused, parks)`` of a keeper's per-console entries. An entry that cannot be read reads as refused, never as free; a
    park of None (the park file could not be read) is a value, and its console is refused."""
    refused: dict[str, str] = {}
    parks: dict[str, dict[str, Any]] = {}
    for key, entry in (raw_ids.items() if isinstance(raw_ids, dict) else ()):
        entry = entry if isinstance(entry, dict) else {}
        text, park = entry.get("refused"), entry.get("park")
        if isinstance(park, dict):
            parks[str(key)] = park
        if not isinstance(text, str):
            text = "policy_unreadable: the guard's entry for this console has no answer"
        elif not text and not isinstance(park, dict):
            text = "policy_unreadable: the guard could not say whether this console is parked"
        refused[str(key)] = text
    return refused, parks


class AsyncGuard:
    """Talks to the guard's socket; ``hello_stream`` is the one connection kept open after ``hello``."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._hello_stream: anyio.abc.ByteStream | None = None
        self._token: str | None = None  # the hello reply's token: sent with every play and confirm, never logged
        self.hosts: Mapping[str, str] = {}  # id -> host the server's slot uses; only ever turned into digests (B1), never printed
        self.expected_ids: tuple[str, ...] = ()  # the enabled ids this server serves; a protocol-2 guard fits only ("n1",)
        self._last_mode: str | None = None
        self._hello_count = 0
        self._guard_digests: dict[str, object] = {}  # what the guard's last status said per id; ``repr=False`` is on GuardStatus, not here: nothing prints this

    @property
    def target(self) -> str:
        """The socket path in use."""
        return str(self._path or guard_socket_path())

    async def _connect(self) -> anyio.abc.ByteStream:
        try:
            with anyio.fail_after(CONNECT_TIMEOUT_S):
                return await anyio.connect_unix(self.target)
        except (OSError, TimeoutError) as exc:
            raise GuardUnreachable(f"guard unreachable: {exc}") from exc

    async def _exchange(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        """One request line, one reply line. Raises GuardUnreachable (before sending) or GuardLost."""
        stream = await self._connect()
        async with stream:
            try:
                await stream.send(json.dumps(request).encode("utf-8") + b"\n")
                with anyio.fail_after(timeout):
                    return _parse(await _read_line(stream))
            except (OSError, ValueError, TimeoutError, anyio.EndOfStream, anyio.BrokenResourceError,
                    anyio.ClosedResourceError, RecursionError) as exc:  # fmt: skip
                raise GuardLost(f"guard gave no usable reply: {exc!r}") from exc

    def _add_token(self, request: dict[str, Any]) -> None:
        if self._token is not None:
            request["token"] = self._token

    async def status(self) -> GuardStatus:
        """Return the guard status; never raises (``reachable=False`` when it is gone)."""
        try:
            reply = await self._exchange({"op": "status"}, STATUS_TIMEOUT_S)
        except OSError as exc:
            return GuardStatus(reachable=False, error=str(exc))
        raw_protocol = reply.get("protocol")
        protocol = raw_protocol if isinstance(raw_protocol, int) and not isinstance(raw_protocol, bool) else 1
        latches: dict[str, str] | None = None
        raw_ids = reply.get("ids")
        if protocol >= 3 and isinstance(raw_ids, dict):
            self.listed_ids = frozenset(str(key) for key in raw_ids)
            self._guard_digests = {str(k): v.get("digest") for k, v in raw_ids.items() if isinstance(v, dict)}
            latches = {}
            for key, entry in raw_ids.items():
                flag = entry.get("latched") if isinstance(entry, dict) else None
                if flag is not False:  # fail closed: anything but the literal false reads as latched
                    latches[str(key)] = str((entry.get("latch_reason") if isinstance(entry, dict) else None) or "latched")
        elif protocol >= 3:
            self.listed_ids = frozenset()  # a protocol-3 status with no usable ids lists nothing: every console fails closed
            latches = {}
        else:  # below protocol 3 (a guard restarted as an older build): no per-id routing or digests may survive from an earlier status (n2-1)
            self.listed_ids = None
            self._guard_digests = {}
        mode = reply.get("mode", "window")
        mode = mode if isinstance(mode, str) else "unreadable"
        self._last_mode = mode
        refused: dict[str, str] | None = None
        parks: dict[str, dict[str, Any]] | None = None
        policy: dict[str, Any] | None = None
        if mode == "unattended":
            refused, parks = _keeper_entries(raw_ids if protocol >= 3 else None)
            raw_policy = reply.get("policy")
            policy = raw_policy if isinstance(raw_policy, dict) else None
        return GuardStatus(
            reachable=True,
            protocol=protocol,
            bound=reply.get("bound") is True,
            lease_s=_finite_seconds(reply.get("lease_s")),
            latch=_latch_of(reply, protocol),
            playing=reply.get("playing") is True,
            latches=latches,
            digests=dict(self._guard_digests) if self.listed_ids is not None else None,  # type: ignore[arg-type]
            mode=mode,
            policy=policy,
            refused=refused,
            parks=parks,
            person_stops=_count(reply.get("person_stops")),
        )

    @property
    def last_mode(self) -> str | None:
        """The mode of the last status the guard answered (``window``, ``unattended``, ...), or None when none has. No network."""
        return self._last_mode

    @property
    def hello_count(self) -> int:
        """The hellos the guard has accepted so far, 0 at first. A gate that sees another number knows a guard took this server
        anew since its last call. No network."""
        return self._hello_count

    @property
    def needs_protocol_3(self) -> bool:
        """True unless the one enabled console is ``n1``: a protocol-2 guard serves that alone (B1)."""
        return tuple(self.expected_ids) not in ((), (ONE_CONSOLE_ID,))

    def host_mismatch(self, console_id: str) -> str | None:
        """A refusal text when the guard's digest for ``console_id`` differs from the server's (B1); None when they agree or the guard is
        protocol 2 (one console, no digest). The digest itself is never in the text."""
        host = self.hosts.get(console_id)
        if self.listed_ids is None or host is None:  # a slot with no host cannot connect at all, so there is nothing to compare (n2-3)
            return None
        if not digests_equal(self._guard_digests.get(console_id), host_digest(console_id, host)):
            return f"the host of {console_id} differs between the server and the guard"
        return None

    async def play(self, script: Sequence[Step], console_id: str = ONE_CONSOLE_ID) -> PlayOutcome:
        """Play ``script`` (already validated) on ``console_id``. Distinguishes not-reached from lost."""
        request: dict[str, Any] = {"op": "play", "script": script_to_json(list(script))}
        if self.listed_ids is not None:  # protocol 3: the play names its console and carries that console's host digest (B1)
            request["id"] = console_id
            host = self.hosts.get(console_id)
            if host is not None:
                request["digest"] = host_digest(console_id, host)
        self._add_token(request)
        try:
            reply = await self._exchange(request, SCRIPT_MAX_MS / 1000 + REPLY_SLACK_S)
        except GuardUnreachable as exc:
            return PlayOutcome(False, str(exc), reached=False)
        except GuardLost as exc:
            return PlayOutcome(False, str(exc), lost=True)
        try:
            return PlayOutcome(
                ok=bool(reply.get("ok")),
                error=str(reply.get("error", "")),
                sent_ms=[float(v) for v in reply.get("sent_ms", [])],
                anchor_wall=float(reply.get("anchor_wall", 0.0)),
                anchor_mono=float(reply.get("anchor_mono", 0.0)),
                started=reply.get("started") is not False,  # only an exact false: an older guard sends no such key
            )
        except (TypeError, ValueError):
            return PlayOutcome(False, "guard sent an unusable reply", lost=True)

    async def abort(self, console_id: str | None = None) -> bool:
        """Send ``abort``; False when the guard is unreachable or did not acknowledge. With ``console_id`` only that console's play ends
        (R2-N1); with none every console's does, and only the stop fan-out asks that. Before the first status the guard's protocol is not
        known (``listed_ids`` is None), so the request carries no id and ends every console's play: that fails in the safe direction (n2-2)."""
        request: dict[str, Any] = {"op": "abort"}
        if console_id is not None and self.listed_ids is not None:
            request["id"] = console_id
        try:
            return (await self._exchange(request, STATUS_TIMEOUT_S)).get("ok") is True
        except OSError:
            return False

    async def hello(self, *, pid: int, name: str, code: str) -> bool:
        """Send ``hello`` and KEEP the connection open (closing it unbinds this server)."""
        await self.aclose()
        self.last_hello_error = None
        try:
            stream = await self._connect()
        except GuardUnreachable:
            return False
        try:
            hello: dict[str, Any] = {"op": "hello", "pid": pid, "name": name, "code": code}
            if self.hosts:
                hello["digests"] = {key: host_digest(key, value) for key, value in self.hosts.items()}
            await stream.send(json.dumps(hello).encode() + b"\n")
            with anyio.fail_after(STATUS_TIMEOUT_S):
                reply = _parse(await _read_line(stream))
        except (OSError, ValueError, TimeoutError, anyio.EndOfStream, anyio.BrokenResourceError,
                anyio.ClosedResourceError, RecursionError):  # fmt: skip
            await stream.aclose()
            return False
        token = reply.get("token")
        if reply.get("ok") is not True and reply.get("error"):
            self.last_hello_error = str(reply["error"])[:HELLO_ERROR_CHARS]
        if reply.get("ok") is not True or not isinstance(token, str) or not token:
            await stream.aclose()  # a hello without a token cannot be used for play or confirm
            return False
        self._hello_stream = stream
        self._token = token
        self._hello_count += 1
        return True

    async def confirm(self, question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
        """Ask the guard window a yes/no question; anything but an explicit yes is no.

        ``timeout_s`` (PLAN 19 X7 v5) is how long the human has; it goes to the guard (which caps it at its own ``CONFIRM_MAX_S``) and
        the exchange waits ``timeout_s`` + ``CONFIRM_EXCHANGE_MARGIN_S``. With none the request carries no ``timeout_s`` and the
        exchange keeps its fixed ``CONFIRM_EXCHANGE_S``. A value that is not a finite number of at least 0 is no question: a plain no."""
        try:
            request: dict[str, Any] = {"op": "confirm", "question": question, "tool": tool}
            bound = CONFIRM_EXCHANGE_S
            if timeout_s is not None:
                wait = _finite_seconds(timeout_s)
                if wait is None or wait < 0:
                    return ConfirmResult(False, "the confirm timeout is not a number of seconds")
                request["timeout_s"] = wait
                bound = wait + CONFIRM_EXCHANGE_MARGIN_S
            self._add_token(request)
            reply = await self._exchange(request, bound)
        except OSError as exc:
            return ConfirmResult(False, str(exc))
        if reply.get("ok") is True and reply.get("answer") is True:
            return ConfirmResult(True)
        return ConfirmResult(False, str(reply.get("error") or "no"))

    async def latch(self, console_id: str, reason: str, *, cls: str = OTHER_CLASS) -> bool:
        """Ask the guard to latch ``console_id``; True only when it also wrote ``latch.json`` (``persisted``).

        ``ok`` with ``persisted: false`` is False: the latch lives in the guard's memory only, so
        the caller must write ``latch-pending`` too (the gate does, on any False). ``cls`` is the latch class; only the
        protocol-3 op carries it, so a protocol-2 guard records ``other``.
        """
        check_console_id(console_id)
        if self.listed_ids is None:
            await self.status()  # learn the protocol: a protocol-3 guard lists its ids
        if self.listed_ids is None:  # a protocol-2 guard has one latch and serves n1 alone: n1's op is today's, any other id is not sent
            if console_id != ONE_CONSOLE_ID:
                return False  # the caller writes that console's own pending record (R2-S1)
            request: dict[str, Any] = {"op": "latch", "reason": reason}
        else:  # protocol 3: the op names the console; one with no id is refused by the guard (R2-S1)
            if console_id not in self.listed_ids:
                return False
            request = {"op": "latch", "id": console_id, "reason": reason, "class": cls}
        try:
            reply = await self._exchange(request, STATUS_TIMEOUT_S)
            return reply.get("ok") is True and reply.get("persisted") is True
        except OSError:
            return False

    def latch_pending(self, console_id: str, reason: str, *, cls: str = OTHER_CLASS) -> None:
        """Write the server-side ``latch-pending`` record of class ``cls`` for ``console_id``."""
        check_console_id(console_id)
        write_pending(reason, console_state_dir(console_id), console_id=console_id, cls=cls)

    last_hello_error: str | None = None  # why the guard refused the last hello; None after a success or with no answer

    listed_ids: frozenset[str] | None = None  # the ids a protocol-3 guard lists (status fills it); None: a protocol-2 guard, which serves ``n1`` alone

    def lists_console(self, console_id: str) -> bool:
        """True when the guard serves ``console_id``. A console it does not list fails closed (REFUSED ``GUARD_NO_CONSOLE``, nothing sent)."""
        check_console_id(console_id)
        return console_id in (self.listed_ids if self.listed_ids is not None else frozenset({"n1"}))

    async def aclose(self) -> None:
        """Close the hello connection (unbinds this server at the guard)."""
        stream, self._hello_stream = self._hello_stream, None
        self._token = None
        if stream is not None:
            await stream.aclose()
