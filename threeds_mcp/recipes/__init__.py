"""Hardware recipes (Phase 4): the recipe format, its loader and its plan.

``schema`` parses and validates a recipe file (strict TOML), ``steps`` is the allowlist of step types, ``loader`` finds
recipes in the three sources, and ``plan`` matches a recipe to an accepted manifest and to the tools this server has
registered, and prices it. Nothing in this package talks to the console.
"""

from __future__ import annotations
