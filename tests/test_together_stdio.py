"""MC lane 3, pass 2: ``n3ds_together`` through the stdio server, with two fake consoles (screenshot, ls, press on each).

Per console: its own IR port, FTP server (ftpd model), GDB stub and link console (the C fake). One guard serves both.
"""

from __future__ import annotations

import json
import shutil
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client

from tests.fakes.e2e import (BOOT, E2E, ROOT, IrWatcher, TickingStub, boot_txt, calibration_toml, server_env, write_state)  # fmt: skip
from tests.fakes.files import FakeVFileStub
from tests.fakes.ftpd_model import ModelFtpd
from tests.link.conftest import KEY_HEX, Fake, fakeconsole  # noqa: F401 - the session fixture
from tests.test_guard_server import LiveGuard
from threeds_mcp.config import (ConsoleConfig, console_state_dir, guard_socket_path, state_dir, store_rosalina_key,  # fmt: skip
                                using_console, write_console_config)  # fmt: skip
from threeds_mcp.guard import KeyHandler, make_udp_sender
from threeds_mcp.ir import build_packet

KEYS = {"n1": KEY_HEX, "n2": "5a" * 32}
NAMES = {"n1": "one.bin", "n2": "two.bin"}
pytestmark = [pytest.mark.anyio, pytest.mark.real_time]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Console:
    """The fakes of one console."""

    def __init__(self, ident: str, binary) -> None:
        self.ident = ident
        self.link = Fake(binary, "--fmt", "2", "--arm", "--arm-hand", "1", key_hex=KEYS[ident])
        self.vfile = FakeVFileStub({BOOT: boot_txt()})
        self.ftpd = ModelFtpd({f"/3ds-mcp/testapp/{NAMES[ident]}": b"x", "/3ds-mcp/testapp/boot.txt": boot_txt()})
        self.ir = IrWatcher(self.vfile)
        self.stub = TickingStub()

    def close(self) -> None:
        self.link.stop()
        self.ir.close()
        self.vfile.close()
        self.ftpd.close()


async def answer_the_next(rig: E2E, key: str) -> None:
    """Answer the question that follows the one now on screen."""
    with anyio.fail_after(20):
        while (first := rig.guard.engine.active_confirm()) is None:
            await anyio.sleep(0.01)
        while rig.guard.engine.active_confirm() in (None, first):
            await anyio.sleep(0.01)
    await rig.answer(key)


def configure() -> None:
    write_state(calibration=calibration_toml(flags=()))  # no debugger: the context is a guard confirm, not a read
    with using_console("n2"):
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    other = console_state_dir("n2")
    shutil.copytree(state_dir(), other, ignore=shutil.ignore_patterns("consoles"), dirs_exist_ok=True)
    for ident, key in KEYS.items():
        store_rosalina_key(bytes.fromhex(key), ident)


def environment(first: Console, second: Console) -> dict[str, str]:
    env = server_env(first.stub.port, first.vfile.port, first.ftpd.port, first.ir.port, first.link.port)
    theirs = server_env(second.stub.port, second.vfile.port, second.ftpd.port, second.ir.port, second.link.port)
    env.update({f"{name}_N2": value for name, value in theirs.items() if name.endswith("_PORT")})
    return env


async def test_two_consoles_shoot_list_and_press_in_one_call(isolated_env, fakeconsole):  # noqa: F811
    """Red when one console's step reaches the other console, or a step of either is not OK."""
    configure()
    first, second = Console("n1", fakeconsole), Console("n2", fakeconsole)
    send, udp = make_udp_sender("127.0.0.1", second.ir.port)
    errlog = state_dir().parent / "server.err"
    try:
        async with first.stub.serving(), second.stub.serving():
            with LiveGuard(first.ir, guard_socket_path()) as guard:
                guard.engine.add_console("n2", send, "127.0.0.1", console_state_dir("n2"))
                params = StdioServerParameters(command=sys.executable, args=["-m", "tests.fakes.together_server"],
                                               env=environment(first, second), cwd=ROOT)  # fmt: skip
                with open(errlog, "w", encoding="utf-8") as err:
                    async with stdio_client(params, errlog=err) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            rig = E2E(session, guard, KeyHandler(guard.engine), first.ir, first.stub, first.vfile, first.ftpd, errlog)
                            await rig.bind()
                            for ident in KEYS:  # a fresh server holds input until a person names what is in front of each console
                                async with anyio.create_task_group() as tg:
                                    tg.start_soon(rig.answer, "y")  # "is the test app in front?"
                                    tg.start_soon(answer_the_next, rig, "y")  # "is the Rosalina menu closed?"
                                    reply = await rig.call("n3ds_context", name="test_app", console=ident)
                                assert reply.startswith("OK"), reply
                            plans = [{"console": ident, "steps": [
                                {"tool": "n3ds_screenshot", "args": {"which": "top"}},
                                {"tool": "n3ds_ls", "args": {"path": "sdmc:/3ds-mcp/testapp", "route": "ftp"}},
                                {"tool": "n3ds_press", "args": {"buttons": [button]}},
                            ]} for ident, button in (("n1", "A"), ("n2", "B"))]  # fmt: skip
                            text = await rig.call("n3ds_together", plans=plans)
                            await first.ir.quiet(0.6)
                            await second.ir.quiet(0.6)
        assert text.startswith("OK"), text + errlog.read_text()[-3000:]
        assert "n1: OK 3/3 steps" in text and "n2: OK 3/3 steps" in text, text
        consoles = json.loads(text[text.index("\n{") :])["consoles"]
        for ident, other in (("n1", "n2"), ("n2", "n1")):
            listing = json.dumps(consoles[ident]["results"][1])
            assert NAMES[ident] in listing and NAMES[other] not in listing, listing
        assert build_packet(["A"]) in first.ir.snapshot() and build_packet(["B"]) not in first.ir.snapshot()
        assert build_packet(["B"]) in second.ir.snapshot() and build_packet(["A"]) not in second.ir.snapshot()
    finally:
        udp.close()
        first.close()
        second.close()


