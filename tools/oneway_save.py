#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Save a console's one-way screens (UNATTENDED-PLAN 3.6): a person runs this at the Mac, the console standing on the screen.

  oneway_save.py --console ID save NAME [--replace]   one picture of the whole lower screen, kept under NAME
  oneway_save.py --console ID list                    each saved name; "damaged" for one that does not load
  oneway_save.py --console ID remove NAME             both of its files

It presses nothing: stop before the screen's last yes, and leave with B. There is no MCP tool for this on purpose, so an agent
cannot add or remove a saved screen. Exit 0 when done, 1 when refused or failed. No path, address or key is printed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threeds_mcp.config import ConfigError, console_state_dir  # noqa: E402
from threeds_mcp.consoles import configured_ids  # noqa: E402
from threeds_mcp.link import client as link_client  # noqa: E402
from threeds_mcp.link import frames  # noqa: E402
from threeds_mcp.screens.image import Pixels  # noqa: E402
from threeds_mcp.screens.templates import TemplateError, TemplateStore, check_template_name  # noqa: E402
from threeds_mcp.unattended.oneway import STORE_FOLDER, WHOLE_LOWER  # noqa: E402

HOW = "Stand the console on the screen, stop before its last yes, and leave with B. This script presses nothing."

OpenLink = Callable[[str], AbstractContextManager[link_client.LinkClient]]


class Failed(Exception):
    """The command did nothing; the message says why and holds no path, address or key. ``code`` is one word for the kind,
    for a caller that has its own words (the guard app): ``none``, ``torn``, ``busy``, ``exists`` or ``failed``."""

    def __init__(self, message: str, code: str = "failed") -> None:
        super().__init__(message)
        self.code = code


def open_link(console_id: str) -> link_client.LinkClient:
    """A not yet connected link to ``console_id`` from the project's own config; ``Failed`` when no key is stored."""
    target = link_client.default_link_target(console_id)
    if target is None:
        raise Failed(f"no link key is stored for {console_id}: pair the console first", "none")
    return link_client.LinkClient(target.host, target.port, target.key)


def take_lower(console_id: str, connect: OpenLink) -> Pixels:
    """One exact picture of the whole lower screen; ``Failed`` for a picture that is torn, missing or of another size."""
    try:
        with connect(console_id) as link:
            shot = link.shot_exact(frames.SCREEN_BOTTOM)
    except ConfigError:  # its text can hold a path or the address
        raise Failed(f"the config of {console_id} cannot be read") from None
    except link_client.LinkError as exc:
        what = getattr(exc, "name", "") or type(exc).__name__
        raise Failed(f"no picture from {console_id} ({what}): nothing saved", "busy" if what == "BUSY" else "none") from None
    lower = shot.pixels.get("bottom")
    if lower is None or (lower.width, lower.height) != (WHOLE_LOWER.w, WHOLE_LOWER.h):
        raise Failed("the picture is not the whole lower screen: nothing saved", "none")
    if shot.late_torn or shot.headers["bottom"].torn:
        raise Failed("the picture is torn (the screen changed while it was read): nothing saved, run it again", "torn")
    return lower


def save(store: TemplateStore, console_id: str, name: str, replace: bool, connect: OpenLink) -> str:
    """Keep the lower screen under ``name`` and return the line to print."""
    if name in store.names() and not replace:
        raise Failed(f"{name!r} is saved already: give --replace to overwrite it", "exists")
    lower = take_lower(console_id, connect)
    try:
        store.save(name, "bottom", WHOLE_LOWER, lower)
    except OSError as exc:
        raise Failed(f"cannot write {name!r}: {exc.strerror}") from None
    return f"saved {name!r} for {console_id}; {len(store.names())} saved"


def listing(store: TemplateStore) -> list[str]:
    """One line per saved name."""
    lines = []
    for name in store.names():
        try:
            store.load(name)
        except TemplateError:
            lines.append(f"{name}  damaged")
        else:
            lines.append(name)
    return lines or ["no one-way screen is saved"]


def remove(store: TemplateStore, name: str) -> str:
    """Delete both files of ``name``; ``Failed`` when neither is there."""
    files = [path for path in (store.directory / f"{name}.png", store.directory / f"{name}.json") if path.exists()]
    if not files:
        raise Failed(f"no saved screen is named {name!r}")
    try:
        for path in files:
            path.unlink()
    except OSError as exc:
        raise Failed(f"cannot remove {name!r}: {exc.strerror}") from None
    return f"removed {name!r}; {len(store.names())} saved"


def _name(value: str) -> str:
    try:
        return check_template_name(value)
    except TemplateError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oneway_save.py", description=f"Save a console's one-way screens. {HOW}")
    parser.add_argument("--console", required=True, help="the console id, for example n1")
    commands = parser.add_subparsers(dest="command", required=True)
    saving = commands.add_parser("save", help="save the lower screen as it is now", description=HOW)
    saving.add_argument("name", type=_name)
    saving.add_argument("--replace", action="store_true", help="overwrite a saved screen of this name")
    commands.add_parser("list", help="the saved names")
    commands.add_parser("remove", help="delete a saved screen").add_argument("name", type=_name)
    return parser


def main(argv: list[str] | None = None, *, connect: OpenLink = open_link) -> int:
    """Run ``save``, ``list`` or ``remove``. Exit 0 when done, 1 when refused or failed (2: bad arguments)."""
    args = _parser().parse_args(argv)
    try:
        known = configured_ids()
        if args.console not in known:  # the value is not repeated: it could be a hostname
            raise Failed(f"that console id is not configured; known ids: {', '.join(known) or 'none'}")
        store = TemplateStore(console_state_dir(args.console) / STORE_FOLDER)
        if args.command == "save":
            print(save(store, args.console, args.name, args.replace, connect))
        elif args.command == "list":
            print("\n".join(listing(store)))
        else:
            print(remove(store, args.name))
    except Failed as exc:
        print(f"oneway_save: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
