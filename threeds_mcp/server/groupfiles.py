"""L2, the group files (MULTI-CONSOLE 2.5, 3.1; R2-S7, S2, R2-N8): ``<state>/groups/<gid>.json``.

A group run writes this file (members, opened at, the session, a state) with fsync and rename BEFORE any member's run opens or any lock is
pinned. While it exists the group is open: every member's gate treats "another member latched, or away past due" as a latch of its own
(``GroupBook.latch_for``, derived on every call, so a restart rebuilds it from the files). The pending record each member also gets is a
mirror for the guard's list, never the source. Only ``n3ds_run_end`` deletes the file, last.

A server that starts finding a group of another session marks it ``unproven`` ("server restarted"): its member runs were left open by the
dead server and end UNPROVEN. It stays open; its pins and derived latch hold while a member is latched or away.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threeds_mcp import consoles
from threeds_mcp.config import console_state_dir, state_dir, validate_console_id
from threeds_mcp.server.latchfiles import write_pending
from threeds_mcp.server.poweroff import POWER_FILE
from threeds_mcp.server.releaserecord import RELEASE_FILE

LOG = logging.getLogger("threeds_mcp.server")

OPEN = "open"
UNPROVEN = "unproven"
STATES = (OPEN, UNPROVEN)
RESTARTED = "server restarted"
_GID = re.compile(r"[a-z0-9][a-z0-9-]{3,39}")
_SEQ = 0


class GroupUnreadable(Exception):
    """A group file that cannot be trusted."""


@dataclass(frozen=True)
class GroupFile:
    gid: str
    members: tuple[str, ...]
    opened: float
    session: str
    state: str = OPEN
    note: str = ""


def groups_dir(root: Path | None = None) -> Path:
    return (root or state_dir()) / consoles.GROUPS_FOLDER


def new_gid(now: float | None = None) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now if now is not None else time.time()))
    return f"g-{stamp}-{secrets.token_hex(2)}"


def valid_gid(gid: object) -> bool:
    return isinstance(gid, str) and _GID.fullmatch(gid) is not None


def write_group(group: GroupFile, root: Path | None = None) -> None:
    """Write atomically (a temp name unique to the writer, fsync, rename). Raises ``OSError``: the caller opens nothing then."""
    global _SEQ  # noqa: PLW0603 - a counter so two writes of one thread never share a name
    if not valid_gid(group.gid):
        raise ValueError(f"bad group id {group.gid!r}")
    _SEQ += 1
    folder = groups_dir(root)
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f"{group.gid}.json.{os.getpid()}.{threading.get_ident()}.{_SEQ}.tmp"
    body = {"gid": group.gid, "members": list(group.members), "opened": group.opened, "session": group.session, "state": group.state,
            "note": group.note}  # fmt: skip
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, folder / f"{group.gid}.json")
        _fsync_dir(folder)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def _fsync_dir(folder: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read_group(path: Path) -> GroupFile:
    """The group in ``path``; ``GroupUnreadable`` when it cannot be trusted (a symlink, bad JSON, a wrong key or id)."""
    try:
        if path.is_symlink():
            raise GroupUnreadable("a symlink")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise GroupUnreadable(type(exc).__name__) from exc
    try:
        gid, members, opened, session, state = data["gid"], data["members"], data["opened"], data["session"], data["state"]
        note = data.get("note", "")
        ok = (valid_gid(gid) and gid == path.stem and isinstance(members, list) and len(members) >= 2 and isinstance(session, str)
              and isinstance(opened, (int, float)) and not isinstance(opened, bool) and state in STATES and isinstance(note, str))
        if ok:
            for member in members:
                validate_console_id(member)
    except (KeyError, TypeError, ValueError) as exc:
        raise GroupUnreadable("wrong field") from exc
    if not ok:
        raise GroupUnreadable("wrong field")
    return GroupFile(gid, tuple(members), float(opened), session, state, note)


def list_groups(root: Path | None = None) -> tuple[list[GroupFile], list[str]]:
    """Every readable group file, and the names of the unreadable ones."""
    good: list[GroupFile] = []
    bad: list[str] = []
    folder = groups_dir(root)
    try:
        names = sorted(e.name for e in os.scandir(folder) if e.name.endswith(".json"))
    except FileNotFoundError:
        names = []
    except OSError as exc:  # N-R1: an unlistable folder hides every group; fail closed like a torn file
        return good, [f"{folder.name}/: unreadable ({exc.strerror or exc})"]
    for path in (folder / n for n in names):
        try:
            good.append(read_group(path))
        except GroupUnreadable as exc:
            bad.append(f"{path.name}: {exc}")
    return good, bad


def get_group(gid: str, root: Path | None = None) -> GroupFile | None:
    if not valid_gid(gid):
        return None
    try:
        return read_group(groups_dir(root) / f"{gid}.json")
    except GroupUnreadable:
        return None


def delete_group(gid: str, root: Path | None = None) -> None:
    if valid_gid(gid):
        (groups_dir(root) / f"{gid}.json").unlink(missing_ok=True)
        _fsync_dir(groups_dir(root))


def groups_of(console_id: str, root: Path | None = None) -> list[GroupFile]:
    return [g for g in list_groups(root)[0] if console_id in g.members]


def mark_restarted(root: Path | None, session: str) -> list[str]:
    """At start: a group another session opened is marked ``unproven`` ("server restarted"), written with fsync and rename; it stays open.
    Returns the gids marked now."""
    marked: list[str] = []
    for group in list_groups(root)[0]:
        if group.session == session or group.state == UNPROVEN:
            continue
        write_group(GroupFile(group.gid, group.members, group.opened, group.session, UNPROVEN, RESTARTED), root)
        marked.append(group.gid)
    return marked


def pin_of(console_id: str, directory: Path, root: Path | None = None) -> tuple[str, str] | None:
    """Why ``console_id``'s machine lock is pinned (S4, R2-N8): ``("group_open", text)``, or ``("released", text)`` for a release record or a
    wireless-off in force. Read from the durable files, so a pin outlives a restart. None when nothing pins it."""
    from threeds_mcp.server.radiorecord import off_in_force  # noqa: PLC0415 - radiorecord pulls the link layer

    groups = groups_of(console_id, root)
    if groups:
        return "group_open", f"{console_id} is in the open group {groups[0].gid}; n3ds_run_end closes it"
    if (directory / RELEASE_FILE).exists():
        return "released", f"{console_id} is away on a release; it comes back by itself, or the next call judges it"
    if off_in_force(directory):
        return "released", f"{console_id} has its Wi-Fi off until its return time"
    if (directory / POWER_FILE).exists():
        return "released", f"{console_id} was sent a power off; a person switches it on, then the next call judges it"
    return None


class GroupBook:
    """The derived group latch for every slot. ``slots`` maps id to anything with ``gate`` (``own_latch_reason``) and ``wiring.release``."""

    def __init__(self, slots: Mapping[str, Any], root: Path | None = None) -> None:
        self._slots = slots
        self._root = root

    def latch_for(self, console_id: str) -> str | None:
        """The text of the derived latch of ``console_id`` (another member of an open group is latched or away past due), else None.
        S2: while any group file cannot be read, every id gets a latch (fail closed): the unreadable file may be the group this id is in."""
        bad = list_groups(self._root)[1]
        if bad:
            return f"a group file cannot be read ({'; '.join(bad)}); look at <state>/groups/ and repair or remove it"
        for group in groups_of(console_id, self._root):
            for member in group.members:
                if member == console_id:
                    continue
                text = self._member_problem(member, group.gid)
                if text:
                    return text
        return None

    def _member_problem(self, member: str, gid: str) -> str | None:
        slot = self._slots.get(member)
        if slot is None:
            return f"group member {member} has no running slot in group {gid}"
        own = slot.gate.own_latch_reason()
        if own:
            return f"group member {member} latched in group {gid}: {own}"
        watch = getattr(slot.wiring, "release", None)
        if watch is not None and watch.late():
            return f"group member {member} is away past due in group {gid}"
        return None

    def mirror(self, console_id: str, reason: str) -> None:
        """A member latched: write "group member <id> latched in group <gid>" into the other members' pending records (the guard's list; the
        group files stay the source). Best effort: a failed mirror loses nothing, the derived latch holds."""
        for group in groups_of(console_id, self._root):
            for member in group.members:
                if member == console_id:
                    continue
                try:
                    write_pending(f"group member {console_id} latched in group {group.gid}", console_state_dir(member), console_id=member,
                                  gid=group.gid, cls="group")  # fmt: skip
                except (OSError, ValueError):
                    LOG.warning("could not mirror the group latch of %s into %s", console_id, member)
