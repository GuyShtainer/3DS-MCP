"""`3ds-mcp rosalina check`: go or no-go for the pinned Luma3DS, and the three-name report (PLAN section 3.2, step 2).

The version comes over the existing debugger route (`qXfer:osdata:read:cfwversion`, the same read
`threeds_mcp.gdb.client` does for its own gate). It is go only when the console reports exactly the pinned tag
(`LUMA_TAG` in `rosalina-mcp/pins.env`), reports the pinned commit (`LUMA_COMMIT`, first 8 hex) and says it is a
release build. The table has three columns, `Version`, `Commit hash` (`%08lx`) and `Release` (L: `gdb/xfer.c:56-75`);
all three must match, and a NO-GO names the ones that differ. With `--sd` or `--ftp` the same three fixed names as the install's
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
from threeds_mcp.rosalina import cxi, install, trialcard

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
    try:
        everything = cxi.read_pin_values(path)
    except OSError as exc:
        raise install.InstallError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    values = {key: value for key, value in everything.items() if key in ("LUMA_TAG", "LUMA_COMMIT") and value}
    if set(values) != {"LUMA_TAG", "LUMA_COMMIT"}:
        raise install.InstallError(f"{path.name} lacks LUMA_TAG or LUMA_COMMIT")
    return Pins(values["LUMA_TAG"], values["LUMA_COMMIT"])


@dataclass(frozen=True)
class CfwInfo:
    """What the console's cfwversion table reports; a field is None when the table lacks it."""

    version: str
    commit: str | None
    release: str | None


def parse_cfw_table(xml_text: str) -> CfwInfo:
    """Read the `Version`, `Commit hash` and `Release` columns; the version falls back to the older text forms."""
    columns = dict(re.findall(r'<column name="([^"]*)">([^<]*)</column>', xml_text))
    version = columns.get("Version", "").strip() or parse_cfw_version(xml_text)
    commit = columns.get("Commit hash", "").strip().lower() or None
    release = columns.get("Release", "").strip() or None
    return CfwInfo(version, commit, release)


async def read_version(host: str, port: int, connector: Connector = _tcp_connect) -> CfwInfo:
    """Connect to the console's GDB stub, read the cfwversion table, return what it reports.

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
        annexes = re.findall(r'<column name="[Tt]ype">([^<]*)</column>', await conn.osdata("", RSP_TIMEOUT_S))
        names = [a for a in annexes if "cfw" in a.lower()]
        info = parse_cfw_table(await conn.osdata(names[0], RSP_TIMEOUT_S)) if names else CfwInfo("", None, None)
    except (RspError, OSError, TimeoutError) as exc:
        raise install.InstallError(f"GDB handshake failed: {type(exc).__name__}") from exc
    finally:
        await conn.aclose()
    if not info.version:
        raise install.InstallError("could not read the Luma version from osdata")
    return info


def verdict(info: CfwInfo, pins: Pins) -> tuple[bool, str]:
    """Go only for the pinned tag, the pinned commit (8 hex) and a release build. Returns (go, one-line text)."""
    want = pins.commit[:8].lower()
    shown = f"Luma3DS {info.version} at {info.commit or 'unknown commit'} (release: {info.release or 'unknown'})"
    differs = []
    if info.version != pins.tag:
        differs.append(f"version (pinned {pins.tag})")
    if info.commit != want:
        differs.append(f"commit (pinned {want})")
    if info.release != "Yes":
        differs.append("release flag (pinned build is a release: Yes)")
    if not differs:
        return True, f"GO: {shown}"
    return False, f"NO-GO: console reports {shown}; differs: {', '.join(differs)}"


def _card_set(folder: Path, digest: str | None) -> str | None:
    """The set of the manifest in `folder` whose SHA-256 is `digest`, else None."""
    if digest is None:
        return None
    for name in install.manifest_names(folder):
        try:
            manifest = install.read_manifest(folder / name)
        except install.InstallError:
            continue
        if manifest["sha256"] == digest:
            return install.manifest_set(manifest)
    return None


def _open_trial_report(target: install.Target, found: trialcard.Found, out: TextIO) -> bool:
    """The card with an update record: what the files hold, the record's state, then the one safe move. Always False."""
    shas, unreadable = trialcard.card_shas(target)
    out.write("card:\n")
    for key, path in (("cxi", install.MODULE), ("bak", install.MODULE_BAK), ("new", install.MODULE_NEW), ("bad", install.MODULE_BAD)):
        name = path.rsplit("/", 1)[-1]
        text = "could not be read" if key in unreadable else "absent" if shas[key] is None else f"sha256 {shas[key]}"
        out.write(f"  {name}: {text}\n")
    out.write(trialcard.describe(found) + "\n")
    out.write("a module update on this card is not finished: " + trialcard.advice(found, shas, unreadable) + "\n")
    return False


def card_report(target: install.Target, out: TextIO, build_dir: Path | None = None, set_name: str | None = None) -> bool:
    """Print the three names and compare `rosalina.cxi` with the build's MANIFEST.json (or, with `set_name`, with that
    set's own manifest). Also says which set the card holds; that line never changes the result.

    Returns False (and says so) when a swap was cut or the module on the card is not the manifest's build. A manifest
    that cannot be read is said, not failed."""
    found = trialcard.read_record(target)
    if found.kind != "none":
        return _open_trial_report(target, found, out)
    states = install.three_names(target)
    out.write("card:\n" + "\n".join(install.format_names(states)) + "\n")
    if found.note:
        out.write(found.note + "\n")
    ok = True
    if install.swap_was_cut(states):
        out.write("a swap was cut; run the install again\n")
        ok = False
    by_name = {state.name: state for state in states}
    module = by_name[install.MODULE_NAME]
    folder = build_dir or install.DEFAULT_BUILD_DIR
    label = "MANIFEST.json"
    try:
        if set_name is not None:
            label = install.set_files(set_name)[1]
            if not (folder / label).exists():
                raise install.InstallError(f"no build for set {set_name} in {folder.name}/ ({label} is missing)")
        wanted = install.read_manifest(folder / label)["sha256"]
    except install.InstallError as exc:
        out.write(f"manifest: not compared ({exc})\n")
        wanted = None
        if set_name is not None:
            ok = False
    what = f"set {set_name}" if set_name is not None else label
    if wanted is not None:
        if module.sha256 is None:
            out.write("manifest: no rosalina.cxi on the card to compare\n")
        elif module.sha256 == wanted:
            number = install.read_manifest(folder / label).get("build_number")
            out.write(f"manifest: card matches {what}" + (f" (build {number})" if set_name is not None and number is not None else "") + "\n")
        else:
            out.write(f"manifest: rosalina.cxi on the card DIFFERS from {what} (another build, a drill file, or a bad card write)\n")
            ok = False
    if module.size is None and by_name[f"{install.MODULE_NAME}.new"].size is not None and by_name[f"{install.MODULE_NAME}.bad"].size is not None:
        new_set = _card_set(folder, by_name[f"{install.MODULE_NAME}.new"].sha256)
        out.write("no rosalina.cxi, but rosalina.cxi.new and rosalina.cxi.bad are there: rename rosalina.cxi.new to rosalina.cxi "
                  "if `check` names its set, else copy both files to the Mac first\n")
        out.write(f"rosalina.cxi.new is set {new_set}\n" if new_set else "rosalina.cxi.new matches no manifest\n")
        ok = False
    held = _card_set(folder, module.sha256)
    out.write(f"the card holds set {held}\n" if held else "the card's module matches no manifest\n")
    if set_name is not None and held and held != set_name:
        out.write(f"the sitting wants {set_name}\n")
    found = install.headroom_for_sha(build_dir, module.sha256)
    if found is not None:
        out.write(f"headroom of the build on the card ({found[1]}): {install.headroom_text(found[0])}; the console runs it after a reboot\n")
    else:
        out.write("headroom: not known\n")
    return ok


def run_check(
    args: object,
    out: TextIO,
    err: TextIO,
    host: str | None,
    pins: Pins | None = None,
    connector: Connector = _tcp_connect,
    ftp_factory: Callable[[str, int], ftplib.FTP] | None = None,
) -> int:
    """Entry for the CLI. Exit 0 only when the version is go and (with a card given) the card report is clean.

    With no console address and a card given, the card report is still printed; with `--sd` the console cannot be
    running from that card, so the version is "not checked" and the exit code is the card's. Without a card, or with
    `--ftp`, an unchecked version is not a go."""
    sd, ftp = getattr(args, "sd"), getattr(args, "ftp")
    build_dir = getattr(args, "build_dir", None)
    ok = True
    try:
        pins = pins or read_pins()
        if host is None:
            if sd is None and ftp is None:
                raise install.InstallError("no console address; run `3ds-mcp setup --host <ip>` or pass --host")
            out.write("version: not checked (no console address)\n")
            ok = sd is not None
        else:
            port = config.loopback_port(config.ENV_GDB_PORT, host, GDB_PORT)
            try:
                go, text = verdict(anyio.run(read_version, host, port, connector), pins)
            except install.InstallError as exc:
                go, text = False, f"NO-GO: {exc}"
            out.write(text + "\n")
            ok = go
        if sd is not None or ftp is not None:
            ok = card_report(install.open_target(sd, ftp, ftp_factory), out, build_dir, getattr(args, "set_name", None)) and ok
    except (install.InstallError, config.ConfigError) as exc:
        err.write(f"3ds-mcp: rosalina check: {exc}\n")
        return 1
    return 0 if ok else 1
