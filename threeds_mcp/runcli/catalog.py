"""The scratch tool catalog ``3ds-mcp run --emulator`` plans against (B4 plan section 2.2 step 1, finding F11).

It is init's catalog (``threeds_mcp.initcmd.check.catalog``): specs from a throwaway wiring built in scratch config and
state folders, every flag on and every tool group shown, so the developer's ``console.toml`` and calibration are never
read and nothing is written outside the scratch folder. Wave 1 carried a marked copy until init reached main; the
B4 plan section 5 notes name this swap.
"""

from __future__ import annotations

from threeds_mcp.config import ENV_TOOLS
from threeds_mcp.initcmd.check import Catalog, catalog

__all__ = ["ENV_TOOLS", "Catalog", "catalog"]
