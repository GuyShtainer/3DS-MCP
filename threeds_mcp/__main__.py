"""``python -m threeds_mcp`` runs the same entry point as the ``3ds-mcp`` command."""

import sys

from threeds_mcp.cli import main

sys.exit(main())
