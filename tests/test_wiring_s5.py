"""K7-3 Part A, S5: the real server wiring binds the gate's argument check, so a recipe step is not refused INTERNAL."""

from __future__ import annotations

from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.wiring import build_wiring


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def wire():
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    wiring = build_wiring(neutral=no_neutral)
    registry, gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring, registry, gate


def test_s5_the_assembled_gate_checks_arguments_with_the_registrys_own_validator(isolated_env):
    _wiring, registry, gate = wire()
    assert gate._validate == registry.validate_args  # noqa: SLF001
