"""The server process of ``tests/test_together_stdio.py``: ``threeds_mcp serve`` with two loopback consoles.

macOS has one loopback address and the server refuses two consoles on one host, so this launcher (tests only) lets ``n1``
and ``n2`` share ``127.0.0.1`` and gives each its own ports: ``n2`` reads the ``<variable>_N2`` port variables.
"""

from __future__ import annotations

import os
import sys

from threeds_mcp import config, consoles
from threeds_mcp.server import wiring

_real_port = config.loopback_port


def _port_of_the_current_console(variable: str, host: str | None, default: int) -> int:
    if config.current_console_id() != config.ONE_CONSOLE_ID:
        variable = f"{variable}_{config.current_console_id().upper()}"
        if variable not in os.environ:
            raise config.ConfigError(f"{variable} is not set")  # never fall back to the other console's fake
    return _real_port(variable, host, default)


def main() -> None:
    config.loopback_port = wiring.loopback_port = _port_of_the_current_console
    consoles.audit = lambda: consoles.Audit(("n1", "n2"), ())
    from threeds_mcp.cli import main as serve  # after the patches

    sys.argv = ["threeds_mcp", "serve"]
    sys.exit(serve())


if __name__ == "__main__":
    main()
