"""The numbered files of a run's ``catch`` folder: ``stop-<n>.json`` and ``hang-<n>.json``.

One run folder can see several catch sessions (the app ended and was launched again; explore replays each launch anew), and each session
counts from 1. A number is therefore taken after the highest one in the folder, so the numbers follow the order in time, and the file is
only ever created, never opened over another one.
"""

from __future__ import annotations

import re
from pathlib import Path


def next_number(folder: Path, stem: str, after: int = 0) -> int:
    """One more than ``after`` and than every ``<stem>-<n>.json`` in ``folder``."""
    try:
        names = [path.name for path in folder.iterdir()]
    except OSError:  # no folder yet
        names = []
    found = [re.fullmatch(rf"{re.escape(stem)}-([0-9]+)\.json", name) for name in names]
    return 1 + max([after, *(int(match[1]) for match in found if match)])


def write_new(folder: Path, stem: str, number: int, text: str) -> str:
    """Create ``<stem>-<number>.json``, or the next free number when another writer has taken it, and return the file's name. ``OSError``
    when it cannot be written."""
    folder.mkdir(parents=True, exist_ok=True)
    while True:
        path = folder / f"{stem}-{number}.json"
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(text)
        except FileExistsError:
            number = next_number(folder, stem, number)
        else:
            return path.name
