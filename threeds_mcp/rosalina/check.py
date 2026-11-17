"""`3ds-mcp rosalina check`: go or no-go for the pinned Luma3DS, and the three-name report (PLAN section 3.2, step 2).

The version comes over the existing debugger route (`qXfer:osdata:read:cfwversion`, the same read
`threeds_mcp.gdb.client` does for its own gate). It is go only when the console reports exactly the pinned tag
(`LUMA_TAG` in `rosalina-mcp/pins.env`, commit `LUMA_COMMIT`). The table carries a version string, not a commit, so a
development build (a tag with a suffix) is a no-go. With `--sd` or `--ftp` the same three fixed names as the install's
last step are reported, and "`.new` and `.bak` there, no `.cxi`" is reported as a cut swap.
"""

from __future__ import annotations

import ftplib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import anyio

from threeds_mcp import config
from threeds_mcp.gdb.client import GDB_PORT, _tcp_connect
from threeds_mcp.gdb.rsp import RspError, RspStream, parse_cfw_version
from threeds_mcp.rosalina import install

PINS_FILE = install.PROJECT_ROOT / "rosalina-mcp" / "pins.env"
RSP_TIMEOUT_S = 5.0

Connector = Callable[[str, int], Awaitable[object]]


@dataclass(frozen=True)
class Pins:
    """The Luma3DS release the fork is built on."""

    tag: str
    commit: str


def read_pins(path: Path = PINS_FILE) -> Pins:
    """Read `LUMA_TAG` and `LUMA_COMMIT` from the KEY=VALUE lines of `pins.env`."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise install.InstallError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    for line in text.splitlines():
        match = re.match(r"^(LUMA_TAG|LUMA_COMMIT)=(\S+)", line)
        if match:
            values[match.group(1)] = match.group(2)
    if set(values) != {"LUMA_TAG", "LUMA_COMMIT"}:
        raise install.InstallError(f"{path.name} lacks LUMA_TAG or LUMA_COMMIT")
    return Pins(values["LUMA_TAG"], values["LUMA_COMMIT"])


async def read_version(host: str, port: int, connector: Connector = _tcp_connect) -> str:
    """Connect to the console's GDB stub, read the cfwversion table, return the version text.

    Raises `install.InstallError` with a short reason when the debugger is off, a process is selected, or the
    version cannot be read. Always closes the connection.
    """
    try:
        with anyio.fail_after(RSP_TIMEOUT_S):
            raw = await connector(host, port)
    except ConnectionRefusedError:
        raise install.InstallError("the debugger is off (nothing listens on the GDB port); turn it on in Rosalina's menu") from None
    except (OSError, TimeoutError) as exc:
        raise install.InstallError(f"cannot connect to the GDB port: {type(exc).__name__}") from exc
    conn = RspStream(raw)  # type: ignore[arg-type]
    try:
        if await conn.transact("?", RSP_TIMEOUT_S) != b"W00":
            raise install.InstallError("a process is selected in Rosalina's debugger; leave it and call again")
        await conn.transact("qSupported:multiprocess+;swbreak+;vContSupported+", RSP_TIMEOUT_S)
        if await conn.transact("!", RSP_TIMEOUT_S) != b"OK":
            raise install.InstallError("the debugger refused extended mode")
        annexes = re.findall(r'<column name="type">([^<]*)</column>', await conn.osdata("", RSP_TIMEOUT_S))
        names = [a for a in annexes if "cfw" in a.lower()]
        version = parse_cfw_version(await conn.osdata(names[0], RSP_TIMEOUT_S)) if names else ""
    except (RspError, OSError, TimeoutError) as exc:
        raise install.InstallError(f"GDB handshake failed: {type(exc).__name__}") from exc
    finally:
        await conn.aclose()
    if not version:
        raise install.InstallError("could not read the Luma version from osdata")
    return version


def verdict(version: str, pins: Pins) -> tuple[bool, str]:
    """Go only for exactly the pinned tag. Returns (go, one-line text)."""
    if version == pins.tag:
        return True, f"GO: Luma3DS {version} (pinned {pins.tag} at {pins.commit[:8]})"
    return False, f"NO-GO: console reports Luma3DS {version}; this build is for {pins.tag} at {pins.commit[:8]}"


def card_report(target: install.Target, out: TextIO) -> bool:
    """Print the three names; return False (and say so) when a swap was cut."""
    states = install.three_names(target)
    out.write("card:\n" + "\n".join(install.format_names(states)) + "\n")
    if install.swap_was_cut(states):
        out.write("a swap was cut; run the install again\n")
        return False
    return True


def run_check(
    args: object,
    out: TextIO,
    err: TextIO,
    host: str | None,
    pins: Pins | None = None,
    connector: Connector = _tcp_connect,
    ftp_factory: Callable[[str, int], ftplib.FTP] | None = None,
) -> int:
    """Entry for the CLI. Exit 0 only when the version is go and (with a card given) no swap was cut."""
    sd, ftp = getattr(args, "sd"), getattr(args, "ftp")
    ok = True
    try:
        pins = pins or read_pins()
        if host is None:
            raise install.InstallError("no console address; run `3ds-mcp setup --host <ip>` or pass --host")
        port = config.loopback_port(config.ENV_GDB_PORT, host, GDB_PORT)
        try:
            go, text = verdict(anyio.run(read_version, host, port, connector), pins)
        except install.InstallError as exc:
            go, text = False, f"NO-GO: {exc}"
        out.write(text + "\n")
        ok = go
        if sd is not None or ftp is not None:
            ok = card_report(install.open_target(sd, ftp, ftp_factory), out) and ok
    except (install.InstallError, config.ConfigError) as exc:
        err.write(f"3ds-mcp: rosalina check: {exc}\n")
        return 1
    return 0 if ok else 1
