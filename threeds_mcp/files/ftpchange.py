"""Folders, rename and delete over FTP (FTP-PLAN 4.2, 4.6; FTP-F4 part a): plain functions over :class:`FtpConn`, no gate, no async.

They share the put's environment (:class:`PutEnv`: the marks, the fence, the mask, the one new connection of a finding out) and its
one finding out (:func:`find_out`); nothing here finds out a second way. Every name goes through the change fence before a command
names it. The order in each tool is: fence, time (at least ``CHANGE_MIN_LEFT_S``), a look, ``state_sent``, the effect mark, the command.

ftpd answers a plain ``550`` and ends the client's connection without saying why, so "it is there already" and "it is not empty" come
from a look made before the command, never from ftpd's answer. ``RNTO`` onto an existing name deletes that name without a word: a rename
looks at its target first and sends nothing when something is there. A command whose answer is lost ends in the finding out: FAILED with
the state named (it was, or was not, done) when two equal looks prove it, UNKNOWN (reason ``ftp_unsettled``) when they cannot.

``ftp_rm_tree`` walks the whole folder first (raw names, never the cleaned ones: a cleaned name is another file), puts every entry
through the fence, and only then sends the first delete.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from typing import Any

from threeds_mcp.files.ftpconn import Absent, Done, Entry, Fault, FtpConn
from threeds_mcp.files.ftpput import Found, PutEnv, Row, Seen, find_out
from threeds_mcp.files.paths import strip_unprintable
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused, unknown

RM_TREE_MAX = 300  # entries one recursive rm walks (the link's limit too)
CHANGE_MIN_LEFT_S = 8.0  # no change starts with fewer seconds left than this: FAILED deadline, nothing sent
CASE_HINT = "over FTP, rename it to another name first"  # a rename that changes only letter case finds itself at the target


def _reason(fault: Fault) -> Reason:
    return Reason.FTP_LOST if fault.kind in ("lost", "deadline") else Reason.FTP_ERROR


def _look(conn: FtpConn, path: str) -> Seen | Fault:
    found = conn.stat(path)
    if isinstance(found, Absent):
        return None
    return found.value if isinstance(found, Done) else found


def _same(seen: Seen, before: Entry) -> bool:
    """``seen`` is the same kind of thing as ``before`` (a folder, or a file of the same size); names are not compared."""
    return seen is not None and seen.is_dir == before.is_dir and seen.size == before.size


class _Op:
    """The words and the marks of one change. ``shown`` is the path as the user may see it (title ids masked, unprintable characters
    gone); ``say`` does the same to a whole text."""

    def __init__(self, conn: FtpConn, env: PutEnv, path: str, path2: str | None = None) -> None:
        self.conn, self.env, self.path, self.path2 = conn, env, path, path2

    def say(self, text: str, *paths: str) -> str:
        return strip_unprintable(self.env.show(text, self.path, self.path2 or "", *paths))

    def data(self, **extra: Any) -> dict[str, Any]:
        shown = {"path": self.say(self.path)}
        if self.path2 is not None:
            shown["target"] = self.say(self.path2)
        return {**shown, "route": "ftp", **extra}

    def refuse(self, reason: Reason, text: str, **extra: Any) -> ToolResult:
        return dataclasses.replace(refused(reason, self.say(text)), data=self.data(**extra))

    def fail(self, reason: Reason, text: str, **extra: Any) -> ToolResult:
        return failed(reason, self.say(text), **self.data(**extra))

    def unsettled(self, text: str) -> ToolResult:
        return unknown(Reason.FTP_UNSETTLED, self.say(text), **self.data())

    def fenced(self, checks: Sequence[tuple[str, str, str | None]], *extra: str) -> ToolResult | None:
        """Every name through the fence before any command names it: the first refusal ends the call, its text cleaned."""
        for op, one, other in checks:
            refusal = self.env.fence(op, one, other)
            if refusal is not None:
                text = strip_unprintable(self.env.show(refusal.text, one, other or "", *extra))
                return dataclasses.replace(refusal, text=text, data={**refusal.data, **self.data()})
        return None

    def left(self) -> float:
        return self.env.left() if self.env.left is not None else self.conn.remaining()

    def too_late(self, what: str) -> ToolResult | None:
        if self.left() < CHANGE_MIN_LEFT_S:
            return self.fail(Reason.DEADLINE, f"{what}; too little time is left to begin ({CHANGE_MIN_LEFT_S:.0f} s are needed)")
        return None

    def no_command(self, fault: Fault, what: str) -> ToolResult:
        """A fault of a look, or a clean refusal of a change: nothing was changed."""
        extra = {} if fault.code is None else {"code": fault.code}
        return self.fail(_reason(fault), f"{what}; {fault.text}", **extra)

    def find_out(self, names: Sequence[str], rows: Sequence[Row], why: str,
                 answer: Callable[[str, Found], ToolResult]) -> ToolResult:
        """The finding out of FTP-PLAN 4.4 (the put's own): ``answer(row, found)`` turns a believed row into FAILED; anything else is UNKNOWN."""
        found = find_out(self.conn, self.env, names, rows)
        if found is None:
            return self.unsettled(f"{why}; the finding out could not prove what happened, so look at the card")
        try:
            return answer(found.row, found)
        finally:
            found.conn.close()


# ---- mkdir -------------------------------------------------------------------------------------------------------------------------
def ftp_mkdir(conn: FtpConn, env: PutEnv, path: str) -> ToolResult:
    """Make the folder ``path`` (normalised; its parent must be there). OK carries ``path``, ``created`` and ``route="ftp"``. REFUSED:
    the fence said no, nothing was sent. FAILED: ``exists`` (data ``code``; no ``MKD`` sent), no time, ``550`` ("is its parent folder
    there?"), or a lost answer found out ("the folder is there; only the answer was lost" or "was not made"). UNKNOWN (``ftp_unsettled``)
    when the finding out cannot tell. The caller closes ``conn``."""
    op = _Op(conn, env, path)
    if (end := op.fenced([("mkdir", path, None)])) is not None:
        return end
    if (end := op.too_late(f"{path} was not made")) is not None:
        return end
    seen = _look(conn, path)
    if isinstance(seen, Fault):
        return op.no_command(seen, f"{path} was not made")
    if seen is not None:
        return op.fail(Reason.FTP_ERROR, f"{path} is there already; nothing was changed", code="exists")
    env.state_sent()
    env.effect(op.say(f"{path} may have been made over FTP"))
    made = conn.mkdir(path)
    if isinstance(made, Done):
        return ok(op.say(f"made the folder {path}"), **op.data(created=True))
    if not made.effect_unknown:
        hint = " (is its parent folder there?)" if made.code == 550 else ""
        return op.no_command(made, f"{path} was not made{hint}")

    def answer(row: str, found: Found) -> ToolResult:
        if row == "made":
            return op.fail(Reason.FTP_ERROR, f"the folder {path} is there; only the answer was lost")
        return op.fail(Reason.FTP_ERROR, f"{path} was not made")

    rows: list[Row] = [("made", lambda looks: looks[path] is not None and looks[path].is_dir), ("not_made", lambda looks: looks[path] is None)]  # type: ignore[union-attr]
    return op.find_out((path,), rows, f"making {path} did not finish", answer)


# ---- rename ------------------------------------------------------------------------------------------------------------------------
def ftp_rename(conn: FtpConn, env: PutEnv, source: str, target: str) -> ToolResult:
    """Rename ``source`` to ``target`` (both normalised). ftpd deletes whatever is at ``target`` without a word, so the target is looked at
    first: something there is FAILED ``exists`` with no ``RNFR`` sent (a rename that changes only letter case finds itself there, and
    the text says to use another name first). A missing source is FAILED ``not_found``. A lost answer is found out with both names:
    only the source = "was not renamed"; only the target = "was renamed; only the answer was lost"; anything else UNKNOWN. A folder's
    OK text says that ``.sav`` files inside it were not looked for. The caller closes ``conn``."""
    op = _Op(conn, env, source, target)
    if (end := op.fenced([("rename", source, target)])) is not None:
        return end
    if (end := op.too_late(f"{source} was not renamed")) is not None:
        return end
    there = _look(conn, target)
    if isinstance(there, Fault):
        return op.no_command(there, f"{source} was not renamed")
    if there is not None:
        hint = f"; {CASE_HINT}" if source.casefold() == target.casefold() else ""
        return op.fail(Reason.FTP_ERROR, f"{target} is there already; nothing was renamed (ftpd would delete it without a word){hint}", code="exists")
    before = _look(conn, source)
    if isinstance(before, Fault):
        return op.no_command(before, f"{source} was not renamed")
    if before is None:
        return op.fail(Reason.FTP_ERROR, f"{source} is not there; nothing was renamed", code="not_found")
    env.state_sent()
    env.effect(op.say(f"{source} may have been renamed to {target} over FTP"))
    moved = conn.rename_raw(source, target)
    if isinstance(moved, Done):
        note = " (the files inside it were not looked at: a `.sav` file in it moved too)" if before.is_dir else ""
        return ok(op.say(f"renamed {source} to {target}{note}"), **op.data(renamed=True))
    if not moved.effect_unknown:
        return op.no_command(moved, f"{source} was not renamed")

    def answer(row: str, found: Found) -> ToolResult:
        if row == "renamed":
            return op.fail(Reason.FTP_ERROR, f"{source} was renamed to {target}; only the answer was lost")
        return op.fail(Reason.FTP_ERROR, f"{source} was not renamed")

    rows: list[Row] = [
        ("not_renamed", lambda looks: _same(looks[source], before) and looks[target] is None),
        ("renamed", lambda looks: looks[source] is None and _same(looks[target], before)),
    ]
    return op.find_out((source, target), rows, f"renaming {source} did not finish", answer)


# ---- delete ------------------------------------------------------------------------------------------------------------------------
def _delete_one(conn: FtpConn, seen: Entry, path: str) -> Done[None] | Fault:
    return conn.rmdir(path) if seen.is_dir else conn.delete(path)


def ftp_rm(conn: FtpConn, env: PutEnv, path: str) -> ToolResult:
    """Delete one file (``DELE``) or one empty folder (``RMD``). A missing name is OK ``deleted: false`` ("was already gone"). A folder that
    is not empty gets ftpd's ``550``, and a clean ``550`` proves that nothing was deleted: FAILED, "use recursive=true". A lost answer is
    found out: gone in both looks = FAILED "is gone; only the answer was lost"; still there in both = FAILED "was not deleted"; else
    UNKNOWN. The caller closes ``conn``."""
    op = _Op(conn, env, path)
    if (end := op.fenced([("delete", path, None)])) is not None:
        return end
    if (end := op.too_late(f"{path} was not deleted")) is not None:
        return end
    seen = _look(conn, path)
    if isinstance(seen, Fault):
        return op.no_command(seen, f"{path} was not deleted")
    if seen is None:
        return ok(op.say(f"{path} was already gone"), **op.data(deleted=False))
    env.state_sent()
    env.effect(op.say(f"{path} may have been deleted over FTP"))
    done = _delete_one(conn, seen, path)
    if isinstance(done, Done):
        return ok(op.say(f"deleted {path}"), **op.data(deleted=True))
    if not done.effect_unknown:
        hint = "; if it is not empty, use recursive=true" if seen.is_dir and done.code == 550 else ""
        return op.no_command(done, f"{path} was not deleted{hint}")

    def answer(row: str, found: Found) -> ToolResult:
        if row == "gone":
            return op.fail(Reason.FTP_ERROR, f"{path} is gone; only the answer was lost")
        return op.fail(Reason.FTP_ERROR, f"{path} was not deleted")

    rows: list[Row] = [("gone", lambda looks: looks[path] is None), ("still", lambda looks: _same(looks[path], seen))]
    return op.find_out((path,), rows, f"deleting {path} did not finish", answer)


def _walk(op: _Op, root: str) -> list[tuple[str, bool]] | ToolResult:
    """The whole tree under the folder ``root``, parents before children, as ``(raw path, is_dir)``; every entry has passed the fence.
    A ToolResult ends the call (nothing has been deleted): too many entries, a refused entry, a fault of a listing."""
    order: list[tuple[str, bool]] = []
    todo = [root]
    while todo:
        folder = todo.pop()
        order.append((folder, True))
        listing = op.conn.list(folder)
        if isinstance(listing, Fault):
            return op.no_command(listing, f"nothing was deleted: {folder} could not be listed")
        if listing.value.unread:  # FTPFIX m4: a line that cannot be read may be a save or a deeper folder; nothing is deleted
            return op.fail(Reason.FTP_ERROR, f"nothing was deleted: {folder} holds {listing.value.unread} entries that could not be read", code="unread")
        if listing.value.truncated:
            return op.refuse(Reason.BAD_ARGUMENT, f"{root} holds more than {RM_TREE_MAX} entries; remove it in parts", code="too_many")
        for entry in listing.value.entries:
            if len(order) + len(todo) >= RM_TREE_MAX:  # before the entry is appended or walked
                return op.refuse(Reason.BAD_ARGUMENT, f"{root} holds more than {RM_TREE_MAX} entries; remove it in parts", code="too_many")
            child = f"{folder}/{entry.name}"
            if (end := op.fenced([("delete", child, None)], child)) is not None:
                return end
            if entry.is_dir:
                todo.append(child)
            else:
                order.append((child, False))
    return order


def ftp_rm_tree(conn: FtpConn, env: PutEnv, root: str) -> ToolResult:
    """Delete the folder ``root`` and everything in it (``n3ds_rm recursive``). Order: the root through the fence, a ``stat``, the whole walk,
    every entry through the fence (all with the raw names), and only then the first delete, deepest first. More than ``RM_TREE_MAX``
    entries, a save, an evidence log, the probe tree or a kit folder anywhere inside: REFUSED, nothing deleted. Each delete starts with at
    least ``CHANGE_MIN_LEFT_S`` left (else FAILED ``partial``, "call again"); one effect mark covers the run and names the victim under
    way. A fault ends the run (never goes on): FAILED ``partial`` with the count and the victim, or UNKNOWN when a lost answer cannot be
    found out. OK carries ``entries`` (everything deleted, the root included). The caller closes ``conn``."""
    op = _Op(conn, env, root)
    if (end := op.fenced([("delete", root, None)])) is not None:
        return end
    if (end := op.too_late(f"{root} was not deleted")) is not None:
        return end
    seen = _look(conn, root)
    if isinstance(seen, Fault):
        return op.no_command(seen, f"{root} was not deleted")
    if seen is None:
        return ok(op.say(f"{root} was already gone"), **op.data(deleted=False))
    if not seen.is_dir:
        return op.refuse(Reason.BAD_ARGUMENT, f"{root} is a file; call rm without recursive", code="not_a_folder")
    walked = _walk(op, root)
    if isinstance(walked, ToolResult):
        return walked
    total = len(walked)
    env.state_sent()
    for count, (victim, is_dir) in enumerate(reversed(walked)):
        if op.left() < CHANGE_MIN_LEFT_S:
            return op.fail(Reason.DEADLINE, f"stopped after {count} of {total} deletes: too little time is left; call again", code="partial", deleted=count)
        env.effect(op.say(f"{victim} may have been deleted over FTP (a recursive delete of {root}: {count} of {total} done)", victim))
        done = conn.rmdir(victim) if is_dir else conn.delete(victim)
        if isinstance(done, Done):
            continue
        if not done.effect_unknown:
            return op.fail(_reason(done), f"stopped after {count} of {total} deletes; {victim} was not deleted ({done.text}); call again",
                           code="partial", deleted=count)

        def answer(row: str, found: Found, count: int = count, victim: str = victim) -> ToolResult:
            if row == "gone":
                return op.fail(Reason.FTP_ERROR, f"stopped after {count + 1} of {total} deletes; {victim} is gone, only the answer was lost; call again",
                               code="partial", deleted=count + 1)
            return op.fail(Reason.FTP_ERROR, f"stopped after {count} of {total} deletes; {victim} was not deleted; call again", code="partial", deleted=count)

        rows: list[Row] = [("gone", lambda looks, victim=victim: looks[victim] is None),
                           ("still", lambda looks, victim=victim: looks[victim] is not None)]
        return op.find_out((victim,), rows, f"stopped after {count} of {total} deletes; deleting {victim} did not finish", answer)
    return ok(op.say(f"deleted {root} and everything in it ({total} entries, the folder included)"), **op.data(deleted=True, entries=total))


__all__ = ["CHANGE_MIN_LEFT_S", "ftp_mkdir", "ftp_rename", "ftp_rm", "ftp_rm_tree"]
