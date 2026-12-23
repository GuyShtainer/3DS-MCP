"""The end-to-end rig (PLAN 3.10): ``python -m threeds_mcp serve`` as a real subprocess, driven by the SDK's own
stdio client, against loopback fakes of everything on the console side.

What runs in the test process:

* ``IrWatcher``: the console's InputRedirection port (UDP). It keeps every packet and, like the test app,
  appends an ``ms,frame,X,down`` line to ``edges.csv`` on the fake SD card when X goes down;
* ``LiveGuard`` (tests.test_guard_server): the real guard engine, socket and 60 Hz ticker, aimed at the watcher;
* ``TickingStub``: the socket-level fake of Luma's GDB stub; ``g_frame`` advances on every read (the app runs);
* ``FakeVFileStub``: Luma's vFile port with ``boot.txt`` and ``edges.csv``;
* ``ModelFtpd``: the loopback model of the ftpd homebrew FTP server (mtheall/ftpd), for ``n3ds_ls`` over FTP.

The server process gets the ports through the loopback-only test hooks (``THREEDS_MCP_*_PORT``) and shares the
test's temp state dir. Every console call is preceded by a PreToolUse hook run (``fence.hook.run``) that writes
the allow record for exactly that call's tool-use id, as Claude Code would.
"""

from __future__ import annotations

import io
import json
import socket
import struct
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

from tests.fakes.e2e_probe import FOLDER as PROBE_FOLDER
from tests.fakes.e2e_probe import E2EProbeApp
from tests.fakes.files import FakeVFileStub
from tests.fakes.ftpd_model import ModelFtpd
from tests.fakes.gdb import CLEARED, FakeRspStub, StubProcess
from tests.fakes.manifests import boot_text, make_elf
from tests.link import scripted as scripted_link
from tests.test_guard_engine import type_keys
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import ConsoleConfig, config_dir, guard_socket_path, state_dir, store_rosalina_key, write_console_config
from threeds_mcp.fence import hook
from threeds_mcp.guard import KeyHandler, format_screen
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_APP_LAUNCH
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
        self._home_down = False
        self.on_home: Callable[[], None] | None = None  # called on each HOME press (the special word's bit 0); the link console hangs its model here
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
            home = len(packet) >= 20 and bool(int.from_bytes(packet[16:20], "little") & 1)
            if home and not self._home_down and self.on_home is not None:
                self.on_home()
            self._home_down = home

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


TEST_TITLE_ID = 0x000400000F3DE700  # the test app (tools/own_title_ids.txt)
LINK_KEY = bytes(range(32))  # a throwaway pairing key, loopback only
APT_REFUSED = 0xC8A0CFF0  # an APT-module (RM_APPLET) failure result, as the module reports a refused close order
LAUNCH_PID = 77  # the module's kernel pid; the GDB stub lists the process one higher (Luma's multiprocess numbering, LF-7 1.1)


class LaunchLinkConsole(scripted_link.ScriptedConsole):
    """LF-6a: the e2e rig's Rosalina-MCP link: a console with capability bit 15 and a small PM model over the GDB stub's process list.

    APP_LAUNCH puts the application in the stub's list (replies kernel pid ``LAUNCH_PID``, lists GDB pid ``LAUNCH_PID + 1``) and answers uncaught; APP_CLOSE takes it out of the list;
    STATUS names the running title (byte 94) from that list; OP_QUERY says NOT_SEEN (no frame here is ever lost). Nothing else is served:
    the other tools see no capability bit and stay on the stock route."""

    def __init__(self, stub: FakeRspStub, title_id: int) -> None:
        self.stub, self.title_id = stub, title_id
        self.frames_seen: list[int] = []
        self.home_front = False  # LF-7c1 B6: HOME is in front (a HOME press came since the launch); the APT close order is accepted only then
        self.close_refusals = 0
        super().__init__(LINK_KEY, self._scenario)

    def _hello(self, conn: scripted_link.Conn) -> None:
        flags = (1 if self.key else 0) | (8 if self.code else 0)
        hello = frames.HelloR(3, 1, 13, 4, b"\0\0\0\0", flags, 3 | (1 << CAP_APP_LAUNCH), scripted_link.NC)
        conn.send(frames.T_HELLO_R, frames.encode_hello_r(hello))

    def running(self) -> bool:
        return any(p.name == "0MCPTEST" for p in self.stub.processes)

    def _scenario(self, conn: scripted_link.Conn) -> None:
        def status(c: scripted_link.Conn, _f: frames.Frame) -> None:
            c.ok(scripted_link.status_payload(tail={"running_title": self.title_id if self.running() else 0}))

        def launch(c: scripted_link.Conn, f: frames.Frame) -> None:
            self.frames_seen.append(f.type)
            self.home_front = False  # the launched app is in front
            if not self.running():
                self.stub.processes.append(StubProcess(LAUNCH_PID + 1, "0MCPTEST"))
            c.ok(struct.pack("<BIIIH", 0, LAUNCH_PID, 0, 0, 100))  # not caught, pid, PM flags, NS result, waited ms

        def close(c: scripted_link.Conn, f: frames.Frame) -> None:
            self.frames_seen.append(f.type)
            if not self.home_front:  # as the module: with the app in front APT refuses the order (ERR NS, an APT-module result), nothing is touched
                self.close_refusals += 1
                c.err(int(frames.ErrorCode.NS), APT_REFUSED)
                return
            self.stub.processes[:] = [p for p in self.stub.processes if p.name != "0MCPTEST"]
            c.ok(struct.pack("<IIH", 0, 0, 120))  # NS result, PM result, ms until gone

        conn.serve({frames.T_STATUS: status, frames.T_APP_LAUNCH: launch, frames.T_APP_CLOSE: close,
                    frames.T_OP_QUERY: lambda c, _f: c.ok(bytes([int(frames.OpState.NOT_SEEN)]))})  # fmt: skip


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
    ftpd: ModelFtpd
    errlog: Path
    probe: Any = None  # the probe app's thread (tests/fakes/e2e_probe.py)
    link: LaunchLinkConsole | None = None  # the launch-capable link console, when asked for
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
        """The user's side: bind the server's hello in the guard window and grant 6 minutes (g, 6, Enter): n3ds_kit_save wants a 302 s lease (K10-FIX ruling 3)."""
        with anyio.fail_after(timeout):
            while self.guard.engine.latest_unbound() is None:
                await anyio.sleep(0.02)
        type_keys(self.handler, "g6\r")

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


def server_env(stub_port: int, vfile_port: int, ftp_port: int, ir_port: int, link_port: int | None = None) -> dict[str, str]:
    env = {
        "THREEDS_MCP_STATE_DIR": str(state_dir()), "THREEDS_MCP_CONFIG_DIR": str(config_dir()),
        "THREEDS_MCP_GUARD_SOCK": str(guard_socket_path()), "HOME": str(Path.home()),
        "THREEDS_MCP_ALLOW_LOOPBACK": "1", "THREEDS_MCP_IR_PORT": str(ir_port), "THREEDS_MCP_GDB_PORT": str(stub_port),
        "THREEDS_MCP_VFILE_PORT": str(vfile_port), "THREEDS_MCP_FTP_PORT": str(ftp_port),
    }  # fmt: skip
    if link_port is not None:
        env["THREEDS_MCP_LINK_PORT"] = str(link_port)
    return env


@asynccontextmanager
async def e2e_server(*, bind: bool = True, launch_link: bool = False) -> AsyncIterator[E2E]:
    """Start every fake, then the server over stdio; bind it in the guard unless told not to. ``launch_link``: also a launch-capable
    Rosalina-MCP link (``LaunchLinkConsole``) with the pairing key stored, so ``n3ds_launch`` and ``n3ds_kill`` take the link route."""
    from tests.test_guard_server import LiveGuard  # late: a test module

    vfile = FakeVFileStub({BOOT: boot_txt(), EDGES: b"1,1,A,down\n"})
    ftpd = ModelFtpd({"/3ds-mcp/testapp/boot.txt": boot_txt(), "/3ds-mcp/testapp/edges.csv": b"1,1,A,down\n"})
    vfile.dirs |= {"sdmc:/3ds-mcp/probe", PROBE_FOLDER}
    probe = E2EProbeApp(vfile.files)
    probe.start()
    ir = IrWatcher(vfile)
    stub = TickingStub()
    stub.memory[MAILBOX_ADDR] = mailbox_memory()
    link_console = None
    if launch_link:
        store_rosalina_key(LINK_KEY)
        link_console = LaunchLinkConsole(stub, TEST_TITLE_ID)
        ir.on_home = lambda: setattr(link_console, "home_front", True)  # a HOME press through the guard puts HOME in front
    errlog = state_dir().parent / "server.err"
    try:
        async with stub.serving():
            with LiveGuard(ir, guard_socket_path()) as guard:
                params = StdioServerParameters(command=sys.executable, args=["-m", "threeds_mcp", "serve"],
                                               env=server_env(stub.port, vfile.port, ftpd.port, ir.port, None if link_console is None else link_console.port), cwd=ROOT)  # fmt: skip
                with open(errlog, "w", encoding="utf-8") as err:
                    async with stdio_client(params, errlog=err) as (read, write):
                        watched = StrayWatch(read)
                        async with ClientSession(watched, write) as session:
                            await session.initialize()
                            rig = E2E(session, guard, KeyHandler(guard.engine), ir, stub, vfile, ftpd, errlog, probe, link_console)
                            if bind:
                                await rig.bind()
                            yield rig
                            # stdout carries only protocol frames: the SDK passes any other line on as an exception
                            assert not watched.stray, f"non-protocol output on the server's stdout: {watched.stray!r}"
    finally:
        if link_console is not None:
            link_console.stop()
        probe.close()
        ir.close()
        vfile.close()
        ftpd.close()
