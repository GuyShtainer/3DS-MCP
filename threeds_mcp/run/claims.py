"""The one place that may say a thing works on hardware (KIT-PLAN R8, S13).

No other module writes the claim as free text (``tests/test_claims.py`` walks ``threeds_mcp/`` for it). Every summary
writer and verdict builder calls ``hardware_claim`` with the run record.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

HARDWARE_ROUTES: frozenset[str] = frozenset({"hardware"})
"""The ``route`` values of a run record that ran on the console (an emulator route is never in it)."""


class ClaimRefused(Exception):
    """The run record does not support the claim."""


def hardware_claim(run: Mapping[str, Any]) -> str:
    """Return the hardware claim for ``run``, or raise ``ClaimRefused``.

    The record must say: ``route`` is a hardware one, ``verdict`` is ``PASS``, ``build_id`` equals
    ``manifest_build_id`` (the manifest's), and ``console_id`` names the console.
    """
    route = run.get("route")
    if route not in HARDWARE_ROUTES:
        raise ClaimRefused(f"route {route!r} is not a hardware route")
    if run.get("verdict") != "PASS":
        raise ClaimRefused(f"verdict {run.get('verdict')!r} is not PASS")
    build_id = run.get("build_id")
    if not build_id or build_id != run.get("manifest_build_id"):
        raise ClaimRefused("the run's build id does not match the manifest's")
    console_id = run.get("console_id")
    if not console_id:
        raise ClaimRefused("the run record names no console id")
    return f"works on hardware (build {build_id}, console {console_id})"
