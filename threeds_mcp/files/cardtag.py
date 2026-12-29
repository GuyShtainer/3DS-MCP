"""The card tag (FULL-FTP-PLAN 4.6): a small file on the card with a random text that this Mac keeps too, one per console.

It tells which console an FTP address reaches when the link does not answer. It is written over a link that accepted this
console's key, or by a person with ``3ds-mcp ftp-tag``, and no tool reads it out, writes it or copies it. It stops mistakes
(swapped addresses or cards), not an attacker. The text never appears in a reply or a log.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from threeds_mcp.files.ftpconn import Absent, Done, Fault
from threeds_mcp.files.policy import CARD_TAG_NAME

if TYPE_CHECKING:
    from threeds_mcp.link.client import Settled
    from threeds_mcp.files.ftpconn import FtpConn
    from threeds_mcp.link.fsops import FsOps

LOG = logging.getLogger(__name__)
TAG_FOLDER = "/3ds-mcp"
TAG_PATH = f"{TAG_FOLDER}/{CARD_TAG_NAME}"
STORE_NAME = "card-tag"  # in the console's state folder
TAG_LIMIT = 64  # bytes: a longer file is no tag of ours


def stored(directory: Path) -> str | None:
    """The tag this Mac keeps for the console of ``directory``, or None."""
    try:
        return (directory / STORE_NAME).read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def keep(directory: Path) -> str:
    """The kept tag; made and kept first when there is none. Raises OSError."""
    if (text := stored(directory)) is not None:
        return text
    directory.mkdir(parents=True, exist_ok=True)
    text = secrets.token_hex(16)
    with os.fdopen(os.open(directory / STORE_NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="ascii") as handle:
        handle.write(text)
    return text


def read_card(conn: FtpConn) -> str | None:
    """The tag of the card on this connection, or None: there is none, or it could not be read."""
    found = conn.stat(TAG_PATH)  # first: a refused command ends the connection, an absent file does not
    if not isinstance(found, Done) or found.value.is_dir:
        return None
    got = conn.read_all(TAG_PATH, limit=TAG_LIMIT)
    if isinstance(got, Fault):
        return None
    return got.value.decode("ascii", "replace").strip() or None


def check(conn: FtpConn, directory: Path, others: Sequence[Path] = ()) -> str | None:
    """None when the card on ``conn`` carries the tag kept in ``directory``, else why not. ``others``: the state folders of the
    other configured consoles."""
    mine = stored(directory)
    if mine is None:
        return ("this Mac keeps no card tag for this console yet: it is written at the first change over the link, or a "
                "person runs 3ds-mcp ftp-tag")
    found = read_card(conn)
    if found is None:
        return "the card at this address carries no tag that can be read"
    if found == mine:
        return None
    if any(stored(other) == found for other in others):
        return "the card at this address carries another console's tag"
    return "the card at this address carries a different tag"


def write_by_person(conn: FtpConn, directory: Path, others: Sequence[Path] = ()) -> str | None:
    """Write this console's tag over FTP, for a person who has said which console this is. None when it is on the card, else why
    not. A card that carries another console's tag is left as it is."""
    found = read_card(conn)
    if found is not None and found != stored(directory) and any(stored(other) == found for other in others):
        return "the card at this address carries another console's tag; nothing was written"
    try:
        text = keep(directory)
    except OSError as exc:
        return f"the tag could not be kept on this Mac ({type(exc).__name__}); nothing was written"
    if isinstance(conn.stat(TAG_FOLDER), Absent):
        conn.mkdir(TAG_FOLDER)  # a refusal shows at the store below
    stored_now = conn.store(TAG_PATH, text.encode("ascii"))
    if isinstance(stored_now, Fault):
        return f"the tag could not be written to the card ({stored_now.text})"
    return None if read_card(conn) == text else "the card does not give the tag back; run the command again"


class LinkTagWriter:
    """Puts the tag on the card over a link that accepted the console's key, once per server run, and only when two or more
    consoles are configured (with one, nothing changes). It returns the link's answer when that answer is UNKNOWN, so the caller
    latches, and otherwise never changes the answer of the call it rides on."""

    def __init__(self, directory: Path, consoles: Callable[[], int]) -> None:
        self.directory, self._consoles, self.written = directory, consoles, False

    def __call__(self, ops: FsOps, budget_s: float, now: Callable[[], float] = time.monotonic) -> Settled | None:
        if self.written or self._consoles() < 2:
            return None
        from threeds_mcp.link.client import ResultKind  # noqa: PLC0415 - the link is loaded only when a change goes over it

        try:
            text = keep(self.directory)
            t0 = now()
            made = ops.mkdir(TAG_FOLDER, budget_s)  # it is there already on most cards
            if made.kind is ResultKind.UNKNOWN:
                return made
            wrote = ops.write(TAG_PATH, text.encode("ascii"), max(budget_s - (now() - t0), 0.0))
            if wrote.kind is ResultKind.UNKNOWN:
                return wrote
            self.written = wrote.kind is ResultKind.OK
        except Exception as exc:  # noqa: BLE001 - the change before this one is done and keeps its own answer
            LOG.warning("the card tag was not written (%s)", type(exc).__name__)
        return None
