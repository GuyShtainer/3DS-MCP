"""The check ``3ds-mcp init`` runs on the files it is about to write (B1 plan section 4, "The check").

The manifest goes through the strict loader, the recipe through the recipe parser, and the pair through the real planner
against the real tool specs. The specs come from a throwaway wiring built inside temporary config and state folders (the
environment is pointed there for the call and restored after), so the developer's ``console.toml`` and calibration are
never read and nothing is written outside the scratch folder.
"""

from __future__ import annotations

import dataclasses
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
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
from threeds_mcp.initcmd.model import Derived
from threeds_mcp.manifests.schema import ManifestError, parse_manifest, to_facade
from threeds_mcp.recipes.plan import plan as make_plan
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.server import app
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.spec import ToolSpec
from threeds_mcp.server.wiring import build_wiring

Catalog = tuple[dict[str, ToolSpec], Callable[[ToolSpec, Mapping[str, Any]], dict[str, Any]], Callable[[ToolSpec], frozenset[str]]]

_ENV_NAMES = (ENV_CONFIG_DIR, ENV_STATE_DIR, ENV_GUARD_SOCK, ENV_TOOLS, ENV_ALLOW_LOOPBACK)
_SCRATCH_HOST = "127.0.0.1"  # a loopback stand-in: the console tools register only when a host is set; nothing connects


@dataclass(frozen=True)
class CheckResult:
    """``ok`` is True when the manifest, the recipe and the plan all passed; ``lines`` are the output lines (the plan
    summary and one INFO per flag or group a run needs, or the reason of the first failure)."""

    ok: bool
    lines: tuple[str, ...]


async def _no_neutral() -> int:
    raise AssertionError("init never sends a neutral")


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
    with tempfile.TemporaryDirectory(prefix="3ds-mcp-init-") as scratch_name, _isolated_env(Path(scratch_name)):
        scratch = Path(scratch_name)
        write_console_config(ConsoleConfig(_SCRATCH_HOST, "L+Y", tools=None))
        calibration = Calibration(path=scratch / "calibration.toml", inert=False, reason="", digest="", params=default_params(),
                                  flags={name: FlagState(on=True) for name in FLAG_NAMES})  # fmt: skip
        wiring = build_wiring(neutral=_no_neutral, calibration=calibration, directory=scratch / "state")
        registry, _gate = app.assemble_wiring(wiring, identity=ServerIdentity(0, "init", "INIT"))
        specs = {spec.name: spec for spec in registry.active()}
        return specs, registry.validate_args, registry.parameters


def _facade(manifest_text: str, name: str) -> tuple[Manifest, str, str]:
    model = parse_manifest(name, manifest_text)
    known = {f.name for f in dataclasses.fields(Manifest)}
    facade = Manifest(**{key: value for key, value in to_facade(model).items() if key in known})
    return facade, model.digest, model.widening_digest


def check(d: Derived, manifest_text: str, recipe: tuple[str, str] | None, cat: Catalog | None = None) -> CheckResult:
    """Run the manifest loader, the recipe parser and the planner on the generated text.

    ``recipe`` is ``(name, text)`` or None (a kind with no recipe: only the manifest is checked). ``cat`` is a
    :func:`catalog` result to reuse; absent, one is built. Never raises for a refused file: the result has ``ok=False`` and
    the loader's own reason as its one line."""
    try:
        facade, digest, widening = _facade(manifest_text, d.name)
    except ManifestError as exc:
        return CheckResult(False, (f"manifest refused: {exc}",))
    if recipe is None:
        return CheckResult(True, ("manifest: parsed (this kind has no recipe)",))
    recipe_name, recipe_text = recipe
    try:
        parsed = parse_recipe(recipe_name, recipe_text.encode())
    except RecipeError as exc:
        return CheckResult(False, (f"recipe refused: {exc.text}",))
    specs, validate, parameters = cat if cat is not None else catalog()
    try:
        planned = make_plan(parsed, facade, specs, set(specs), validate, lambda _flag: True, None,
                            digest=digest, widening_digest=widening, parameters=parameters)  # fmt: skip
    except RecipeError as exc:
        return CheckResult(False, (f"plan refused: {exc.text}",))
    lines = [f"plans: {len(planned.steps)} steps, lease {planned.lease_required_s / 60.0:.1f} min"]
    flags = sorted({flag for tool in planned.tools_called for flag in specs[tool].required_flags if tool in specs})
    lines += [f"INFO flags.{flag}: turn on [flags.{flag}] in calibration.toml before a run" for flag in flags]
    if planned.groups_needed != "core":
        lines.append(f"INFO tools: a run needs the {planned.groups_needed} tool group or wider: set `tools` in console.toml")
    return CheckResult(True, tuple(lines))
