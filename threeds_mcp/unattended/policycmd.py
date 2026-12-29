"""``3ds-mcp policy check`` and ``policy doctor`` (UNATTENDED-PLAN revision 4, 3.3 and 3.4).

``check`` judges a draft, records the home router in it, scans each listed app, writes a checked copy into the state folder
and PRINTS the two sudo lines. ``doctor`` says what the installed file allows. Neither runs sudo, writes outside the state
folder or sends anything to a console.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TextIO

from threeds_mcp import config, consoles
from threeds_mcp.doctor import FIX, OK, CheckResult, exit_code
from threeds_mcp.install import scan
from threeds_mcp.install.cia import CiaError, read_regular
from threeds_mcp.manifests.elf import ElfError
from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir
from threeds_mcp.rosalina.ledger import LedgerError, LedgerStore
from threeds_mcp.testapp import source_folder
from threeds_mcp.unattended import policy as pol

MAX_DRAFT_BYTES = 64 * 1024
COPY_NAME = "unattended-checked.toml"
WARNING = "warning"  # a line that does not fail ``doctor``
_NO_COMMAND = "no phone command: only a banner on this Mac"
_SCAN_OK = re.compile(r"(service|svc) [!-~]{1,32}")  # the form ``parse_policy`` takes in scan_ok
_UNSAFE_IN_QUOTES = ("'", "\n", "\r")
_STALE_ELF = "the ELF is not the recorded build; commit, build, install"
_CIA_NOT_HERE = "the .cia's own service list is checked at install and is not known here"

# The second line's inner script. It holds no single quote, and the paths reach it as arguments. The hash is taken from the
# root-owned temporary file, never from the source: the source could change between a comparison and a later copy.
INSTALL_SCRIPT = (
    'src="$1"; dir="$2"; want="$3"; '
    'tmp=$(/usr/bin/mktemp "$dir/.unattended.XXXXXX") || { echo "not installed"; exit 1; }; '
    'if /bin/cp "$src" "$tmp" && sum=$(/usr/bin/shasum -a 256 "$tmp") && [ "${sum%% *}" = "$want" ] '
    '&& /usr/sbin/chown root:wheel "$tmp" && /bin/chmod 644 "$tmp" '
    f'&& /bin/mv -f "$tmp" "$dir/{pol.POLICY_PATH.name}"; '
    'then echo installed; else /bin/rm -f "$tmp"; echo "not installed"; exit 1; fi'
)


def install_lines(source: Path, digest: str) -> list[str]:
    """The two lines a person types: make root's folder, then install the copy only if root's own copy of it has ``digest``."""
    folder = pol.POLICY_PATH.parent
    return [
        f"sudo /usr/bin/install -d -o root -g wheel -m 0755 '{folder}'",
        f"sudo /bin/sh -c '{INSTALL_SCRIPT}' sh '{source}' '{folder}' {digest}",
    ]


def _write_copy(folder: Path, data: bytes) -> Path:
    """``data`` as ``folder``/the checked copy, 0600, whole or not at all."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".checked-", dir=folder)  # mkstemp makes it 0600
    try:
        with os.fdopen(handle, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, folder / COPY_NAME)
    finally:
        Path(temp).unlink(missing_ok=True)
    return folder / COPY_NAME


def _record_router(text: str, reader: Callable[[str], str]) -> str:
    """``text`` with the router lines filled, from the one router every enabled console is reached through."""
    hosts = [host for console_id in consoles.enabled_ids() if (host := consoles.host_of(console_id)) is not None]
    if not hosts:
        raise pol.PolicyError("no_console", "no enabled console has an address; pair a console first")
    macs = [reader(host) for host in hosts]
    salt = secrets.token_hex(16)
    if len({pol.gateway_hash(salt, mac) for mac in macs}) != 1:
        raise pol.PolicyError("gateway_unreadable", "the consoles are reached through different routers; is a VPN on?")
    return pol.record_gateway(text, macs[0], salt)


def _app_lines(name: str, title: pol.Title, registry: ManifestRegistry,
               git: Callable | None) -> list[str]:
    """What the scan finds in one listed app, and the scan_ok line that would name it."""
    manifest = registry.get(name)
    if manifest is None:
        return [f"App {name}: no accepted manifest; not scanned"]
    lines = [f"App {name}: manifest accepted"]
    if manifest.title_id.upper() not in title.title_ids:  # no id is printed: it may be on the local denylist
        lines.append(f"  {name}: the manifest's title id is not in the draft's title_ids; installs will be refused")
    folder = source_folder(manifest.title_id, manifest.repo)
    if not folder:
        return [*lines, "  its manifest has no repo line; not scanned"]
    repo = Path(folder)
    repo = repo if repo.is_absolute() else config.config_dir() / repo
    lines.append(f"  repo: {repo}")
    try:
        record = scan.load_record(repo)
        scan.check_tracked(record, repo, **({"git": git} if git else {}))
        elf = scan.record_elf(record, repo)
        if record.elf_sha256 is not None and hashlib.sha256(elf).hexdigest() != record.elf_sha256:
            return [*lines, f"  {_STALE_ELF}"]
        try:
            scan.check_elf_build_id(record, elf)
        except scan.Untracked:
            return [*lines, f"  {_STALE_ELF}"]
        hits = scan.scan_elf(elf)
    except scan.Untracked as exc:
        return [*lines, f"  {exc}", "  commit, build, install"]
    except ElfError as exc:
        return [*lines, f"  the ELF cannot be scanned ({exc})", "  commit, build, install"]
    lines.append(f"  {_CIA_NOT_HERE}")
    allowable = []
    for hit in hits:
        find = f"{hit.kind} {hit.name}"
        if hit.kind in ("service", "svc") and _SCAN_OK.fullmatch(find):
            allowable.append(find)
            lines.append(f"  {find}: " + ("named in scan_ok" if find in title.scan_ok else "**stops every install**"))
        else:
            lines.append(f"  {find}: cannot be allowed")
    found = {f"{hit.kind} {hit.name}" for hit in hits}
    lines += [f"  {find}: named, not found now" for find in title.scan_ok if find not in found]
    if not hits:
        lines.append(f"  no finds ({scan.SCAN_NOTE})")
    if allowable:
        lines.append(f"  to allow them, paste: scan_ok = {json.dumps(sorted(allowable))}")
    return lines


def _other_console_lines(policy: pol.Policy) -> list[str]:
    """What the other listed consoles still miss: accepted manifests are kept per console, and the scan reads the first one's."""
    enabled = consoles.enabled_ids()
    listed = enabled if policy.consoles == pol.EVERY_PAIRED else policy.consoles
    lines = []
    for console_id in (c for c in listed if c != config.ONE_CONSOLE_ID):
        if console_id not in enabled:
            lines.append(f"Console {console_id}: not set up on this Mac yet; the rules count for it once it is")
            continue
        registry = ManifestRegistry(config.console_state_dir(console_id), recipes_dir=default_recipes_dir())
        missing = [name for name in policy.titles if registry.get(name) is None]
        lines.append(f"Console {console_id}: " + (f"no accepted manifest for {', '.join(missing)}" if missing else "every app accepted"))
    return lines


@dataclass(frozen=True)
class Review:
    """What ``review`` found. When ``ok``: ``data`` is the draft with the router lines filled, ``digest`` its SHA-256,
    ``policy`` what it says and ``accepted`` the listed apps that have an accepted manifest."""

    ok: bool
    lines: tuple[str, ...]
    data: bytes = b""
    digest: str = ""
    policy: pol.Policy | None = None
    accepted: tuple[str, ...] = ()


def read_draft(path: Path) -> str:
    """The text of the draft at ``path``; raises ``PolicyError`` when it cannot be read."""
    try:
        return read_regular(path, MAX_DRAFT_BYTES).decode("utf-8")
    except (OSError, CiaError, UnicodeDecodeError) as exc:
        reason = getattr(exc, "text", None) or type(exc).__name__
        raise pol.PolicyError("unreadable", f"the draft cannot be read ({reason})") from None


def review(text: str, *, today: date, reader: Callable[[str], str] = pol.read_gateway_mac,
           registry: ManifestRegistry | None = None, git: Callable | None = None) -> Review:
    """Judge the draft ``text`` and fill in the router; nothing is written."""
    try:
        pol.check_draft(text, today=today)
        filled = _record_router(text, reader)
        policy = pol.parse_policy(filled, today=today)
    except pol.PolicyError as exc:
        return Review(False, (f"refused ({exc.code}): {exc}",))

    lines = [*pol.describe(policy), f"Ends: {policy.expires} ({pol.days_left(policy, today)} days left)"]
    if not policy.notify_command:
        lines.append(_NO_COMMAND)
    if registry is None:
        registry = ManifestRegistry(config.state_dir(), recipes_dir=default_recipes_dir())
    for name, title in policy.titles.items():
        lines += _app_lines(name, title, registry, git)
    lines += _other_console_lines(policy)
    accepted = tuple(name for name in policy.titles if registry.get(name) is not None)
    data = filled.encode("utf-8")
    return Review(True, tuple(lines), data, hashlib.sha256(data).hexdigest(), policy, accepted)


def check(path: Path, *, today: date, out: TextIO, reader: Callable[[str], str] = pol.read_gateway_mac,
          registry: ManifestRegistry | None = None, git: Callable | None = None) -> int:
    """Judge the draft at ``path``; 0 and a checked copy, or 1 and nothing written."""
    state = config.state_dir().resolve()
    if any(mark in str(state) for mark in _UNSAFE_IN_QUOTES):
        print("refused: the state folder's path holds a ' or a line break, so no install line can quote it", file=out)
        return 1
    try:
        text = read_draft(path)
    except pol.PolicyError as exc:
        print(f"refused: {exc}", file=out)
        return 1
    found = review(text, today=today, reader=reader, registry=registry, git=git)
    for line in found.lines:
        print(line, file=out)
    if not found.ok:
        return 1

    try:
        copy = _write_copy(state, found.data)
    except OSError as exc:
        print(f"refused: the checked copy cannot be written ({type(exc).__name__})", file=out)
        return 1
    print(f"\nChecked copy: {copy}\nSHA-256: {found.digest}\nNothing is installed yet. Type these two lines in a terminal:",
          file=out)
    for line in install_lines(copy, found.digest):
        print(line, file=out)
    return 0


def _running_build(console_id: str) -> int | None:
    """The module build this Mac last saw on ``console_id`` (its update ledger), or None."""
    try:
        row = LedgerStore(config.console_state_dir(console_id)).read().running
    except (LedgerError, OSError, ValueError):
        return None
    return None if row is None else row.build


def _proof_checks(policy: pol.Policy) -> list[CheckResult]:
    enabled = consoles.enabled_ids()
    results = []
    for console_id in (c for c in enabled if c in policy.proofs.consoles and pol.covers(policy, c, enabled)):
        name = f"proof rows on {console_id}"
        build = _running_build(console_id)
        if build is None:
            results.append(CheckResult(name, "not checked", "the running build is not known on this Mac"))
            continue
        other = pol.proofs_on_other_build(policy, build)
        if other:
            results.append(CheckResult(name, WARNING, f"warning: {', '.join(other)} passed on another build than {build}"))
        else:
            results.append(CheckResult(name, OK))
    return results or [CheckResult("proof rows", "not checked", "no enabled console that the rows count for")]


def doctor(*, today: date, out: TextIO, fs: object = pol.REAL_FS) -> int:
    """What the installed file allows. 0, or 1 when it is refused."""
    try:
        policy = pol.load_installed(today=today, fs=fs)
    except pol.PolicyError as exc:
        results = [CheckResult("installed policy", FIX, f"refused ({exc.code}): {exc}")]
    else:
        for line in pol.describe(policy):
            print(line, file=out)
        left = pol.days_left(policy, today)
        results = [CheckResult("installed policy", OK)]
        if pol.warns(policy, today):
            results.append(CheckResult("days left", WARNING, f"warning: {left} days left; check and install a new file"))
        else:
            results.append(CheckResult("days left", OK, str(left)))
        if policy.notify_command:
            results.append(CheckResult("phone command", OK))
        else:
            results.append(CheckResult("phone command", WARNING, f"warning: {_NO_COMMAND}"))
        results += _proof_checks(policy)
    for result in results:
        print(result.line(), file=out)
    return exit_code(results)


__all__ = ["COPY_NAME", "INSTALL_SCRIPT", "MAX_DRAFT_BYTES", "Review", "check", "doctor", "install_lines", "read_draft",
           "review"]
