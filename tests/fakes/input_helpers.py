"""Helpers for the input-tool tests: a harness with the input tools registered and a menu combo set."""

from __future__ import annotations

from tests.server_helpers import Harness, build
from threeds_mcp.config import ConsoleConfig, write_console_config
from threeds_mcp.input import input_specs

EDGES = "sdmc:/3ds-mcp/testapp/edges.csv"


def input_harness(combo: str = "L+Y", calibration_body: str = "", *, via_config: bool = False) -> Harness:
    """A harness with the eight input tools. ``via_config`` reads the combo from a real ``console.toml``
    in the test's config dir; otherwise it is passed directly."""
    if via_config:
        write_console_config(ConsoleConfig("127.0.0.1", combo))
        return build(calibration_body=calibration_body, specs=input_specs())
    return build(calibration_body=calibration_body, specs=input_specs(lambda: combo))


def played(h: Harness) -> list[list[tuple]]:
    """Every script the fake guard received, as lists of (buttons, ms, touch, cpad, cstick)."""
    return [[(s.buttons, s.ms, s.touch, s.cpad, s.cstick) for s in script] for script in h.rig.guard.plays]
