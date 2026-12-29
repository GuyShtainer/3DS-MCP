"""What the policy lets the server install or delete with nobody there (UNATTENDED-PLAN revision 4, 3.4).

No link and no ``ToolResult`` here: the title tools ask, and turn ``InstallRefused`` into their reply. Nothing is sent from here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from threeds_mcp import config
from threeds_mcp.install import scan
from threeds_mcp.install.cia import CiaError
from threeds_mcp.server import switches
from threeds_mcp.server.results import Reason
from threeds_mcp.standing.log import StandingLog, make_line
from threeds_mcp.unattended import policy as pol

_ALLOWABLE_KINDS = ("service", "svc")


class InstallRefused(Exception):
    """The policy does not let this install or delete be sent. ``reason`` is the reply's code, ``text`` its words."""

    def __init__(self, reason: Reason, text: str) -> None:
        super().__init__(text)
        self.reason = reason
        self.text = text


class InstallPolicy:
    """The policy's judgement of one install or delete, and the log line written before it is sent.

    ``load`` gives the installed policy and is asked at every use; ``log`` takes the lines; ``git`` is ``scan.vet``'s seam
    (None: the real git); ``clock`` gives the time of a log line."""

    def __init__(self, load: Callable[[], pol.Policy], log: StandingLog, git: Callable | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:  # fmt: skip
        self._load = load
        self._log = log
        self._git = git
        self._clock = clock

    def check_listed(self, app: str, title_id: int) -> pol.Title:
        """The policy's entry for ``app``, when it lists ``title_id`` for it. Raises ``InstallRefused``."""
        try:
            policy = self._load()
        except pol.PolicyError as exc:
            raise InstallRefused(Reason.POLICY_REFUSED, f"{exc.code}: {exc}") from exc
        title = policy.titles.get(app)
        if title is None:
            raise InstallRefused(Reason.NEEDS_HUMAN, "this app is not in the policy; nothing was sent")
        if f"{title_id:016X}" not in title.title_ids:  # no id is printed: it may be on the local denylist
            raise InstallRefused(Reason.NEEDS_HUMAN, "its title id is not in the policy's list for this app; nothing was sent")
        return title

    def check_scan(self, title: pol.Title, app: str, path: Path, data: bytes, repo: str | None) -> None:
        """Pass when ``data`` is the recorded build of a committed tree and the policy names every find. Blocking (git, files).

        With full control for this console, unnamed service and svc finds pass, and so does an uncommitted build when the
        app's ``install_uncommitted`` line is true; each is logged first. Every other check stays.

        ``repo`` is the manifest's ``repo`` line (relative: under the config folder). Raises ``InstallRefused``."""
        if not repo:
            raise InstallRefused(Reason.C10_UNTRACKED, f"the manifest of {app} has no repo line; nothing was sent")
        folder = Path(repo)
        folder = folder if folder.is_absolute() else config.config_dir() / folder
        uncommitted = False
        try:
            git = {"git": self._git} if self._git else {}
            try:
                vetted = scan.vet(path, folder, **git)
            except scan.Untracked:
                if not (title.install_uncommitted and self._full_control()):  # the policy is asked only when it could matter
                    raise
                if (refusal := switches.require_current("uncommitted")) is not None:  # the guard app's own switch
                    raise InstallRefused(refusal.reason, f"{refusal.text}; nothing was sent")
                vetted = scan.vet(path, folder, tracked=False, **git)  # every other check of the first read, again
                uncommitted = True
            if vetted.data != data:
                raise scan.Untracked("the file changed while it was checked")
            elf_sha = vetted.record.elf_sha256
            if elf_sha is not None and hashlib.sha256(scan.record_elf(vetted.record, folder)).hexdigest() != elf_sha:
                raise scan.Untracked("the ELF is not the recorded build")
            hits = [*vetted.hits, *scan.scan_cia_services(data)]  # the .cia's own list, whatever the file is called
        except (scan.Untracked, CiaError) as exc:
            raise InstallRefused(Reason.C10_UNTRACKED, f"{exc}; commit, build, install; nothing was sent") from exc
        passed = _judge_finds(title, hits, any_service=self._full_control)
        digest = hashlib.sha256(data).hexdigest()
        for klass, used in (("uncommitted", uncommitted), ("scan_finds", bool(passed))):
            if used:
                self.write_line(klass, digest, "n3ds_title_install", config.current_console_id(), grant="full_control")

    def _full_control(self) -> bool:
        """True when the policy gives full control for the console this call runs for. Raises ``InstallRefused``."""
        try:
            policy = self._load()
        except pol.PolicyError as exc:
            raise InstallRefused(Reason.POLICY_REFUSED, f"{exc.code}: {exc}") from exc
        return pol.allows(policy, config.current_console_id(), "full_control")

    def write_line(self, klass: str, digest: str, tool: str, console_id: str, *, grant: str = "policy") -> None:
        """Append one line to the install log and fsync it. Raises ``InstallRefused`` when it cannot be written."""
        try:
            stamp = self._clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._log.append(make_line(time=stamp, grant=grant, klass=klass, digest=digest, tool=tool, slot=console_id))
        except (OSError, ValueError) as exc:
            raise InstallRefused(Reason.NEEDS_HUMAN, "the install log could not be written; nothing was sent") from exc


def _judge_finds(title: pol.Title, hits: list[scan.Hit], *, any_service: Callable[[], bool] = lambda: False) -> list[str]:
    """Refuse a save-id find always, then any find the policy does not name (only a service or svc find can be named).

    ``any_service`` (full control; asked only when a find is unnamed) lets every service and svc find pass; those are returned."""
    if scan.refusal(hits) == scan.REASON_SECURE_VALUE:  # before the list is looked at: no list opens this one
        raise InstallRefused(Reason.C10_SECURE_VALUE, "the build can reach the save-data secure value; nothing was sent")
    finds = {f"{hit.kind} {hit.name}": hit.kind for hit in hits}
    allowable = sorted(find for find, kind in finds.items()  # what parse_policy takes in scan_ok
                       if kind in _ALLOWABLE_KINDS and pol._SCAN_FIND.fullmatch(find))  # noqa: SLF001
    unnamed = sorted(find for find in finds if find not in allowable or find not in title.scan_ok)
    full = bool(unnamed) and any_service()
    passed = [find for find in unnamed if full and finds[find] in _ALLOWABLE_KINDS]
    if len(passed) == len(unnamed):
        return passed
    unnamed = [find for find in unnamed if find not in passed]
    text = f"the scan found what the policy does not name for this app: {'; '.join(unnamed)}. Nothing was sent."
    if any(find in allowable for find in unnamed):
        text += f" To allow what can be named, put this line in the policy: scan_ok = {json.dumps(allowable)}"
    if any(find not in allowable for find in unnamed):
        others = "; ".join(find for find in unnamed if find not in allowable)
        text += f" ({others}: cannot be allowed; a person installs it at the guard window)"
    raise InstallRefused(Reason.C10_SCAN_HIT, text)


__all__ = ["InstallPolicy", "InstallRefused"]
