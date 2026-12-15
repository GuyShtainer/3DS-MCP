"""``3ds-mcp doctor``: one read-only line per setup check (KIT-PLAN 2.K16, R11).

Two halves. ``gather`` reads everything once (one link session, the accepted manifests, the build records, one TCP connect) into a
``Facts`` record; each ``check_*`` function is pure over ``Facts`` and returns a ``CheckResult``: ``ok``, the fix line, or
``not checked: <why>`` when no read path exists yet (never a guess). Nothing here arms, launches, writes a file or changes the
console: the link calls are STATUS, GRANT_LIST and TITLE_LIST, and the TCP connect sends nothing.

A fix line is the ``FIX_LINES`` text of the matching ``Reason`` when there is one, except where the doctor has a concrete command
(``concrete=True``: ``3ds-mcp pair``, the module install), which wins and ends with the reason name; no reason is added here.
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from threeds_mcp.link import armstate, frames
from threeds_mcp.link import client as link
from threeds_mcp.link.client import HelloR, LinkTarget
from threeds_mcp.link.detect import CAP_ARM, CAP_GRANTS, CAP_TITLE_LIST
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.server.fixlines import FIX_LINES
from threeds_mcp.server.results import Reason

OK: Final = "ok"
FIX: Final = "fix"
NOT_CHECKED: Final = "not checked"
LINK_BUDGET_S: Final = 20.0  # the whole link session: every wait of it ends by then (``Link.set_limit``)
NETLOADER_PORT: Final = 17491
TCP_BUDGET_S: Final = 2.0
PROBE_LINK_ROOT: Final = "/3ds-mcp/probe"  # the probe folders as the link names them
BOOT_CAP_BYTES: Final = 65536
BOOT_READ_S: Final = 5.0


@dataclass(frozen=True)
class CheckResult:
    """One doctor line. ``status`` is ``ok``, ``fix`` (``text`` is the fix line) or ``not checked`` (``text`` is why)."""

    name: str
    status: str
    text: str = ""

    @property
    def ok(self) -> bool:
        return self.status == OK

    def line(self) -> str:
        if self.status == OK:
            return f"{self.name}: ok" + (f" ({self.text})" if self.text else "")
        if self.status == NOT_CHECKED:
            return f"{self.name}: not checked: {self.text}"
        return f"{self.name}: {self.text}"


def _ok(name: str, note: str = "") -> CheckResult:
    return CheckResult(name, OK, note)


def _fix(name: str, reason: Reason | None, fallback: str, detail: str = "", *, concrete: bool = False) -> CheckResult:
    """The fix line of ``reason`` (the ``FIX_LINES`` text) when it has one, else ``fallback``; ``detail`` leads.

    ``concrete``: ``fallback`` names a command to run (K16-FIXA M4), so it wins over the generic line, and the reason's
    name ends it ("then ask again" of a tool result is odd in a CLI)."""
    entry = FIX_LINES.get(reason) if reason is not None else None
    if concrete:
        line = f"{fallback} ({reason.value})" if reason is not None else fallback
    else:
        line = entry[0] if entry is not None else fallback
    return CheckResult(name, FIX, f"{detail}. {line}" if detail else line)


def _not_checked(name: str, why: str) -> CheckResult:
    return CheckResult(name, NOT_CHECKED, why)


@dataclass(frozen=True)
class ReadFail:
    """A read that did not come back: the ``Settled`` code and message of the link layer."""

    code: str
    message: str = ""


@dataclass(frozen=True)
class ConsoleFacts:
    """What one link session read. ``failure`` is set when the session could not be opened; the rest is then None."""

    key_stored: bool = False
    host_known: bool = False
    failure: ReadFail | None = None
    hello: HelloR | None = None
    status: frames.Status | None = None
    grants: tuple[str, ...] | None = None
    grants_failure: ReadFail | None = None
    titles: tuple[frames.TitleEntry, ...] | None = None
    titles_failure: ReadFail | None = None
    boot_blocks: tuple[tuple[str, str | None], ...] = ()  # (manifest name, boot.txt text or None when unreadable)

    @property
    def session(self) -> bool:
        """True when a session was opened and STATUS was read."""
        return self.status is not None and self.hello is not None


@dataclass(frozen=True)
class ProjectFacts:
    """One accepted manifest's project: its build record, whether git vouches for it, and the ELF's own build id."""

    name: str
    record_error: str = ""  # why there is no usable build record (empty: there is one)
    tracked_error: str = ""  # why git does not vouch for the record's commit
    record_build_id: str = ""
    elf_error: str = ""  # why the ELF the record names could not be read
    elf_build_id: str = ""


@dataclass(frozen=True)
class Facts:
    """Everything the checks read, once."""

    console: ConsoleFacts = field(default_factory=ConsoleFacts)
    projects: tuple[ProjectFacts, ...] = ()
    manifests_accepted: int = 0
    host_title_ids: tuple[int, ...] = ()  # accepted manifests of kind hbldr_host
    kit_title_id: int | None = None
    reviewed_count: int = 0  # lines of kitapp/REVIEWED-HASHES.txt that parse
    review_faults: tuple[str, ...] = ()
    catch_default: bool = False
    netloader: str = "no_host"  # open | closed | no_host
    kit_manifest: bool = True  # an accepted manifest names the kit title (False: the kit is not set up)
    kit_process_name: str | None = None  # that manifest's process_name (None: no such manifest)


# ------------------------------------------------------------------------------------------------------------- the checks
def _needs_session(name: str, facts: Facts) -> CheckResult | None:
    if facts.console.session:
        return None
    return _not_checked(name, "no link session (see the pairing and link lines)")


BUSY_WHY = "server running: it holds the console's control role; stop the server, then run the doctor"


def check_pairing(facts: Facts) -> CheckResult:
    con = facts.console
    if not con.key_stored:
        return _fix("pairing", Reason.LINK_NOT_PAIRED, "Pair this Mac with the console: 3ds-mcp pair <console-ip> <code>.", "no link key is stored", concrete=True)
    if not con.host_known:
        return _fix("pairing", None, "Write the console's address with 3ds-mcp setup --host <ip> (the MCP page shows it).", "no console address is set")
    if con.failure is not None and con.failure.code in ("not_paired", "bad_key"):
        return _fix("pairing", Reason.LINK_NOT_PAIRED if con.failure.code == "not_paired" else Reason.LINK_BAD_KEY,
                    "Pair again: 3ds-mcp pair <console-ip> <code> --replace.", "the console does not accept this Mac's key", concrete=True)
    if con.failure is not None and con.failure.code == "busy":
        return _not_checked("pairing", BUSY_WHY)
    if con.hello is None:
        return _not_checked("pairing", "a key is stored, but the console did not answer, so its side is unread")
    return _ok("pairing")


def check_link(facts: Facts) -> CheckResult:
    con = facts.console
    if not con.key_stored or not con.host_known:
        return _not_checked("link", "no paired console to connect to")
    if con.failure is not None:
        if con.failure.code == "inert":
            return _fix("link", Reason.LINK_INERT, "Install the module build that matches this Luma (3ds-mcp rosalina check).", "the module is inert", concrete=True)
        if con.failure.code in ("not_paired", "bad_key"):
            return _not_checked("link", "pairing failed first (see the pairing line)")
        if con.failure.code == "busy":
            return _not_checked("link", BUSY_WHY)  # a running server holds the role: not a dead console, and not a fix
        return _fix("link", Reason.LINK_UNREACHABLE,
                    "Switch the console on with Wi-Fi up and start the Rosalina-MCP link from the Rosalina menu.", f"no link ({con.failure.code})",
                    concrete=True)
    if con.status is None:
        return _fix("link", Reason.LINK_LOST, "Run the doctor again once the console's link is up.", "STATUS did not come back", concrete=True)
    return _ok("link")


def check_input_debugger(facts: Facts) -> CheckResult:
    name = "input and debugger"
    if (skip := _needs_session(name, facts)) is not None:
        return skip
    hello, status = facts.console.hello, facts.console.status
    assert hello is not None and status is not None
    if not hello.caps & (1 << CAP_ARM):
        return _fix(name, Reason.LINK_UNSUPPORTED, "Install a module build that has the arm command (3ds-mcp rosalina update).", "this module build cannot arm services", concrete=True)
    if status.input_arm is None or status.debugger_arm is None:
        return _not_checked(name, "the console's STATUS does not carry (or could not read) the two arm bytes")
    if status.low_memory is not None:
        return CheckResult(name, FIX, armstate.LOW_MEMORY_FIX)
    return _ok(name, "both can be armed by the link")


def check_grants(facts: Facts) -> CheckResult:
    name = "grants"
    if (skip := _needs_session(name, facts)) is not None:
        return skip
    hello = facts.console.hello
    assert hello is not None
    if not hello.caps & (1 << CAP_GRANTS):
        return _fix(name, Reason.LINK_UNSUPPORTED, "Install a module build that has the grants commands (3ds-mcp rosalina update).", "this module build has no grants", concrete=True)
    if facts.console.grants is None:
        why = facts.console.grants_failure.code if facts.console.grants_failure else "unread"
        return _fix(name, Reason.LINK_LOST, "Run the doctor again once the link is steady (3ds-mcp grants list shows the list).", f"the grant list could not be read ({why})", concrete=True)
    count = len(facts.console.grants)
    return _ok(name, f"{count} folder{'s' if count != 1 else ''} granted besides /3ds-mcp and /3ds")


def check_elf_build_ids(facts: Facts) -> CheckResult:
    name = "manifest ELFs"
    if not facts.projects:
        return _not_checked(name, "no accepted manifest names a project repo")
    bad: list[str] = []
    for project in facts.projects:
        if project.record_error:
            bad.append(f"{project.name}: {project.record_error}")
        elif project.elf_error:
            bad.append(f"{project.name}: {project.elf_error}")
        elif project.elf_build_id != project.record_build_id:
            bad.append(f"{project.name}: the ELF's build id differs from its build record")
    if bad:
        return _fix(name, Reason.ELF_MISMATCH, "Build the app again and accept its manifest.", "; ".join(bad))
    return _ok(name, f"{len(facts.projects)} matched")


def check_helper_abi(facts: Facts) -> CheckResult:
    """The probe ABI each probe app's boot block (``3ds-mcp/probe/<folder>/boot.txt``) names, as of its last boot (a read, no start)."""
    from threeds_mcp.appprobe.transport_memory import boot_fields  # noqa: PLC0415 - late: keeps `doctor` imports light

    name = "helper ABI minor"
    if (skip := _needs_session(name, facts)) is not None:
        return skip
    blocks = facts.console.boot_blocks
    if not blocks:
        return _not_checked(name, "no accepted manifest names a probe app; the live minor is in a running app's mailbox")
    found = []
    for folder, text in blocks:
        abi = boot_fields(text).get("mcpprobe_abi", "") if text is not None else ""
        found.append(f"{folder} {abi}" if abi else f"{folder} unread")
    if all(item.endswith(" unread") for item in found):
        return _not_checked(name, "no probe boot block could be read (" + ", ".join(found) + "); the live minor is in a running app's mailbox")
    return _ok(name, "as of the last boot: " + ", ".join(found))


KIT_PROCESS_NAME: Final = "3DS-MCP"  # the kit app's exheader codeset name, as osdata lists it (trailing blank stripped)


def check_kit_app(facts: Facts) -> CheckResult:
    name = "kit app"
    if not facts.kit_manifest:
        return _ok(name, "kit not set up: no accepted manifest names the kit title; nothing to check unless you use the kit")
    if facts.kit_process_name is not None and process_key(facts.kit_process_name) != process_key(KIT_PROCESS_NAME):
        return _fix(name, None, f'Set process_name = "{KIT_PROCESS_NAME}" in the kit manifest (the console lists the first 8 characters '
                    "of the built title, not the menu name)", f'the kit manifest says process_name = "{facts.kit_process_name}"', concrete=True)
    if facts.reviewed_count == 0 or facts.review_faults:
        detail = "; ".join(facts.review_faults) if facts.review_faults else "kitapp/REVIEWED-HASHES.txt holds no reviewed build"
        return _fix(name, Reason.KIT_HASH_UNREVIEWED, "Install the kit app build the security review passed.", detail)
    if (skip := _needs_session(name, facts)) is not None:
        return skip
    titles = facts.console.titles
    if titles is None:
        return _not_checked(name, "the title list could not be read")
    if facts.kit_title_id is None or facts.kit_title_id not in {t.title_id for t in titles}:
        return _fix(name, Reason.KIT_ABSENT, "Install the kit app (the hand setup page).", "the kit app is not among the SD titles")
    return _not_checked(name, "installed, and reviewed hashes exist; the installed build's hash and the protect list have no read path over the link")


def check_kit_allow(facts: Facts) -> CheckResult:
    return _not_checked("kit-allow.txt", "it sits under /luma/mcp, which the console's wall never lets the link read")


def check_kit_switches(facts: Facts) -> CheckResult:
    return _not_checked("plugin loader and game patching", "only the kit app reports them, and starting it is not read-only")


def check_c10_scan(facts: Facts) -> CheckResult:
    name = "C10 scan"
    if not facts.projects:
        return _not_checked(name, "no accepted manifest names a project repo")
    bad = [f"{p.name}: {p.record_error or p.tracked_error}" for p in facts.projects if p.record_error or p.tracked_error]
    if bad:
        return _fix(name, Reason.C10_UNTRACKED, "Build it from a clean, committed tree of a manifest project (build-record.json).", "; ".join(bad))
    return _ok(name, f"{len(facts.projects)} build record{'s' if len(facts.projects) != 1 else ''} clean and tracked")


def check_catch_default(facts: Facts) -> CheckResult:
    state = "on" if facts.catch_default else "off (catch=true opts in)"
    return _ok("catch default", state)


def check_netloader(facts: Facts) -> CheckResult:
    name = "3dslink route"
    if facts.netloader == "open":
        return _ok(name, "the netloader answers")
    if facts.netloader == "closed":
        return _not_checked(name, "the netloader is not open; open it with Y in the Homebrew Menu when you want route=3dslink")
    return _not_checked(name, "no console address to connect to")


def check_host_title(facts: Facts) -> CheckResult:
    name = "hbldr_host title"
    if not facts.host_title_ids:
        return _not_checked(name, "route hbldr is not wired (not_built) and no hbldr_host manifest is accepted; the 3dslink route needs neither")
    if (skip := _needs_session(name, facts)) is not None:
        return skip
    if facts.console.titles is None:
        return _not_checked(name, "the title list could not be read")
    installed = {t.title_id for t in facts.console.titles}
    if not all(tid in installed for tid in facts.host_title_ids):
        return _fix(name, None, "Install the loader's host title on the SD card (the hand setup page).", "it is not among the SD titles")
    return _ok(name)


CHECKS: Final[tuple[Callable[[Facts], CheckResult], ...]] = (
    check_pairing, check_link, check_input_debugger, check_grants, check_elf_build_ids, check_helper_abi, check_kit_app,
    check_kit_allow, check_kit_switches, check_c10_scan, check_catch_default, check_netloader, check_host_title,
)


def run_checks(facts: Facts) -> list[CheckResult]:
    """Every check over ``facts``, in order."""
    return [check(facts) for check in CHECKS]


def exit_code(results: Sequence[CheckResult]) -> int:
    """0 when no check names a fix, else 1. A line that is ``not checked`` has no fix to give and does not fail the run."""
    return 1 if any(r.status == FIX for r in results) else 0


# ------------------------------------------------------------------------------------------------------------- the reads
def _fail(settled: link.Settled) -> ReadFail:
    return ReadFail(settled.code, settled.message)


def _read_boot_blocks(lk: link.Link, folders: Sequence[tuple[str, str]]) -> tuple[tuple[str, str | None], ...]:
    """The boot file of each (probe folder, manifest name), read whole (a read-only link file read); None for one that cannot be
    read. The result is labelled by the manifest name, never by the folder (the process name)."""
    from threeds_mcp.link.fsops import FsOps  # noqa: PLC0415

    ops = FsOps(lk)
    out: list[tuple[str, str | None]] = []
    for folder, label in folders:
        got = ops.get(f"{PROBE_LINK_ROOT}/{folder}/boot.txt", BOOT_CAP_BYTES, BOOT_READ_S)
        out.append((label, bytes(got.value).decode(errors="replace") if got.kind is link.ResultKind.OK else None))  # type: ignore[arg-type]
    return tuple(out)


def read_console(target: LinkTarget | None, *, link_factory: Callable[[LinkTarget], link.Link] | None = None,
                 key_stored: bool = False, host_known: bool = False, probe_folders: Sequence[tuple[str, str]] = ()) -> ConsoleFacts:
    """One link session: HELLO and STATUS, GRANT_LIST, TITLE_LIST. Every wait ends by ``LINK_BUDGET_S``; nothing is sent
    that changes the console."""
    base = ConsoleFacts(key_stored=key_stored, host_known=host_known)
    if target is None:
        return base
    make = link_factory or (lambda t: link.Link(t))
    with make(target) as lk:
        lk.set_limit(lk.clock.now() + LINK_BUDGET_S)
        first = lk.read_only(frames.ROLE_CONTROL, lambda c: (c.hello, c.status_info()))
        if first.kind is not link.ResultKind.OK:
            return ConsoleFacts(key_stored, host_known, failure=_fail(first))
        hello, status = first.value  # type: ignore[misc]
        grants = lk.read_only(frames.ROLE_CONTROL, lambda c: frames.decode_grant_list(c.call_s(frames.T_GRANT_LIST, b"")))
        titles = None
        titles_failure = None
        if hello.caps & (1 << CAP_TITLE_LIST):
            from threeds_mcp.install.link_install import LinkTitles  # noqa: PLC0415 - late: keeps `doctor` imports light

            got = LinkTitles(lk).list(LINK_BUDGET_S)
            if got.kind is link.ResultKind.OK:
                titles = tuple(got.value.entries)  # type: ignore[union-attr]
            else:
                titles_failure = _fail(got)
        boots = _read_boot_blocks(lk, probe_folders)
        return ConsoleFacts(
            key_stored, host_known, None, hello, status,
            tuple(grants.value) if grants.kind is link.ResultKind.OK else None,  # type: ignore[arg-type]
            None if grants.kind is link.ResultKind.OK else _fail(grants), titles, titles_failure, boots,
        )


def tcp_open(host: str, port: int, timeout_s: float = TCP_BUDGET_S) -> bool:
    """True when a TCP connect succeeds; nothing is sent, the socket is closed at once."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def read_project(name: str, repo: Path, *, git: Callable[..., object] | None = None) -> ProjectFacts:
    """The build record of ``repo``, whether git vouches for it, and the ELF's build id (read-only; ``git`` is the scan's seam)."""
    from threeds_mcp.install import scan  # noqa: PLC0415

    try:
        record = scan.load_record(repo)
    except scan.Untracked as exc:
        return ProjectFacts(name, record_error=str(exc))
    tracked = ""
    try:
        scan.check_tracked(record, repo, **({"git": git} if git else {}))  # type: ignore[arg-type]
    except scan.Untracked as exc:
        tracked = str(exc)
    try:
        found = scan.elf_build_id(scan.record_elf(record, repo)) or ""
    except scan.Untracked as exc:
        return ProjectFacts(name, tracked_error=tracked, record_build_id=record.build_id, elf_error=str(exc))
    return ProjectFacts(name, tracked_error=tracked, record_build_id=record.build_id, elf_build_id=found,
                        elf_error="" if found else "the ELF holds no build id")


def gather(host_override: str | None = None) -> Facts:
    """Read the real world: config, the link, the manifests, the review file, the netloader port."""
    from threeds_mcp.config import ConfigError, config_dir, read_console_config, read_rosalina_key, state_dir, validate_host  # noqa: PLC0415
    from threeds_mcp.gdb.catch import CATCH_DEFAULT  # noqa: PLC0415
    from threeds_mcp.install import kit_guard  # noqa: PLC0415
    from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir  # noqa: PLC0415
    from threeds_mcp.manifests.schema import HOST_KIND  # noqa: PLC0415

    try:
        key = read_rosalina_key()
    except ConfigError:
        key = None
    try:
        host = validate_host(host_override) if host_override else read_console_config().host
    except ConfigError:
        host = None
    target = None if key is None or host is None else LinkTarget(host, key)
    where = state_dir()
    registry = ManifestRegistry(where, recipes_dir=default_recipes_dir(), elf_dirs=[where / "elf"])
    accepted = [e.model for e in registry.report() if e.status == "accepted" and e.model is not None]
    folders = tuple(dict.fromkeys((m.process_name[:8], m.name) for m in accepted if m.probe and m.process_name))
    console = read_console(target, key_stored=key is not None, host_known=host is not None, probe_folders=folders)
    base = config_dir()
    projects = tuple(read_project(m.name, Path(m.repo) if Path(m.repo).is_absolute() else base / m.repo)
                     for m in accepted if m.repo and m.kind != HOST_KIND)
    hosts = tuple(int(m.title_id, 16) for m in accepted if m.kind == HOST_KIND)
    try:
        rows = kit_guard.parse_lines(kit_guard.HASHES_FILE.read_text(encoding="ascii"))
    except (OSError, ValueError):
        rows = []
    netloader = "no_host" if host is None else ("open" if tcp_open(host, NETLOADER_PORT) else "closed")
    kit = next((m for m in accepted if m.title_id and int(m.title_id, 16) == kit_guard.KIT_TITLE_ID), None)
    return Facts(console, projects, len(accepted), hosts, kit_guard.KIT_TITLE_ID, len(rows),
                 tuple(kit_guard.check_review_files(rows)), CATCH_DEFAULT, netloader, kit is not None,
                 kit.process_name if kit is not None else None)


__all__ = ["CHECKS", "CheckResult", "ConsoleFacts", "Facts", "ProjectFacts", "ReadFail", "check_pairing", "exit_code", "gather", "run_checks"]
