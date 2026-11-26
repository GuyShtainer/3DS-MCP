"""Pieces of ``test_recipe_build_shapes``: a recipe that reads the probe's status, and a header with only the fields ``summarise_header`` reads."""

from __future__ import annotations

from typing import Any

from tests.recipe_rf_support import TESTAPP_TITLE_ID

STATUS_RECIPE = (
    f'format = 1\nname = "mini"\nrevision = 1\napp = "testapp"\ntitle_id = "{TESTAPP_TITLE_ID}"\n\n[build]\nexpect = "input"\ninput = "build_id"\n\n'
    '[inputs.build_id]\nkind = "build_id"\n\n[[step]]\ndo = "launch"\n[[step]]\ndo = "expect_probe"\nwhat = "status"\n'
    '[[finally]]\ndo = "close"\n'
)


class _Header:
    """Every integer field is 0; ``build_id`` and ``proc8`` are text."""

    def __init__(self, build_id: str) -> None:
        self.build_id, self.proc8, self.state = build_id, "0MCPTEST", 0

    def __getattr__(self, name: str) -> Any:
        return 0


def header_of(build_id: str) -> Any:
    return _Header(build_id)
