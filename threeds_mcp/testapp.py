"""The 3DS-MCP test app's identity, in code (PLAN 3.5, 3.7 R2-m4): the only title ``n3ds_launch`` may start.

Only this title ID and process name get the test-app privileges (the wide clock window, the recovery B,
skipping the outside-combo check). A manifest that merely declares the same values gets nothing; the
manifest must match these constants, not define them. Kept equal to ``recipes/testapp/app.toml`` by
``tests/test_gdb_testapp.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

TEST_APP_NAME = "0MCPTEST"  # the title and the 8-character process name
TEST_APP_TITLE_ID = "000400000F3DE700"  # 0004000 0 + unique ID 0xF3DE7 + 00


def own_checkout() -> Path:
    """The folder this server runs from (the root of its checkout)."""
    return Path(__file__).resolve().parents[1]


def source_folder(title_id: str, repo: str | None, checkout: Callable[[], Path] = own_checkout) -> str | None:
    """The folder that holds a manifest's build record: ``repo``, or the checkout for the test app without one.

    A ``repo`` that is not empty is returned as it is. Else, when ``title_id`` is exactly :data:`TEST_APP_TITLE_ID`,
    the folder ``checkout()`` gives, as text; else ``repo`` unchanged (empty or None). This is safe: the manifest
    schema lets only the repo's ``recipes/`` claim that id, so no file in the state folder can reach the default,
    and the folder goes through the same ``install.scan.vet`` as any other.
    """
    if not repo and title_id == TEST_APP_TITLE_ID:
        return str(checkout())
    return repo
