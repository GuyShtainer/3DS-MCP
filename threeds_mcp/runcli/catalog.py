"""The scratch tool catalog ``3ds-mcp run --emulator`` plans against (B4 plan section 2.2 step 1, finding F11).

# COPY of initcmd.check.catalog: swap for the import when init-cli merges
The specs come from a throwaway wiring built inside temporary config and state folders (the environment is pointed there
for the call and restored after), so the developer's ``console.toml`` and calibration are never read and nothing is written
outside the scratch folder. Every flag is on and every tool group is shown.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from threeds_mcp.calibration import FLAG_NAMES, Calibration, FlagState, default_params
from threeds_mcp.config import (
    ENV_ALLOW_LOOPBACK,
    ENV_CONFIG_DIR,
    ENV_GUARD_SOCK,
    ENV_STATE_DIR,
    ENV_TOOLS,
    ConsoleConfig,
    write_console_config,
)
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.spec import ToolSpec
from threeds_mcp.server.wiring import build_wiring

Catalog = tuple[dict[str, ToolSpec], Callable[[ToolSpec, Mapping[str, Any]], dict[str, Any]], Callable[[ToolSpec], frozenset[str]]]

_ENV_NAMES = (ENV_CONFIG_DIR, ENV_STATE_DIR, ENV_GUARD_SOCK, ENV_TOOLS, ENV_ALLOW_LOOPBACK)
_SCRATCH_HOST = "127.0.0.1"  # a loopback stand-in: the console tools register only when a host is set; nothing connects


async def _no_neutral() -> int:
    raise AssertionError("the catalog never sends a neutral")


@contextmanager
def _isolated_env(scratch: Path) -> Iterator[None]:
    """Point every variable the wiring reads at ``scratch`` (tools: all) and restore the old values, set or not."""
    saved = {name: os.environ.get(name) for name in _ENV_NAMES}
    os.environ[ENV_CONFIG_DIR] = str(scratch / "config")
    os.environ[ENV_STATE_DIR] = str(scratch / "state")
    os.environ[ENV_GUARD_SOCK] = str(scratch / "state" / "guard.sock")
    os.environ[ENV_TOOLS] = "all"
    os.environ[ENV_ALLOW_LOOPBACK] = "1"
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def catalog() -> Catalog:
    """``(specs, validate_args, parameters)`` of the real tool registry, every flag on and every tool group shown, built in
    scratch folders (no read of the developer's config, state or calibration). Returns the specs by name and the two registry
    methods the planner needs (``recipes/tools.py`` calls the planner the same way)."""
    with tempfile.TemporaryDirectory(prefix="3ds-mcp-run-") as scratch_name, _isolated_env(Path(scratch_name)):
        scratch = Path(scratch_name)
        write_console_config(ConsoleConfig(_SCRATCH_HOST, "L+Y", tools=None))
        calibration = Calibration(path=scratch / "calibration.toml", inert=False, reason="", digest="", params=default_params(),
                                  flags={name: FlagState(on=True) for name in FLAG_NAMES})  # fmt: skip
        wiring = build_wiring(neutral=_no_neutral, calibration=calibration, directory=scratch / "state")
        registry, _gate = app.assemble_wiring(wiring, identity=ServerIdentity(0, "run", "RUN"))
        specs = {spec.name: spec for spec in registry.active()}
        return specs, registry.validate_args, registry.parameters
