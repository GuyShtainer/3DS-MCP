"""The switch for a module update started by the agent (AU4d). It is off, and only a person at the Mac runs an update.

``module_update_policy()`` returns ``"off"`` and nothing else. A later rule (the unattended one, once it is signed) may make it
``"auto"``; until then ``n3ds_module_update`` refuses before it looks at the console. This file names no part of the update
run: the server never imports it (a lint in tests/link/test_module_update_tool.py checks the folder)."""

from __future__ import annotations

from typing import Literal


def module_update_policy() -> Literal["off", "auto"]:
    """The policy for an agent started module update. Always ``"off"`` for now."""
    return "off"
