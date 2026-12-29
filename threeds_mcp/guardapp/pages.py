"""Save page: the guard app's button for a console's wireless page (GUI-SITTING-PLAN 2 and 3).

The picture, the checks and the file are those of ``tools/oneway_save.py``; this module adds the console hold (the machine
lock, so a chat that uses the console is told from a console that is silent), an outcome with its own words and the card
that shows the picture. ``save`` talks to the console and may take some seconds: call it from a worker, not from a click.

A new picture waits in a folder of its own that no look reads: ``keep`` (the "Yes" click) moves it into the store, so the
earlier picture stays in use until then. ``drop`` is the "No, delete it" click.
"""

from __future__ import annotations

import contextlib
import importlib.util
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import ModuleType

from threeds_mcp.config import console_state_dir
from threeds_mcp.guardapp.cards import Button
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.unattended.oneway import STORE_FOLDER

TOOL = Path(__file__).resolve().parents[2] / "tools" / "oneway_save.py"
NAMES = {"n1": "n3dsxl", "n2": "n3ds", "o1": "o3ds"}
WIRELESS = "wireless"
PENDING_FOLDER = f"{STORE_FOLDER}-pending"  # read and not yet answered "Yes"


@dataclass(frozen=True)
class Outcome:
    """How a save ended. ``code`` is ``saved``, ``exists``, ``torn``, ``none``, ``busy`` or ``failed``; ``picture`` is the
    file of the page just read (of the saved one for ``exists``) and None otherwise; ``at`` is its wall time."""

    ok: bool
    code: str
    text: str
    picture: Path | None = None
    at: float | None = None


def name_of(console: str) -> str:
    """The name the owner knows the console by; the id when there is none."""
    return NAMES.get(console, console)


@cache
def _tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("oneway_save", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _words(code: str, who: str) -> str:
    return {
        "saved": f"Read the wireless page of {who}. It is used once you click Yes.",
        "exists": f"The wireless page of {who} is saved already.",
        "torn": "NOT saved. The screen changed while it was read. Click Save again.",
        "none": f"NOT saved. {who} gave no picture. Is it on, with its link on?",
        "busy": f"NOT saved. A chat is using {who}. Tell it to let the console go, then click again.",
        "failed": "NOT saved. The picture could not be written. Tell the chat.",
    }[code]


def save(console: str, page: str = WIRELESS, replace: bool = False, *, connect: Callable | None = None,
         wall: Callable[[], float] = time.time) -> Outcome:  # fmt: skip
    """Read the lower screen of ``console`` as ``page``, to be kept by ``keep``; a page saved already is read again only
    with ``replace``. It presses nothing and writes a file only for a whole, untorn picture."""
    who = name_of(console)
    if console not in NAMES:
        return Outcome(False, "failed", "NOT saved. No such console.")
    tool = _tool()
    folder = console_state_dir(console)
    store, waiting = _stores(console)
    lock = MachineLock(folder)
    try:
        if lock.acquire() is not None:
            return Outcome(False, "busy", _words("busy", who))
    except OSError:
        return Outcome(False, "failed", _words("failed", who))
    try:
        if not replace and page in store.names():
            picture = store.directory / f"{page}.png"
            return Outcome(False, "exists", _words("exists", who), picture, _written(picture))
        with contextlib.suppress(tool.Failed):
            tool.remove(waiting, page)  # one left without an answer
        tool.save(waiting, console, page, True, connect or tool.open_link)
    except tool.Failed as exc:
        return Outcome(False, exc.code, _words(exc.code, who))
    finally:
        lock.release()
    return Outcome(True, "saved", _words("saved", who), waiting.directory / f"{page}.png", wall())


def _stores(console: str) -> tuple[TemplateStore, TemplateStore]:
    """The store the look before a press reads, and the one where a new picture waits for its "Yes"."""
    folder = console_state_dir(console)
    return TemplateStore(folder / STORE_FOLDER), TemplateStore(folder / PENDING_FOLDER)


def keep(console: str, page: str = WIRELESS) -> bool:
    """Put the waiting picture in use, over an earlier one; False when there is none or it cannot be moved."""
    store, waiting = _stores(console)
    try:
        store.directory.mkdir(parents=True, exist_ok=True)
        for suffix in (".png", ".json"):
            (waiting.directory / f"{page}{suffix}").replace(store.directory / f"{page}{suffix}")
    except OSError:
        return False
    return True


def drop(console: str, pending: bool, page: str = WIRELESS) -> bool:
    """Delete the waiting picture (``pending``) or the one in use; False when nothing was deleted."""
    store, waiting = _stores(console)
    tool = _tool()
    try:
        tool.remove(waiting if pending else store, page)
    except tool.Failed:
        return False
    return True


def _written(picture: Path) -> float | None:
    try:
        return picture.stat().st_mtime
    except OSError:
        return None


def view(console: str, outcome: Outcome) -> dict[str, object]:
    """The card of an outcome: ``title``, ``body``, ``picture`` (a path or None) and ``buttons``."""
    who = name_of(console)
    again = Button("save_again", "Save again", True, "second")
    if outcome.picture is None:
        return {"title": outcome.text, "body": "", "picture": None, "buttons": (again,)}
    when = "" if outcome.at is None else time.strftime("Taken %d %b %H:%M.", time.localtime(outcome.at))
    return {"title": f"Is this the wireless page of {who}?", "body": f"{outcome.text} {when}".strip(),
            "picture": str(outcome.picture), "buttons": (Button("page_ok", "Yes, it is", True), again,
                                                    Button("page_no", "No, delete it", True, "second"))}  # fmt: skip
