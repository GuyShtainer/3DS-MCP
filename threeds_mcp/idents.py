"""Limits on C identifiers shared by the recipe format and the manifest schema.

A leaf module (no imports): ``manifests.schema`` cannot import ``recipes.steps`` without an import cycle through
``gdb.client``, so the shared cap lives here.
"""

MAX_IDENT_CHARS = 32  # a recipe's C identifier (symbol, break.at, column); the manifest's [break_at] names share the cap
