"""``ProfileStub``: the gdb fake scripted for the sampling profiler (B3 plan section 8, lane F).

Each bare ``\\x03`` the client sends is one sample's halt. The stub answers it with the next scripted stop reply
(cycling in order), or with a fault at sample ``fault_at`` or an exit (``W00``) at sample ``exit_at``. Samples count
from 0. ``hold_c_at`` holds the ``c`` that follows sample k until the test sets ``hold_c``. Reads (``m``, ``g``, ``Hg``)
and the ``\\x03`` answers can be slow (real ``anyio.sleep``, so a test keeps the delays small and reads ``anyio.current_time``).
``trace`` is the order of everything received and sent on the wire.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import anyio
import anyio.abc

from tests.fakes.gdb import FakeRspStub

_PACKET_RE = re.compile(rb"\$([^#]*)#[0-9a-fA-F]{2}|\x03")
_HEAD_CHARS = 80


@dataclass(frozen=True)
class ScriptedStop:
    """One scripted halt: the stop thread's id (``"p2a.2b"`` style), its pc, sp, lr and fp (r11), and the stop signal."""

    thread: str
    pc: int
    sp: int = 0x200000
    lr: int = 0
    fp: int = 0
    cpsr: int = 0x60000010
    signal: int = 0x02

    def reply(self) -> bytes:
        """The stop reply in Luma's shape (debug.c:335-359): byte-swapped words, r0-r12 then sp, lr, pc, cpsr."""
        word = lambda value: value.to_bytes(4, "little").hex()  # noqa: E731
        regs = "".join(f"{i:x}:{word(self.fp if i == 0xB else 0)};" for i in range(13))
        regs += f"d:{word(self.sp)};e:{word(self.lr)};f:{word(self.pc)};19:{word(self.cpsr)};"
        return f"T{self.signal:02x}thread:{self.thread};core:0;{regs}".encode()

    def g_reply(self) -> bytes:
        """The same registers as a ``g`` answer (r0-r12, sp, lr, pc, cpsr as little-endian words)."""
        word = lambda value: value.to_bytes(4, "little").hex().encode()  # noqa: E731
        return b"".join(word(self.fp if i == 0xB else 0) for i in range(13)) + word(self.sp) + word(self.lr) + word(self.pc) + word(self.cpsr)


class _Tap:
    """A byte stream that logs every packet that crosses it into ``stub.trace`` and forwards everything else untouched."""

    def __init__(self, inner: anyio.abc.ByteStream, stub: ProfileStub) -> None:
        self._inner = inner
        self._stub = stub

    async def receive(self, max_bytes: int = 65536) -> bytes:
        data = await self._inner.receive(max_bytes)
        for match in _PACKET_RE.finditer(data):
            head = match.group(1) if match.group(1) is not None else b"\x03"
            self._stub.trace.append(("recv", head.decode(errors="replace")[:_HEAD_CHARS]))
        return data

    async def send(self, item: bytes) -> None:
        for match in _PACKET_RE.finditer(item):
            if match.group(1) is not None:
                self._stub.trace.append(("send", match.group(1).decode(errors="replace")[:_HEAD_CHARS]))
        await self._inner.send(item)

    async def aclose(self) -> None:
        await self._inner.aclose()

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


class ProfileStub(FakeRspStub):
    """A halt-all profiler's console: a scripted break reply per ``\\x03`` and a wire trace. Everything else is ``FakeRspStub``."""

    def __init__(self, **kwargs: object) -> None:
        self.script: list[ScriptedStop] = []  # one per \x03, cycled in order
        self.fault_at: int | None = None  # sample k answers a fault (SIGSEGV) in place of the scripted stop
        self.fault_stop: ScriptedStop | None = None  # the fault's registers (default: the scripted stop's thread at pc 0x100010)
        self.exit_at: int | None = None  # sample k answers W00: the app has ended
        self.hold_c_at: int | None = None  # the ``c`` after sample k is held until ``hold_c`` is set
        self.reply_delays: list[float] = []  # seconds before the \x03 answer, per sample, cycled (empty: none)
        self.read_delay_s = 0.0  # seconds before each m, g and Hg answer
        self.trace: list[tuple[str, str]] = []  # ("recv" | "send", packet head, cut at 80 characters), in wire order
        self.slept: list[float] = []  # every delay the stub asked its ``sleep`` for
        self._base_interrupt_reply: bytes | None = None
        super().__init__(**kwargs)  # type: ignore[arg-type]

    # ---- scripting -------------------------------------------------------------------------------
    def set_script(self, *stops: ScriptedStop) -> None:
        """The break replies, one per ``\\x03``, cycled in order. Each stop thread also answers ``g`` after ``Hg<its id>``."""
        self.script = list(stops)
        for stop in stops:
            self.thread_regs[stop.thread] = stop.g_reply()
        ids = list(dict.fromkeys(stop.thread for stop in stops))
        if ids:
            self.thread_ids = ids

    def set_stack(self, sp: int, data: bytes) -> None:
        """The bytes a stack read at ``sp`` finds (a stack image per thread: give each thread its own sp)."""
        self.memory[sp] = data

    @property
    def samples_halted(self) -> int:
        """How many ``\\x03`` the stub has answered or is answering."""
        return self.count("interrupt")

    def sample_replies(self) -> list[bytes]:
        """The ``send`` heads that answered a ``\\x03``, in order (trace order: a send right after a recv of ``\\x03``)."""
        out: list[bytes] = []
        for index, (way, head) in enumerate(self.trace):
            if way == "recv" and head == "\x03":
                nxt = next((h for w, h in self.trace[index + 1 :] if w == "send"), "")
                out.append(nxt.encode())
        return out

    # ---- the interrupt answer, read by the base ``\\x03`` branch --------------------------------
    @property
    def interrupt_reply(self) -> bytes | None:  # type: ignore[override]
        """The reply to the ``\\x03`` being served (the base logs its ``interrupt`` event first, so that is sample ``count - 1``)."""
        index = self.count("interrupt") - 1
        if index < 0:
            return self._base_interrupt_reply
        if self.exit_at == index:
            self.event("exit")
            return b"W00"
        if self.fault_at == index:
            self.event("fault")
            base = self.script[index % len(self.script)] if self.script else ScriptedStop("p1.1", 0x100010)
            fault = self.fault_stop or ScriptedStop(base.thread, 0x100010, base.sp)
            return ScriptedStop(fault.thread, fault.pc, fault.sp, fault.lr, fault.fp, fault.cpsr, 0x0B).reply()
        if self.script:
            return self.script[index % len(self.script)].reply()
        return self._base_interrupt_reply

    @interrupt_reply.setter
    def interrupt_reply(self, value: bytes | None) -> None:
        self._base_interrupt_reply = value

    @property
    def interrupt_delay_s(self) -> float:  # type: ignore[override]
        index = self.count("interrupt") - 1
        if index < 0 or not self.reply_delays:
            return self._base_delay
        return self.reply_delays[index % len(self.reply_delays)]

    @interrupt_delay_s.setter
    def interrupt_delay_s(self, value: float) -> None:
        self._base_delay = value

    # ---- hooks into the base ---------------------------------------------------------------------
    async def _handle(self, stream: anyio.abc.ByteStream) -> None:
        await super()._handle(_Tap(stream, self))  # type: ignore[arg-type]

    async def _answer(self, stream: anyio.abc.ByteStream, payload: bytes, held):  # noqa: ANN001
        if self.read_delay_s and (payload[:1] in (b"m", b"g") or payload.startswith(b"Hg")):
            self.slept.append(self.read_delay_s)
            await anyio.sleep(self.read_delay_s)
        if payload == b"c" and self.hold_c is None and self.hold_c_at is not None and self.count("interrupt") - 1 == self.hold_c_at:
            self.hold_c = anyio.Event()
            self.event("c_held")
        return await super()._answer(stream, payload, held)
