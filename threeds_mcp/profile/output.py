"""The profile's files, ``<run>/profile/<n>/`` (plan §3.3, §5.6). Plain data in, files out: nothing from ``gdb/``, ``server/`` or
``model.py``. No absolute path and no app name is written by this module; the caller's text is written as given."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MAX_RUNS = 100_000


def _new_folder(run_dir: Path) -> Path:
    """Create ``profile/<n>`` for the lowest free ``n`` from 1 and return it. An existing folder is never reused."""
    base = run_dir / "profile"
    base.mkdir(parents=True, exist_ok=True)
    for number in range(1, MAX_RUNS):
        folder = base / str(number)
        try:
            folder.mkdir()
        except FileExistsError:
            continue
        return folder
    raise OSError("no free profile folder")


def save(
    run_dir: Path | None,
    header: str,
    flat_text: str | None,
    folded_lines: list[str] | None,
    sample_rows: list[dict[str, Any]],
    session: dict[str, Any],
) -> str | None:
    """Write ``flat.txt``, ``stacks.folded``, ``samples.jsonl`` and ``session.json`` into a new ``<run_dir>/profile/<n>/``.

    ``flat_text`` already starts with the header line (``Profile.flat_text``), so it is written as is: the header appears once.
    ``flat_text`` or ``folded_lines`` of ``None`` skips that file (after a cancel or a loss only the raw files are written).
    ``session.json`` is ``session`` plus the ``header`` text. Returns ``profile/<n>`` (relative), or ``None`` when there is no
    run folder or a write fails with ``OSError`` (the reply then says "not written"). Raises ``TypeError`` for data that is
    not JSON."""
    if run_dir is None:
        return None
    try:
        folder = _new_folder(Path(run_dir))
        if flat_text is not None:
            (folder / "flat.txt").write_text(f"{flat_text}\n", encoding="utf-8")
        if folded_lines is not None:
            (folder / "stacks.folded").write_text("".join(f"{line}\n" for line in folded_lines), encoding="utf-8")
        rows = "".join(json.dumps(row, sort_keys=True) + "\n" for row in sample_rows)
        (folder / "samples.jsonl").write_text(rows, encoding="utf-8")
        (folder / "session.json").write_text(json.dumps({**session, "header": header}, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        return None
    return f"profile/{folder.name}"
