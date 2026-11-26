"""A rig for the four recipe tools: ``Rig`` from the session tests, a fake loader and the fake gate's lock, and a fake gate session."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

from tests.test_recipe_runner import FakeExec, FakeParent
from tests.test_recipe_session import Rig
from threeds_mcp.recipes import tools as tools_mod
from threeds_mcp.recipes.loader import LoadEntry
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.recipes.tools import build_recipe_tools
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, Refused


class FakeLoader:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig

    def find(self, app: str, name: str):
        if (app, name) == (self.rig.loaded.app, self.rig.loaded.name):
            return self.rig.loaded
        raise RecipeError("unreadable", f"no recipe {app}/{name} found")

    def listing(self):
        r = self.rig.loaded
        return [LoadEntry(r.app, r.name, r.source, r.path, "ok", "", r.recipe.title, r.recipe.revision)]


class FakeLock:
    generation = 0

    def __init__(self) -> None:
        self.holder: Any = None
        self.taken = 0
        self.error: Exception | None = None

    def acquire(self):
        if self.error is not None:
            raise self.error
        if self.holder is None:
            self.taken += 1
        return self.holder


class FakeSession:
    """What a SAFETY or CONSOLE body is handed: a budget and ``recheck``."""

    def __init__(self, lease_s: float | None = 3600.0, budget: ToolBudget = ToolBudget(60.0, 0.0), during: Any = None) -> None:
        self.lease_s, self.budget, self.rechecks, self.during = lease_s, budget, [], during

    async def recheck(self, lease_required_s: float | None = None):
        self.rechecks.append(lease_required_s)
        if self.during is not None:
            self.during()  # something happens while the lease is being read (a foreign call)
        if self.lease_s is None:
            raise Refused(Reason.LEASE_NONE, "grant a lease in the guard window")
        if lease_required_s is not None and self.lease_s < lease_required_s:
            raise Refused(Reason.LEASE_SHORT, f"lease {self.lease_s:.1f} s < required {lease_required_s:.1f} s")


class ToolRig(Rig):
    def __init__(self, tmp_path: Path, *a: Any, **k: Any) -> None:
        super().__init__(tmp_path, *a, **k)
        self.lock = FakeLock()
        self.gate.lock = types.SimpleNamespace(generation=0, acquire=self.lock.acquire)
        self.services.loader = lambda: FakeLoader(self)  # type: ignore[method-assign]
        self.observers: list[Any] = []
        self.gate.add_observer = self._add_observer
        self.specs_by_name = {s.name: s for s in build_recipe_tools(lambda: self.services)}

    def _add_observer(self, fn):
        self.observers.append(fn)
        return lambda: self.observers.remove(fn) if fn in self.observers else None

    def tool(self, name: str):
        return self.specs_by_name[name].fn


class NextSession(FakeParent):
    """The session of an ``n3ds_recipe_next`` call: the runner's fake parent, with the budget the real spec computes now."""

    def __init__(self, rig: "ToolRig", **kw: Any) -> None:
        super().__init__(**kw)
        self.budget = rig.specs_by_name["n3ds_recipe_next"].budget_for({})
        self.absorbed: list[Any] = []

    def absorb_class(self, cls: Any, reason: Any, *, acts: Any = None) -> None:
        self.absorbed.append((cls, reason))


def patch_runner(rig: ToolRig, monkeypatch: Any) -> FakeExec:
    """Make ``start_recipe`` hand the runner a fake executor (the real one needs a gate) and remember the runner in ``rig.runner``."""
    rig.exec = FakeExec()
    rig.runner = None
    real = tools_mod.start_recipe

    def wrapped(*a: Any, **k: Any):
        runner = real(*a, **k)
        runner._exec = rig.exec  # noqa: SLF001
        rig.runner = runner
        return runner

    monkeypatch.setattr(tools_mod, "start_recipe", wrapped)
    return rig.exec
