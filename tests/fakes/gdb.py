"""Fake GDB stub: in-memory processes and memory, implementing ``GdbFacade``.

The process list and Luma version imitate probe_fakes.FakeStub's ``osdata`` answers
(``0MCPTEST`` pid 42, ``menu`` pid 11, ``Luma3DS v13.4``); memory is a dict instead of RSP.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import anyio.abc

from tests.fakes.luma_loop import LumaSocketThread
from threeds_mcp.gdb.rsp import escape, frame
from threeds_mcp.server.facade import LumaCheck, LumaInfo, ProcessInfo


class FakeGdb:
    """Set ``memory[(target, where)]`` to bytes; ``check_result`` to change what gate step 7 sees."""

    def __init__(self, now: float = 1000.0) -> None:
        self.process_list = [ProcessInfo(42, "0MCPTEST"), ProcessInfo(11, "menu")]
        self.memory: dict[tuple[str, str | int], bytes] = {}
        self.luma = LumaInfo("v13.4", True, now)
        self.check_result = LumaCheck(True, "v13.4", True)
        self.checks = 0
        self.reads: list[tuple[str, str | int, int]] = []
        self.unconfirmed_halt: str | None = None
        self.unconfirmed_halts = 0

    async def processes(self) -> list[ProcessInfo]:
        return list(self.process_list)

    async def read(self, target: str, where: str | int, length: int) -> bytes:
        self.reads.append((target, where, length))
        return self.memory.get((target, where), b"\0" * length)[:length]

    def last_luma(self) -> LumaInfo | None:
        return self.luma

    async def check(self) -> LumaCheck:
        self.checks += 1
        return self.check_result


# ---------------------------------------------------------------------------------------------------
# A socket-level fake of Luma's GDB stub (copied in shape from tests/probe/probe_fakes.FakeStub, async, no vFile)
# ---------------------------------------------------------------------------------------------------


@dataclass
class StubProcess:
    """One process in the stub's table."""

    pid: int
    name: str


FRAME_ADDRESS = 0x100000  # g_frame in the seeded test-app memory (BOOT_TEXT's newest block)


class FakeRspStub:
    """Answers qSupported, ``!``, osdata, vAttach, vRun, ``m``, ``c``, ``D``, ``k`` on a loopback port.

    ``memory`` maps a start address to bytes. ``stall_m`` makes ``m`` hang until the client closes the socket;
    ``crash_reply`` answers the next ``m`` with a stop reply. ``log`` is every packet received, ``events`` the
    attach / resume / close story with ``anyio`` times, for the halt-budget and resume assertions.
    """

    def __init__(self, *, luma: str = "Luma3DS v13.4", app_name: str = "0MCPTEST", loop: LumaSocketThread | None = None) -> None:
        self.loop = loop or LumaSocketThread()  # Luma's one socket thread; share it with the vFile stub to model the pin
        self._multiprocess: set[int] = set()  # streams that sent qSupported with multiprocess+ (debug.c:155-171)
        self.luma = luma
        self.app_name = app_name
        self.processes = [StubProcess(11, "menu"), StubProcess(42, app_name)]
        self.memory: dict[int, bytes] = {}
        self.stall_m = False
        self.interrupt_delay_s = 0.0  # seconds before the stop reply to a bare \x03 (a slow Luma)
        self.hg_reply: bytes | None = None  # the answer to Hg/Hc (None: OK)
        self.short_reads = False  # a read that runs past the end of its memory block answers the bytes that exist (Luma mem.c:166-187)
        self.stall_m_times = 0  # stall only the next N ``m`` requests (then answer normally)
        self.frame_ticks = False  # every read of the g_frame word (0x100000) advances it by one
        self.crash_reply: bytes | None = None
        self.interrupt_reply: bytes | None = None  # the stop reply to a bare \x03 (None: T02 with the held thread; KIT-PLAN K1 fakes)
        self.thread_ids = ["p%x.%x"]  # qfThreadInfo answers these ("%x" filled with the held pid); a catch run collects them
        self.thread_pages: list[bytes] = []  # extra "m<ids>" pages qsThreadInfo answers, in order, then "l" (N4)
        self._pages_left: list[bytes] = []
        self.regs_hex = (b"00000000" * 13) + (0x200000).to_bytes(4, "little").hex().encode() + b"00000000" * 2 + b"10000060"  # g reply
        self.thread_regs: dict[str, bytes] = {}  # thread id -> the ``g`` reply after ``Hg<id>`` (K3: a thread that sits at its own pc)
        self.hg_thread = ""  # the id of the last ``Hg``
        self.inject_before: dict[str, list[bytes]] = {}  # payload head -> raw frames sent BEFORE its answer (an O or F in between)
        self.received: list[str] = []  # the same packets, less cut (60 characters)
        self.received_heads: list[str] = []  # every packet head the stub got (R2.5's "all sent packets are allowed" test)
        self.vrun_reply: bytes | None = None  # None: a T05 naming the new process (debug.c:335, thread.c:105)
        self.log: list[str] = []
        self.events: list[tuple[str, float]] = []
        self.connections = 0
        self.cfw_reads = 0
        self.status_reply: bytes | None = b"W00"  # reply to "?" when not selected; None = never answer (a timeout)
        self.selected = False  # W0: a process is selected in Rosalina (Process list -> Debug): attached at accept, "?" -> T05
        self.violations: list[str] = []  # selected mode: every packet that followed the "?"
        self.status_raw: list[bytes] | None = None  # send these raw chunks instead of a framed reply to "?"
        self.regions_text: str | None = None  # the getmemregions answer, Luma's ``%08lx - %08lx %s %s`` lines (None: not answered)
        self.regions_cut = False  # cut the answer at 477 bytes as Luma does
        self.breakpoints: dict[int, int] = {}  # address -> size, every Z0/Z1 (Luma's own cap is 64, include/gdb.h:24)
        self.hw_watch: list[tuple[int, int, int]] = []  # the hardware slots (kind, address, size), shared by every debug handle
        self.ctx_watch: list[tuple[int, int, int]] = []  # this debug handle's own array, shifted down on a removal (watchpoints.c:127-137)
        self.watch_cap = 2  # Luma's hardware slots (gdb/watchpoints.c:34); the Mac allows one (R3)
        self.foreign_watch = False  # a developer's own debugger holds the slots: every Z2-Z4 answers -EBUSY
        self.text_blocks: dict[int, bytes] = {}  # the app's code, served by ``m`` before ``memory`` (K6: n3ds_break reads the original bytes)
        self.pc: int | None = None  # where the app is stopped (set by push_break / push_fault); ``c`` re-hits a set Z0 there, as Luma does
        self.resumed = False  # a ``c`` was handled since the last pushed stop (what a stop pushed on the app's own timeline needs first)
        self.hold_c: anyio.Event | None = None  # when set, a ``c`` is handled only after this event (a slow Luma: the ack is out, the run is not)
        self.run_path: list[int | str] | None = None  # scripted run: addresses the PC walks on ``c``; "fault" ends it with a fault stop
        self.refuse_z_at: set[int] = set()  # a ``z0`` at these addresses answers E01 and keeps the point (a cleanup that fails)
        self.c_replies: list[bytes] = []  # answers to the next ``c`` packets, in order (an E01, another thread's stop ...); then the model
        self.s02_when_stopped = False  # B3-S1a: a bare \x03 sent to an already stopped process answers ``S02`` (Luma debug.c:206-209)
        self.hio_during_halt: tuple[int, str, tuple[str, ...]] | None = None  # B3-S1a: (k, func, args): an F request goes out after the k-th packet of a halt
        self._halted = False  # the process is stopped (our \x03 or a pushed stop) and no ``c`` has run it since
        self._halt_packets = 0
        self.attached: StubProcess | None = None
        self._attached_by: anyio.abc.ByteStream | None = None
        self.port = 0
        self._streams: list[anyio.abc.ByteStream] = []
        self._next_pid = 100

    # ---- lifecycle -------------------------------------------------------------------------------
    @asynccontextmanager
    async def serving(self) -> AsyncIterator[FakeRspStub]:
        """Listen on loopback for the duration of the ``async with``."""
        listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
        self.port = listener.extra(anyio.abc.SocketAttribute.local_port)
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(listener.serve, self._handle)
                try:
                    yield self
                finally:
                    await self.drop_connections()
                    tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await listener.aclose()

    async def drop_connections(self) -> None:
        """Close every client connection (what a reboot looks like to the client)."""
        for stream in list(self._streams):
            await stream.aclose()

    async def push_stop(self, reply: bytes) -> None:
        """Send an unsolicited stop reply to the newest connection (a continued process that crashed)."""
        await self._streams[-1].send(frame(reply))

    async def push_output(self, text: str) -> None:
        """Send an ``O<hex>`` console-output packet to the newest connection (Luma's debug-string sender, net.c:370)."""
        await self._streams[-1].send(frame(b"O" + text.encode().hex().encode()))

    async def push_hio(self, func: str, *args: str) -> None:
        """Send an ``F<func>,<arg>,...`` file-I/O request (Luma hio.c:37-62); the client's reply lands in ``log`` as ``F...``."""
        await self._streams[-1].send(frame(("F" + ",".join([func, *args])).encode()))

    async def push_fault(self, signal: int = 0x0B, *, pc: int = 0x100010, sp: int = 0x200000, pid: int = 0) -> None:
        """Send a fault stop reply in Luma's shape (debug.c:335-359): ``T<sig>thread:p<pid>.<tid>;core:0;`` and the registers."""
        pid = pid or (self.attached.pid if self.attached else 1)
        self.pc = pc
        self._halted = True
        word = lambda value: value.to_bytes(4, "little").hex()  # noqa: E731 - Luma prints the byte-swapped word
        regs = "".join(f"{i:x}:{word(0)};" for i in range(13)) + f"d:{word(sp)};e:{word(0)};f:{word(pc)};19:{word(0x60000010)};"
        await self._streams[-1].send(frame(f"T{signal:02x}thread:p{pid:x}.{pid:x};core:0;{regs}".encode()))

    async def drop_socket(self) -> None:
        """Close every client connection now (a Wi-Fi drop looks like this)."""
        await self.drop_connections()

    def set_threads(self, pid: int, pcs: list[int], *, sp: int = 0x200000) -> list[str]:
        """K3: the held process has one thread per pc in ``pcs`` (the first is the one a ``\\x03`` stops, its registers ride in that
        stop reply as Luma's do; the others answer ``g`` after ``Hg``). Every pc stays where it is: a spin or a deadlock. Returns the ids."""
        word = lambda value: value.to_bytes(4, "little").hex()  # noqa: E731
        ids = [f"p{pid:x}.{pid:x}"] + [f"p{pid:x}.{pid + n:x}" for n in range(1, len(pcs))]
        self.thread_ids = ids
        self.thread_regs = {
            tid: ((b"00000000" * 13) + word(sp).encode() + b"00000000" + word(pc).encode() + b"10000060") for tid, pc in zip(ids[1:], pcs[1:], strict=True)
        }
        regs = "".join(f"{i:x}:{word(0)};" for i in range(13)) + f"d:{word(sp)};e:{word(0)};f:{word(pcs[0])};19:{word(0x60000010)};"
        self.interrupt_reply = f"T02thread:{ids[0]};core:0;{regs}".encode()
        return ids

    def event(self, what: str) -> None:
        self.events.append((what, anyio.current_time()))

    def when(self, what: str) -> float | None:
        """Time of the last event named ``what``."""
        return next((t for name, t in reversed(self.events) if name == what), None)

    def count(self, what: str) -> int:
        return sum(1 for name, _ in self.events if name == what)

    def sent(self, prefix: str) -> list[str]:
        """The received packets that start with ``prefix``."""
        return [p for p in self.log if p.startswith(prefix)]

    # ---- one connection --------------------------------------------------------------------------
    async def _handle(self, stream: anyio.abc.ByteStream) -> None:
        """One connection: a reader task watches the socket, so a client close is noticed even while an answer is pending
        (as Luma notices it) and the process this connection halted is resumed."""
        self.connections += 1
        self._streams.append(stream)
        if self.selected:  # Luma attaches the selected process at accept and halts it
            held = self.processes[-1]
            self.attached, self._attached_by = held, stream
            self.event("attach")
        queue_in, queue_out = anyio.create_memory_object_stream[bytes](1000)
        try:
            async with anyio.create_task_group() as tasks:

                async def reader() -> None:
                    try:
                        while True:
                            await queue_in.send(await stream.receive(65536))
                    except (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError):
                        pass
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(reader)
                try:
                    await self._serve(stream, queue_out)
                except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                    pass  # the client closed while the stub was answering (a session's teardown races the last ack)
        finally:
            if self.attached is not None and self._attached_by is stream:
                self.attached = None
                self._attached_by = None
                self.event("resumed_on_close")
            self.event("closed")
            self._multiprocess.discard(id(stream))
            if stream in self._streams:
                self._streams.remove(stream)
            with anyio.CancelScope(shield=True):
                await stream.aclose()

    async def _acquire(self) -> None:
        while not self.loop.acquire_nowait():
            await anyio.sleep(0.005)

    async def _serve(self, stream: anyio.abc.ByteStream, incoming) -> None:
        held: StubProcess | None = None
        status_replied = False
        noack = False
        ctx = self.loop.take_context()  # server.c:240-252: lowest free
        has_loop = False  # holds Luma's one socket thread (luma_loop.py)
        buf = b""
        try:
            while True:
                if not buf:
                    buf += await incoming.receive()
                if not has_loop:
                    await self._acquire()
                    has_loop = True
                if buf[:1] == b"\x03":  # a break byte: Luma answers with the stop reply of the debugger break (debug.c:582-619)
                    buf = buf[1:]
                    self.received_heads.append("\x03")
                    self.event("interrupt")
                    self.resumed = False  # the app is halted until the client's next c
                    held_pid = held.pid if held is not None else 1
                    if self.interrupt_delay_s:
                        await anyio.sleep(self.interrupt_delay_s)
                    was_stopped, self._halted, self._halt_packets = self._halted, True, 0
                    if self.s02_when_stopped and was_stopped:
                        await stream.send(frame(b"S02"))
                        continue
                    await stream.send(frame(self.interrupt_reply or b"T02thread:p%x.%x;" % (held_pid, held_pid)))
                    continue
                if buf[:1] == b"+":  # net.c:194-213
                    if noack:
                        return  # net.c:197-198
                    buf = buf[1:]
                    continue  # consumed; with nothing behind it Luma blocks on this socket holding the thread
                if buf[:1] == b"-":
                    buf = buf[1:]
                    continue
                while b"$" not in buf or b"#" not in buf[buf.index(b"$") :] or len(buf) < buf.index(b"#") + 3:
                    buf += await incoming.receive()
                start = buf.index(b"$")
                end = buf.index(b"#", start)
                payload = buf[start + 1 : end]
                buf = buf[end + 3 :]
                if not noack:
                    await stream.send(b"+")
                if self.loop.noack_sent.pop(ctx, False):
                    noack = True
                self.loop.release()
                has_loop = False
                self.log.append(payload.decode(errors="replace")[:60])
                self.received_heads.append(payload.decode(errors="replace")[:6])
                self.received.append(payload.decode(errors="replace")[:60])
                for raw in self.inject_before.pop(payload.decode(errors="replace")[:1], []):
                    await stream.send(raw)
                if payload == b"QStartNoAckMode":
                    self.loop.noack_sent[ctx] = True
                    await stream.send(frame(b"OK"))
                    continue
                if self.selected:
                    if payload == b"?" and not status_replied:
                        status_replied = True
                        await stream.send(frame(b"T05thread:p2a.2a;"))
                    else:
                        self.violations.append(payload.decode(errors="replace")[:60])
                    continue
                if payload == b"?" and self.status_raw is not None and not self.selected:
                    for chunk in self.status_raw:
                        await stream.send(chunk)
                        await anyio.sleep(0.01)
                    continue
                counted = self._halted and self.hio_during_halt is not None
                reply, held = await self._answer(stream, payload, held)
                if reply is not None:
                    await stream.send(frame(reply))
                if counted:
                    self._halt_packets += 1
                    when, func, args = self.hio_during_halt  # type: ignore[misc]
                    if self._halt_packets == when:
                        self.hio_during_halt = None
                        await stream.send(frame(("F" + ",".join([func, *args])).encode()))
        finally:
            self.loop.free_context(ctx)
            if has_loop:
                self.loop.release()

    async def _answer(
        self, stream: anyio.abc.ByteStream, payload: bytes, held: StubProcess | None
    ) -> tuple[bytes | None, StubProcess | None]:
        if payload == b"?":
            return self.status_reply, held
        if payload.startswith(b"qSupported"):
            if b"multiprocess+" in payload:
                self._multiprocess.add(id(stream))
            return b"PacketSize=400;qXfer:osdata:read+;multiprocess+;swbreak+", held
        if payload == b"!":
            return b"OK", held
        if payload.startswith(b"qXfer:osdata:read:"):
            return self._osdata(payload), held
        if payload.startswith(b"vAttach;"):
            pid = int(payload[8:].decode(), 16)
            target = next((p for p in self.processes if p.pid == pid), None)
            if target is None:
                return b"E01", held
            self.attached = target
            self._attached_by = stream
            self.event("attach")
            return b"S05", target
        if payload.startswith(b"vRun;"):
            if any(p.name == self.app_name for p in self.processes):
                return b"E01", held
            self._next_pid += 1
            target = StubProcess(self._next_pid, self.app_name)
            self.processes.append(target)
            self.attached = target
            self._attached_by = stream
            self.event("attach")
            return (self.vrun_reply if self.vrun_reply is not None else b"T05thread:p%x.%x;" % (target.pid, target.pid)), target
        if payload == b"c":
            if self.hold_c is not None:
                await self.hold_c.wait()
            self.event("continue")
            self.resumed = True
            self._halted = False
            return self._continue(held), held
        if payload == b"D" or payload.startswith(b"D;"):
            if id(stream) in self._multiprocess:  # debug.c:155-165
                if not payload.startswith(b"D;"):
                    return b"E8a", held  # EILSEQ: a bare D is refused and NOTHING is detached
                if held is not None and int(payload[2:].decode(), 16) != held.pid:  # (a scripted vRun may leave no held process)
                    return b"E01", held  # EPERM
            self._detach_points()
            self.attached = None
            self.event("detach")
            return b"OK", None
        if payload == b"k":  # debug.c:173-181: kills and sends NO reply
            if held is not None:
                self.processes = [p for p in self.processes if p is not held]
            self.attached = None
            self.event("kill")
            return None, None
        if payload.startswith(b"vKill;"):  # debug.c:183-204: OK after the pid check
            if held is None or int(payload[6:].decode(), 16) != held.pid:
                return b"E01", held
            self.processes = [p for p in self.processes if p is not held]
            self.attached = None
            self.event("kill")
            return b"OK", None
        if payload == b"qfThreadInfo":
            pid = held.pid if held is not None else 1
            self._pages_left = list(self.thread_pages)
            return b"m" + ",".join(t % (pid, pid) if "%" in t else t for t in self.thread_ids).encode(), held
        if payload == b"qsThreadInfo":
            return (self._pages_left.pop(0) if self._pages_left else b"l"), held
        if payload.startswith((b"Hg", b"Hc")):
            if payload.startswith(b"Hg"):
                self.hg_thread = payload[2:].decode(errors="replace")
            return self.hg_reply or b"OK", held
        if payload == b"g":
            return self.thread_regs.get(self.hg_thread, self.regs_hex), held
        if payload.startswith((b"m", b"M", b"X")) and self.attached is None:
            return b"E0e", held  # gdb.c:156-157 a detach clears ctx->debug; mem.c:179-181 no handle -> E0e (EFAULT) (R4-B1)
        if payload.startswith(b"m"):
            return await self._memory(stream, payload), held
        if payload[:1] in (b"Z", b"z"):
            return self._point(payload), held
        if payload == b"vCont?":
            return b"vCont;c;C", held  # verbose.c:56-59: the pinned Luma has no single step
        if payload.startswith(b"vCont;") and payload not in (b"vCont;c", b"vCont;C"):
            self.event("vcont_refused")
            return b"E01", held  # debug.c:272-273: EPERM to anything but c and C
        if payload == b"qRcmd,6765746d656d726567696f6e73":
            if self.regions_text is None:
                return b"", held
            text = self.regions_text.encode()
            if self.regions_cut:  # utils.c:69-113: whole lines, and it stops once the text holds 477 bytes or more
                kept = b""
                for line in text.splitlines(keepends=True):
                    if len(kept) >= 477:
                        break
                    kept += line
                text = kept
            return text.hex().encode(), held
        return b"", held

    # ---- breakpoints and watchpoints (Luma gdb/breakpoints.c, gdb/watchpoints.c) -------------------
    def _point(self, payload: bytes) -> bytes:
        """``Z``/``z`` kind 0-4. Watchpoints sit in one aligned word, at most ``watch_cap`` in hardware (a full table or a foreign
        debugger answers -EBUSY, ``E10``). A ``z2``-``z4`` removes the first slot of this handle whatever its address: Luma's search
        joins its tests with ``&&`` (watchpoints.c:113), so only an exact ``z`` is safe and the Mac sends only that."""
        text = payload.decode()
        add = text[0] == "Z"
        kind_text, address_text, size_text = text[1:].split(",")
        kind, address, size = int(kind_text), int(address_text, 16), int(size_text, 16)
        self.event("Z" if add else "z")
        if kind in (0, 1):
            if add:
                if size not in (2, 4):
                    return b""  # stop_point.c: a size other than 2 or 4 is answered empty
                if size == 4 and address & 3:
                    return b"E16"  # breakpoints.c:52: an unaligned ARM breakpoint is -EINVAL
                if len(self.breakpoints) >= 64:
                    return b"E0c"
                self.breakpoints[address] = size
                return b"OK"
            if address in self.refuse_z_at:
                return b"E01"
            return b"OK" if self.breakpoints.pop(address, None) is not None else b"E16"
        if kind not in (2, 3, 4):
            return b""
        if add:
            if size not in (1, 2, 4) or (address & 3) + size > 4:
                return b"E16"
            if self.foreign_watch or len(self.hw_watch) >= self.watch_cap:
                return b"E10"
            self.hw_watch.append((kind, address, size))
            self.ctx_watch.append((kind, address, size))
            return b"OK"
        if not self.ctx_watch:
            return b"E16"
        self._remove_first_watch()
        return b"OK"

    def set_map(self, *rows: tuple[int, int, str, str]) -> None:
        """The ``getmemregions`` answer of a title with no ELF: ``(start, end, perms, state)`` rows in Luma's ``%08lx - %08lx %s %s``."""
        self.regions_text = "".join(f"{start:08x} - {end:08x} {perms} {state}\n" for start, end, perms, state in rows)

    def _remove_first_watch(self) -> None:
        """Remove this handle's FIRST slot from hardware and shift its array down (the ``&&`` search and the shift of Luma)."""
        slot = self.ctx_watch.pop(0)
        if slot in self.hw_watch:
            self.hw_watch.remove(slot)

    def _detach_points(self) -> None:
        """``GDB_DetachFromProcess``: every breakpoint is restored and removed; the watchpoint loop (gdb.c:122-127) walks ``i`` up
        while the array shifts down, so with two set the second is never visited and stays armed in hardware until reboot."""
        self.breakpoints.clear()
        index = 0
        while index < len(self.ctx_watch):
            self._remove_first_watch()
            index += 1
        self.ctx_watch.clear()  # the handle's array is zeroed (gdb.c:125); the hardware slot of the missed one is not

    def break_reply(self, address: int, *, pid: int = 0, sp: int = 0x200000, cpsr: int = 0x60000010, tid: int = 0) -> bytes:
        """A breakpoint stop (``T05`` with ``swbreak:;``, Luma debug.c:546-555) at ``address``; ``cpsr`` bit 5 is the Thumb state."""
        pid = pid or (self.attached.pid if self.attached else 1)
        word = lambda value: value.to_bytes(4, "little").hex()  # noqa: E731
        regs = "".join(f"{i:x}:{word(0)};" for i in range(13)) + f"d:{word(sp)};e:{word(0)};f:{word(address)};19:{word(cpsr)};"
        return f"T05thread:p{pid:x}.{tid or pid:x};core:0;swbreak:;{regs}".encode()

    async def push_break(self, address: int, *, pid: int = 0, sp: int = 0x200000, cpsr: int = 0x60000010, after_resume: bool = False) -> None:
        """Send a breakpoint stop at ``address`` and note it as the app's PC. ``after_resume``: first wait until the stub has handled a ``c``
        since the last pushed stop, as the real app can only stop after the ``c`` that ran it (a ``c`` handled after this stop's PC was
        noted would re-hit it and send a second stop: the K6 flake)."""
        if after_resume:
            with anyio.fail_after(3):
                while not self.resumed:
                    await anyio.sleep(0)
        self.resumed = False
        self._halted = True
        self.pc = address
        await self._streams[-1].send(frame(self.break_reply(address, pid=pid, sp=sp, cpsr=cpsr)))

    def _osdata(self, payload: bytes) -> bytes:
        rest = payload.decode().partition("osdata:read:")[2]
        annex, _, window = rest.rpartition(":")
        offset, length = (int(x, 16) for x in window.split(","))
        if annex == "":
            xml = ('<osdata type="types"><item><column name="Type">processes</column></item>'
                   '<item><column name="Type">cfwversion</column></item></osdata>')
        elif annex == "processes":
            items = "".join(f'<item><column name="pid">{p.pid}</column><column name="command">{p.name}</column></item>'
                            for p in self.processes)
            xml = f'<osdata type="processes">{items}</osdata>'
        else:
            self.cfw_reads += 1
            xml = f'<osdata type="cfwversion"><item><column name="version">{self.luma}</column></item></osdata>'
        data = xml.encode()
        piece = data[offset : offset + length]
        return (b"l" if offset + length >= len(data) else b"m") + escape(piece)

    async def _memory(self, stream: anyio.abc.ByteStream, payload: bytes) -> bytes | None:
        address, length = (int(x, 16) for x in payload[1:].decode().split(","))
        self.event("m")
        if self.stall_m_times > 0:
            self.stall_m_times -= 1
            await anyio.sleep_forever()
        if self.stall_m:
            await anyio.sleep_forever()  # never answer: the client must give up and close the socket (the reader cancels this)
        if self.crash_reply is not None:
            reply, self.crash_reply = self.crash_reply, None
            return reply
        if length > 512:
            return b"E01"
        answer = self._read(address, length)
        if self.frame_ticks and address == FRAME_ADDRESS and FRAME_ADDRESS in self.memory:
            word = self.memory[FRAME_ADDRESS]
            self.memory[FRAME_ADDRESS] = (int.from_bytes(word[:4], "little") + 1).to_bytes(4, "little") + word[4:]
        return answer

    def _continue(self, held: StubProcess | None) -> bytes | None:
        """The answer to ``c``: a queued reply, else the run model. From a PC that holds a set Z0 the first instruction is the trap
        again, an immediate re-hit (the pinned Luma has no step over it); a scripted path walks on to the first set Z0 (the start
        included) or ends in a fault; with neither the app just runs (no reply)."""
        if self.c_replies:
            return self.c_replies.pop(0)
        pid = held.pid if held is not None else 1
        if self.run_path is not None:
            path = self.run_path
            start = path.index(self.pc) if self.pc in path else 0
            for entry in path[start:]:
                if entry == "fault":
                    return b"T0bthread:p%x.%x;core:0;" % (pid, pid)
                if entry in self.breakpoints:
                    self.pc = entry  # type: ignore[assignment]
                    return self.break_reply(entry, pid=pid)  # type: ignore[arg-type]
            return None
        if self.pc is not None and self.pc in self.breakpoints:
            return self.break_reply(self.pc, pid=pid)
        return None

    def _read(self, address: int, length: int) -> bytes:
        for start, blob in [*self.text_blocks.items(), *self.memory.items()]:
            if start <= address and address + length <= start + len(blob):
                return blob[address - start : address - start + length].hex().encode()
            if self.short_reads and start <= address < start + len(blob):
                return blob[address - start :].hex().encode()
        return b"E14"


class FakeNextAppStub(FakeRspStub):
    """Luma's next-application port (BASE+3) as LF-4 uses it (LAUNCH-FIX-PLAN section 5; P0.4b [measured]).

    ``!`` is answered EMPTY (Luma answers it empty outside BASE..BASE+2, ``gdb.c#L196-L205``); ``vKill``, ``vAttach`` and ``vRun`` are
    empty too and recorded in ``forbidden`` (the client must never send them here). ``?`` blocks until ``debug_ready`` is set (a connect
    before the next-app context holds a debug handle blocks), then answers a ``T02`` stop of ``app_pid``. ``D;pid`` is answered ``OK``
    and the socket is closed (a non-extended ``D`` closes it, ``server.c#L355-L367``). ``app_exits`` pushes ``W``/``X`` as Luma does when
    the process ends. ``app_pid`` is the GDB pid (Luma's kernel pid + 1 on a multiprocess session, LF-7 1.1): the stop reply and the
    osdata of the process list carry it; the module's APP_LAUNCH reply carries ``app_pid - 1``."""

    def __init__(self, *, app_pid: int = 77, app_name: str = "0MCPTEST") -> None:
        super().__init__(app_name=app_name)
        self.app_pid = app_pid
        self.debug_ready = anyio.Event()
        self.debug_ready.set()
        self.forbidden: list[str] = []
        self.processes = [StubProcess(app_pid, app_name)]

    async def app_exits(self, reply: bytes = b"W00") -> None:
        await self.push_stop(reply)

    async def _answer(self, stream, payload, held):  # noqa: ANN001
        if payload == b"!" or payload.startswith((b"vKill", b"vAttach", b"vRun")):
            self.forbidden.append(payload.decode(errors="replace")[:20])
            return b"", held
        if payload == b"?":
            await self.debug_ready.wait()
            held = self.processes[0]
            self.attached, self._attached_by = held, stream
            return b"T02thread:p%x.%x;core:0;" % (held.pid, held.pid), held
        if payload == b"qXfer:osdata:read::0,fff" or payload.startswith(b"qXfer:osdata:read:"):
            return b"", held  # not served on this port
        if payload.startswith(b"D;"):
            reply, held = await super()._answer(stream, payload, held)
            if reply == b"OK":
                await stream.send(frame(b"OK"))
                await stream.aclose()  # server.c#L355-L367: a non-extended D ends the connection
                return None, None
            return reply, held
        return await super()._answer(stream, payload, held)


# ---------------------------------------------------------------------------------------------------
# A rig: the real GdbClient pointed at the socket stub, with the other areas faked
# ---------------------------------------------------------------------------------------------------
CLEARED = 'cleared = "RESULTS.md 2026-10-25"'


def gdb_calibration(*, flags: tuple[str, ...] = ("gdb_attach",), halt_s: float = 0.5, rtt_s: float = 0.05, rsp_s: float = 1.0) -> str:
    """Calibration TOML: the named flags cleared, a short halt budget so a stalled-read test is quick."""
    out = f"[params]\nhalt_budget_s = {halt_s}\nrsp_rtt_p99_s = {rtt_s}\nrsp_timeout_s = {rsp_s}\n"
    if "link_launch_app" in flags and "gdb_launch_vrun" not in flags:
        flags = (*flags, "gdb_launch_vrun")  # LF-6a: the vRun mechanics tests ride on the retired flag, which ``link_launch_app`` no longer implies
    for flag in flags:
        out += f"[flags.{flag}]\non = true\n{CLEARED}\n"
    return out


@dataclass
class GdbRig:
    """``rig`` is the faked console (its ``gdb`` is the real ``client``); ``stub`` the socket stub."""

    rig: object
    client: object
    stub: FakeRspStub


@asynccontextmanager
async def gdb_rig(directory, *, calibration: str | None = None, reconnect_pause_s: float = 0.0,
                  **client_kw: object) -> AsyncIterator[GdbRig]:  # fmt: skip
    """Start the stub and build a ``GdbClient`` against it; boot.txt and the stub's memory are seeded for the test app.
    ``client_kw`` goes to the client (the wiring's ``on_event`` / ``on_boot`` hooks)."""
    from tests.fakes.calibration import loaded  # late: tests.fakes.console imports this module
    from tests.fakes.console import make_rig
    from tests.fakes.files import BOOT_PATH, BOOT_TEXT
    from threeds_mcp.gdb.client import GdbClient

    stub = FakeRspStub()
    stub.memory[0x100000] = (7).to_bytes(4, "little") + (1234).to_bytes(4, "little")
    stub.memory[0x110000] = b"TESTBUILD1\0"
    async with stub.serving():
        rig = make_rig(loaded(directory, calibration if calibration is not None else gdb_calibration()))
        rig.files.files[BOOT_PATH] = BOOT_TEXT.encode()
        client = GdbClient(
            host="127.0.0.1", port=stub.port, calibration=rig.console.calibration, manifests=rig.manifests,
            files=rig.files, clock=rig.clock, run=rig.run, reconnect_pause_s=reconnect_pause_s, **client_kw,
        )  # fmt: skip
        rig.console.gdb = client
        yield GdbRig(rig, client, stub)
