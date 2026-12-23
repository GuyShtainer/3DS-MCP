"""The unattended policy file: read it, judge it, answer questions about it (UNATTENDED-PLAN revision 4, 3.3 to 3.9).

The owner writes one file once. It says which consoles, projects and apps may run with nobody there, and until when.
Only the standard library and ``threeds_mcp.config`` are imported: ``cli.py`` will import this on the fence hook's path
(docs/map/rules.md). No error message repeats a value from the file: it may be an address, a title id or an app's name.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import stat
import subprocess
import tomllib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from threeds_mcp.config import CONSOLE_ID_PATTERN

# ---------------------------------------------------------------------------------------------- constants and errors
POLICY_PATH = Path("/Library/Application Support/3ds-mcp/unattended.toml")  # no variable or flag moves it
MAX_TERM_DAYS = 90
WARN_DAYS = 3
RECOVER_ALLOWED = True  # the rule text that lets a machine clear an unclear result is in force (docs/map/rules.md)
EVERY_PAIRED = "every-paired"

# The sitting rows each switch needs before it may be true (plan 3.8, 4.1). "SN-" is the sheet SIT-NEXT.
REQUIRED_ROWS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "debugger_own": (
        "H2-1",      # sitting UN-P (plan 6.4, after sheet H2): the link arms the debugger
        "SN-A3",     # sheet SIT-NEXT, row A3: a crash is caught
        "SN-A7",     # sheet SIT-NEXT, row A7: let go when nobody comes
        "SN-A11",    # sheet SIT-NEXT, row A11: stopped, then let go
        "353-HOME",  # sitting UN-P, owed for item 353: a debugger read that fails behind HOME
    ),
    "wireless_off": (
        "W-H1",      # sitting UN-P: 30 s off, the radio returns by itself
        "W-H2",      # sitting UN-P: input armed again after an off
        "W-H6",      # sitting UN-P: power cut during an off
        "W-H6b",     # sitting UN-P: the radio is on after a restart
    ),
    "reboot_open_app": (
        "SN-B9",     # sheet SIT-NEXT, row B9: a forced restart with an app open
    ),
})


class PolicyError(ValueError):
    """The policy refuses. ``code`` is one short word for the reason; the text names the key or row and the rule."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code
