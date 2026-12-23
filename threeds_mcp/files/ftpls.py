"""Display-name cleaning for what ftpd lists (the listing itself is ``threeds_mcp.files.ftpconn``).

Everything the card sends is untrusted text: names are cleaned (:func:`sanitise_name`) and ``.``/``..`` are dropped.
"""

from __future__ import annotations

from threeds_mcp.files.paths import strip_unprintable

FTPD_PORT = 5000
MAX_ENTRIES = 500
MAX_NAME_CHARS = 255
NAME_ALTERED = " [name altered]"


def sanitise_name(raw: str) -> str | None:
    """Return a safe display name, or None for ``.``/``..``/empty. A name that had to change is marked."""
    name = raw.rsplit("/", 1)[-1]
    if name in ("", ".", ".."):
        return None
    cleaned = strip_unprintable(name)
    if cleaned in (".", ".."):
        return None
    if cleaned == "":
        return NAME_ALTERED.strip()
    if cleaned == name and len(name) <= MAX_NAME_CHARS:
        return name
    return cleaned[: MAX_NAME_CHARS - len(NAME_ALTERED)] + NAME_ALTERED
