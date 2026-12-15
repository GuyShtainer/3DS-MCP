"""K7-3 Part A through the real wiring (``build_wiring``, ``assemble_wiring``): S5 (the gate's argument check is bound, so a recipe step is
not refused INTERNAL) and ``RecipeServices.from_wiring`` taking its parts from the wiring."""

from __future__ import annotations

import pytest

from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.recipes.session import RecipeServices
from threeds_mcp.server import app
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Refused
from threeds_mcp.server.wiring import build_wiring

pytestmark = pytest.mark.anyio


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def wire():
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    wiring = build_wiring(neutral=no_neutral)
    registry, gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring, registry, gate


def test_the_services_take_their_parts_from_the_wiring(isolated_env):
    wiring, registry, gate = wire()
    services = RecipeServices.from_wiring(wiring, gate, registry)
    assert services.effects is wiring.effects and services.effects is not None
    assert services.arming is wiring.arming and services.client is wiring.client
    assert services.console is wiring.console and services.gate is gate and services.overrides_left == wiring.overrides_left
    assert services.emulator is False
    assert services.templates() == state_dir() / "templates"
    assert services.loader().listing() is not None


def test_the_manifest_registry_names_the_accepted_manifests_digest(isolated_env):
    wiring, _registry, _gate = wire()
    assert wiring.console.manifests.digest("no-such-app") is None


def test_the_pinned_profiles_folder_is_the_folder_the_reset_tool_reads(isolated_env):
    """If the two named different folders, every reset step would be refused "changed since recipe_start" and a correct profile could never run."""
    from threeds_mcp.config import config_dir, profiles_dir  # noqa: PLC0415

    wiring, registry, gate = wire()
    services = RecipeServices.from_wiring(wiring, gate, registry)
    assert services.profiles() == config_dir() / "profiles" == profiles_dir()
    services.profiles().mkdir(parents=True, exist_ok=True)
    (services.profiles() / "pp.toml").write_text('app = "demo"\n', encoding="utf-8")  # a file only the pinned folder holds
    reset = next(spec for spec in wiring.specs if spec.name == "n3ds_reset_to")
    reset.precheck({"profile": "pp", "app": "demo"})  # type: ignore[misc]  # the wired tool found it there: the same folder
    with pytest.raises(Refused):
        reset.precheck({"profile": "pp", "app": "other"})  # type: ignore[misc]
