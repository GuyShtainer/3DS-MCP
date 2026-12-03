"""The end-to-end rig (PLAN 3.10): ``python -m threeds_mcp serve`` as a real subprocess, driven by the SDK's own
stdio client, against loopback fakes of everything on the console side.

What runs in the test process:

* ``IrWatcher``: the console's InputRedirection port (UDP). It keeps every packet and, like the test app,
  appends an ``ms,frame,X,down`` line to ``edges.csv`` on the fake SD card when X goes down;
* ``LiveGuard`` (tests.test_guard_server): the real guard engine, socket and 60 Hz ticker, aimed at the watcher;
* ``TickingStub``: the socket-level fake of Luma's GDB stub; ``g_frame`` advances on every read (the app runs);
* ``FakeVFileStub``: Luma's vFile port with ``boot.txt`` and ``edges.csv``;
* ``FakeFtpd``: the ftpd homebrew FTP server (mtheall/ftpd), for ``n3ds_ls``.

The server process gets the ports through the loopback-only test hooks (``THREEDS_MCP_*_PORT``) and shares the
test's temp state dir. Every console call is preceded by a PreToolUse hook run (``fence.hook.run``) that writes
the allow record for exactly that call's tool-use id, as Claude Code would.
"""

from __future__ import annotations

import io
import json
import socket
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

from tests.fakes.e2e_probe import FOLDER as PROBE_FOLDER
from tests.fakes.e2e_probe import E2EProbeApp
from tests.fakes.files import FakeVFileStub
from tests.fakes.ftpd import FakeFtpd
from tests.fakes.gdb import CLEARED, FakeRspStub, StubProcess
from tests.fakes.manifests import boot_text, make_elf
from tests.test_guard_engine import type_keys
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import ConsoleConfig, config_dir, guard_socket_path, state_dir, write_console_config
from threeds_mcp.fence import hook
from threeds_mcp.guard import KeyHandler, format_screen
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.server.calaccept import record_acceptance

ROOT = Path(__file__).resolve().parents[2]
SERVER = "3ds-mcp"
BUILD_ID = "E2EBUILD1"
BUILD_ADDR, FRAME_ADDR = 0x100000, 0x110000  # make_elf puts g_build_id in .rodata at 0x100000, the rest in .bss
MAILBOX_ADDR, MAILBOX_TOTAL = 0x112000, 309072  # Phase 3: the probe's mailbox (the recipe's size); the stub holds its first 0x2230 bytes
SYMBOLS = {"g_frame": (0x110000, 4), "g_ms": (0x110004, 4), "g_shot": (0x110010, 44), "g_loss": (0x110040, 20),
           "mcpprobe_mailbox": (MAILBOX_ADDR, MAILBOX_TOTAL)}  # fmt: skip
APP_DIR = "sdmc:/3ds-mcp/testapp"
BOOT = f"{APP_DIR}/boot.txt"
EDGES = f"{APP_DIR}/edges.csv"
FLAGS = ("gdb_attach", "gdb_kill", "link_launch_app")


PROBE_FLAGS = ("probe_files", "probe_frame", "probe_memory")


def calibration_toml(*, flags: tuple[str, ...] = FLAGS, extra_params: str = "", halt_budget_s: float = 0.5) -> str:
    """Short GDB budgets (a stalled read is quick) and the named flags cleared. The probe flags are NOT in ``FLAGS``: a test
    that calls the probe tools asks for them (``FLAGS + PROBE_FLAGS``, with ``probe_frame_max_s = 120`` to allow a frame)."""
    out = f"[params]\nhalt_budget_s = {halt_budget_s}\nrsp_rtt_p99_s = 0.05\nrsp_timeout_s = 1.0\n{extra_params}"
    return out + "".join(f"[flags.{flag}]\non = true\n{CLEARED}\n" for flag in flags)


def pad_word(packet: bytes) -> int:
    return int.from_bytes(packet[:4], "little")


X_BIT = pad_word(NEUTRAL_PACKET) ^ pad_word(build_packet(["X"]))


class IrWatcher:
    """The console's IR port: records every datagram; an X press appends an edge line to ``edges.csv``."""

    def __init__(self, vfile: FakeVFileStub) -> None:
        self.vfile = vfile
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port: int = self.sock.getsockname()[1]
        self.packets: list[tuple[float, bytes]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._x_down = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)
        self.sock.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                packet = self.sock.recv(64)
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                self.packets.append((time.monotonic(), packet))
            down = bool(len(packet) >= 4 and not pad_word(packet) & X_BIT)
            if down and not self._x_down:
                line = f"{int(time.time() * 1000)},{len(self.packets)},X,down\n".encode()
                self.vfile.files[EDGES] = self.vfile.files.get(EDGES, b"") + line
            self._x_down = down

    def snapshot(self) -> list[bytes]:
        with self._lock:
            return [packet for _, packet in self.packets]

    def mark(self) -> int:
        """The packet count now; ``since(mark)`` returns what came after."""
        with self._lock:
            return len(self.packets)

    def since(self, mark: int) -> list[bytes]:
        with self._lock:
            return [packet for _, packet in self.packets[mark:]]

    def timed_since(self, mark: int) -> list[tuple[float, bytes]]:
        """(``time.monotonic()`` at arrival, packet) for every packet after ``mark``."""
        with self._lock:
            return list(self.packets[mark:])

    async def quiet(self, seconds: float, timeout: float = 15.0) -> None:
        """Wait until no packet arrived for ``seconds`` (the guard's 2 s neutral tail included). Async: the stdio
        client's writer task must keep running meanwhile (a blocking wait would hold back a cancel notification)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                last = self.packets[-1][0] if self.packets else 0.0
            if time.monotonic() - last >= seconds:
                return
            await anyio.sleep(0.05)
        raise TimeoutError("the IR port never went quiet")


class TickingStub(FakeRspStub):
    """Luma's GDB stub over the e2e test app: ``g_frame`` at 0x110000 advances on every read; ftpd is running."""

    def __init__(self) -> None:
        super().__init__()
        self.processes.append(StubProcess(60, "ftpd"))
        self.memory[BUILD_ADDR] = BUILD_ID.encode() + b"\0"
        self.memory[FRAME_ADDR] = (100).to_bytes(4, "little") + (5000).to_bytes(4, "little") + bytes(0x58)

    def _read(self, address: int, length: int) -> bytes:
        answer = super()._read(address, length)
        if address == FRAME_ADDR:
            blob = self.memory[FRAME_ADDR]
            frame = int.from_bytes(blob[:4], "little") + 1
            self.memory[FRAME_ADDR] = frame.to_bytes(4, "little") + blob[4:]
        return answer


def write_state(*, calibration: str | None, accept: bool = True, host: bool = True) -> None:
    """console.toml (loopback host, combo L+Y), the calibration (accepted unless told not to) and the test-app ELF."""
    if host:
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    where = state_dir()
    where.mkdir(parents=True, exist_ok=True)
    if calibration is not None:
        (where / "calibration.toml").write_text(calibration, encoding="utf-8")
        if accept:
            record_acceptance(load_calibration(), where)
    elf_dir = where / "elf"
    elf_dir.mkdir(exist_ok=True)
    elf = elf_dir / "0MCPTEST.elf"
    elf.write_bytes(make_elf(SYMBOLS, BUILD_ID, bss_size=0x80000))
    elf.chmod(0o600)


def boot_txt() -> bytes:
    block = boot_text(BUILD_ID, g_frame=FRAME_ADDR, g_ms=FRAME_ADDR + 4, g_shot=0x110010, g_loss=0x110040,
                      g_build_id=BUILD_ADDR, mcpprobe_mailbox=MAILBOX_ADDR)  # fmt: skip
    return (block[:-1] + "mcpprobe_nonce=5eed1234\nmcpprobe_abi=1.0\n\n").encode()  # the probe's lines, then the blank line


def mailbox_memory() -> bytes:
    """The first bytes of the probe's mailbox as the stub holds them: header, pub at 0x900, a log ring with two lines."""
    from tests.test_appprobe_memory import mailbox_blob, ring  # late: a test module

    blob = bytearray(mailbox_blob()[0])
    blob[0x1220:] = ring([b"100 probe line one\n", b"200 probe line two\n"])
    return bytes(blob)


def allow(tool: str, use_id: str) -> None:
    """Run the PreToolUse hook for one call, as Claude Code does before it sends the call."""
    payload = {"session_id": "e2e", "hook_event_name": "PreToolUse", "tool_name": f"mcp__{SERVER}__{tool}",
               "tool_input": {}, "tool_use_id": use_id}  # fmt: skip
    err = io.StringIO()
    code = hook.run(io.BytesIO(json.dumps(payload).encode()), err)
    if code != 0:
        raise AssertionError(f"the hook denied {tool}: {err.getvalue()}")


def data_of(text: str) -> dict[str, Any]:
    """The JSON object after the first line of a reply ({} when there is none)."""
    head, _, rest = text.partition("\n")
    try:
        found = json.loads(rest) if rest.strip().startswith("{") else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


@dataclass
class E2E:
    """One live server and every fake around it."""

    session: ClientSession
    guard: Any
    handler: KeyHandler
    ir: IrWatcher
    stub: TickingStub
    vfile: FakeVFileStub
    ftpd: FakeFtpd
    errlog: Path
    probe: Any = None  # the probe app's thread (tests/fakes/e2e_probe.py)
    calls: list[str] = field(default_factory=list)

    async def call(self, tool: str, **arguments: Any) -> str:
        """Call ``tool`` with a fresh tool-use id the hook allowed; returns the reply's text."""
        use_id = f"toolu_e2e_{uuid.uuid4().hex[:16]}"
        allow(tool, use_id)
        self.calls.append(tool)
        result = await self.session.call_tool(tool, arguments, meta={"claudecode/toolUseId": use_id})
        texts = [block.text for block in result.content if getattr(block, "type", "") == "text"]
        return "\n".join(texts)

    async def settle_menu(self) -> None:
        """Phase 2: a fresh server starts with the Rosalina menu deferred; the test app's frame counter settles it."""
        reply = await self.call("n3ds_context", name="test_app")
        assert reply.startswith("OK"), reply

    async def bind(self, timeout: float = 15.0) -> None:
        """The user's side: bind the server's hello in the guard window and grant 5 minutes (g, 5, Enter)."""
        with anyio.fail_after(timeout):
            while self.guard.engine.latest_unbound() is None:
                await anyio.sleep(0.02)
        type_keys(self.handler, "g5\r")

    def kill_guard(self) -> None:
        """What a killed guard process looks like from outside: no more ticks (no packets), the socket file gone
        and every open connection closed (by ``GuardServer.close``)."""
        self.guard.stop.set()
        self.guard.ticker.join(2)
        self.guard.server.close()  # closes the open client connections itself

    async def answer(self, key: str, timeout: float = 20.0) -> None:
        """Answer the next guard question with ``key`` once it has been on screen long enough."""
        with anyio.fail_after(timeout):
            while self.guard.engine.active_confirm() is None:
                await anyio.sleep(0.01)
        format_screen(self.guard.engine, self.handler)
        await anyio.sleep(0.45)  # the guard ignores an answer to a question shown for less than 300 ms
        self.handler.handle(key)


class StrayWatch:
    """Wraps the stdio client's read stream and keeps every item that is an exception: the SDK turns each stdout
    line that is not a JSON-RPC message into one (``mcp.client.stdio._parse_line``). The SDK server also diverts
    ``sys.stdout`` while serving, so this mostly guards what runs before serving starts."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.stray: list[Exception] = []

    def _note(self, item: Any) -> Any:
        if isinstance(item, Exception):
            self.stray.append(item)
        return item

    async def receive(self) -> Any:
        return self._note(await self.inner.receive())

    def __aiter__(self) -> StrayWatch:
        return self

    async def __anext__(self) -> Any:
        try:
            return self._note(await self.inner.receive())
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def __aenter__(self) -> StrayWatch:
        await self.inner.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> Any:
        return await self.inner.__aexit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def server_env(stub_port: int, vfile_port: int, ftp_port: int, ir_port: int) -> dict[str, str]:
    return {
        "THREEDS_MCP_STATE_DIR": str(state_dir()), "THREEDS_MCP_CONFIG_DIR": str(config_dir()),
        "THREEDS_MCP_GUARD_SOCK": str(guard_socket_path()), "HOME": str(Path.home()),
        "THREEDS_MCP_ALLOW_LOOPBACK": "1", "THREEDS_MCP_IR_PORT": str(ir_port), "THREEDS_MCP_GDB_PORT": str(stub_port),
        "THREEDS_MCP_VFILE_PORT": str(vfile_port), "THREEDS_MCP_FTP_PORT": str(ftp_port),
    }  # fmt: skip


@asynccontextmanager
async def e2e_server(*, bind: bool = True) -> AsyncIterator[E2E]:
    """Start every fake, then the server over stdio; bind it in the guard unless told not to."""
    from tests.test_guard_server import LiveGuard  # late: a test module

    vfile = FakeVFileStub({BOOT: boot_txt(), EDGES: b"1,1,A,down\n"})
    ftpd = FakeFtpd({"/3ds-mcp/testapp": ["boot.txt", "edges.csv"]})
    vfile.dirs |= {"sdmc:/3ds-mcp/probe", PROBE_FOLDER}
    probe = E2EProbeApp(vfile.files)
    probe.start()
    ir = IrWatcher(vfile)
    stub = TickingStub()
    stub.memory[MAILBOX_ADDR] = mailbox_memory()
    errlog = state_dir().parent / "server.err"
    try:
        async with stub.serving():
            with LiveGuard(ir, guard_socket_path()) as guard:
                params = StdioServerParameters(command=sys.executable, args=["-m", "threeds_mcp", "serve"],
                                               env=server_env(stub.port, vfile.port, ftpd.port, ir.port), cwd=ROOT)  # fmt: skip
                with open(errlog, "w", encoding="utf-8") as err:
                    async with stdio_client(params, errlog=err) as (read, write):
                        watched = StrayWatch(read)
                        async with ClientSession(watched, write) as session:
                            await session.initialize()
                            rig = E2E(session, guard, KeyHandler(guard.engine), ir, stub, vfile, ftpd, errlog, probe)
                            if bind:
                                await rig.bind()
                            yield rig
                            # stdout carries only protocol frames: the SDK passes any other line on as an exception
                            assert not watched.stray, f"non-protocol output on the server's stdout: {watched.stray!r}"
    finally:
        probe.close()
        ir.close()
        vfile.close()
        ftpd.close()
