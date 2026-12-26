"""The emulator binding of ``3ds-mcp run --emulator`` (B4 plan section 2.2 step 1, finding F11).

``EmuBinding.resolve`` plans through the live server's services, which a command-line run does not have. ``CliEmuBinding``
overrides only ``resolve``: the recipe comes from a loader, the manifest from the real manifests (read only), and
the tool specs from the scratch catalog with every flag on. ``harness_factory`` already takes its seed and its start state
from ``self.resolve``, so the override reaches them with no further change.

Only emulator mode hands it an ``EmulatorManifests``: that view also answers with a manifest nobody accepted yet, because
an emulator run never reaches a console and a CI machine has no guard window (the owner's decision, 2026-12-26). It writes
no acceptance, and the outcome says "manifest not accepted".
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from pathlib import Path

from threeds_mcp.manifests.registry import ManifestRegistry
from threeds_mcp.manifests.schema import ManifestModel, to_facade
from threeds_mcp.recipes.emu_bind import EmuBinding
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.plan import Plan
from threeds_mcp.recipes.plan import plan as make_plan
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.recipes.session import reason_for
from threeds_mcp.runcli.catalog import Catalog, catalog
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, ToolResult, refused


class EmulatorManifests:
    """The registry as emulator mode sees it: an accepted manifest first, else one waiting for its yes. A refused manifest
    (broken, or a name or title shared with another) stays unknown. Never pass this to anything that reaches a console."""

    def __init__(self, registry: ManifestRegistry) -> None:
        self._registry = registry

    def _pending(self, name: str) -> ManifestModel | None:
        if self._registry.digest(name) is not None:
            return None
        return next((e.model for e in self._registry.pending() if e.name == name), None)

    def unaccepted(self, name: str) -> bool:
        """Whether a plan for ``name`` would use a manifest nobody accepted."""
        return self._pending(name) is not None

    def get(self, name: str) -> Manifest | None:
        model = self._pending(name)
        if model is None:
            return self._registry.get(name)
        known = {f.name for f in dataclasses.fields(Manifest)}
        return Manifest(**{k: v for k, v in to_facade(model, ()).items() if k in known})

    def digest(self, name: str) -> str | None:
        model = self._pending(name)
        return model.digest if model else self._registry.digest(name)

    def widening_digest(self, name: str) -> str | None:
        model = self._pending(name)
        return model.widening_digest if model else self._registry.widening_digest(name)


class CliEmuBinding(EmuBinding):
    """An ``EmuBinding`` that plans without a wiring. ``manifests`` is the real registry, or emulator mode's view of it (``get``,
    ``digest``, ``widening_digest``), ``loader`` finds recipes, ``cat`` is a prebuilt catalog (absent: built on the first plan, once)."""

    def __init__(self, *, manifests: ManifestRegistry | EmulatorManifests, loader: Callable[[], RecipeLoader], runs_root: Callable[[], Path],
                 environ: Mapping[str, str], noise: Callable[[], float | None], workdir: Callable[[], Path],
                 cat: Catalog | None = None) -> None:  # fmt: skip
        super().__init__(runs_root=runs_root, environ=environ, noise=noise, workdir=workdir)
        self._manifests = manifests
        self._loader = loader
        self._catalog = cat

    def _specs(self) -> Catalog:
        if self._catalog is None:
            self._catalog = catalog()
        return self._catalog

    def resolve(self, recipe: str, inputs: Mapping[str, str]) -> Plan | ToolResult:
        """The recipe's plan against the app's manifest and the scratch specs, or a REFUSED result (never raises for a
        refusal): ``bad_argument`` for a name that is not ``<app>/<name>``, the loader's or planner's reason for a bad recipe,
        ``recipe_mismatch`` when ``manifests`` knows none for the app."""
        app, slash, name = recipe.partition("/")
        if not slash or not app or not name or "/" in name:
            return refused(Reason.BAD_ARGUMENT, "name a recipe as <app>/<name>")
        try:
            loaded = self._loader().find(app, name)
        except RecipeError as exc:
            return refused(reason_for(exc), exc.text)
        manifest = self._manifests.get(loaded.recipe.app)
        if manifest is None:
            return refused(Reason.RECIPE_MISMATCH, f"no accepted manifest for app {loaded.recipe.app!r}")
        specs, validate, parameters = self._specs()
        try:
            return make_plan(loaded.recipe, manifest, specs, set(specs), validate, lambda _flag: True, inputs,
                             digest=self._manifests.digest(manifest.name) or "",
                             widening_digest=self._manifests.widening_digest(manifest.name) or "", parameters=parameters)  # fmt: skip
        except RecipeError as exc:
            return refused(reason_for(exc), exc.text)
