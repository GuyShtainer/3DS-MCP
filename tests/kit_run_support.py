"""Shared setup of tests/test_plugin_run.py and tests/test_mod_run.py: the kit client on the fake kit app, the run tools' deps with fakes."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.fakes.kitapp import KitAppRig
from threeds_mcp.install import scan
from threeds_mcp.kit.client import KitClient
from threeds_mcp.kit.tools import RunDeps, build_kit_tools
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused

LISTED = "0004000000ABCDEF"  # a made-up id, a `fake` line of tools/r14_fake_ids.txt
OWNED = "0004000000ABCD00"  # likewise: the owned one
KIT = Manifest("kit", "0004000000AABBCD", "kit", save_size=0)
SESSION = object()
OFFLINE = "For offline use on your own console, with software you own."


@dataclass
class Answer:
    yes: bool
    reason: str = ""


@dataclass
class FakeGuard:
    yes: bool = True
    asked: list[str] = field(default_factory=list)

    async def confirm(self, question: str, tool: str) -> Answer:
        self.asked.append(f"{tool}: {question}")
        return Answer(self.yes)


@dataclass
class FakeLog:
    lines: list[tuple[str, ...]] = field(default_factory=list)

    def append(self, action: str, folder: str, words: str, result: str) -> None:
        self.lines.append((action, folder, words, result))


class Manifests:
    def __init__(self) -> None:
        self.by_name = {"listed-app": Manifest("listed-app", LISTED, "listed"), "own-app": Manifest("own-app", OWNED, "own")}

    def get(self, name: str) -> Manifest | None:
        return self.by_name.get(name)


class Arm:
    """``Arming`` for the kit client and the run tools: the launch of the kit app runs the fake; a launch of the title is only noted."""

    def __init__(self, rig: KitAppRig) -> None:
        self.rig, self.title_launches, self.catches = rig, [], []
        self.kills: list[str] = []
        self.killable = True
        self.close_refused = False  # LF-CLOSE: the real arming's kill raises this while the title is still listed

    async def launch(self, session: Any, manifest: Manifest, *, catch: bool = False) -> Any:
        if manifest.name == KIT.name:
            return await self.rig.launch(session, manifest, catch=catch)
        self.title_launches.append(manifest.name)
        self.catches.append(catch)
        from threeds_mcp.server.facade import ProcessInfo  # noqa: PLC0415

        return ProcessInfo(9, manifest.process_name)

    async def owe_disarm(self, session: Any, name: str) -> str | None:
        return await self.rig.owe_disarm(session, name)

    async def kill(self, session: Any, manifest: Manifest) -> bool:
        self.kills.append(manifest.name)
        if self.close_refused:
            raise Refused(Reason.CLOSE_FROM_HOME, "close it from HOME")
        return self.killable


@dataclass
class Rig:
    rig: KitAppRig
    client: KitClient
    deps: RunDeps
    guard: FakeGuard
    log: FakeLog
    ledger: EffectLedger
    arm: Arm
    tools: dict[str, Any]
    vetted: list[Path] = field(default_factory=list)


async def _owned_is_the_one(session: Any, title: str) -> bool:
    return title == OWNED


async def _owned_any(session: Any, title: str) -> bool:
    return True


def make(tmp_path: Path, *, hits: tuple[scan.Hit, ...] = (), untracked: str | None = None, guard_yes: bool = True, owned_check: bool = True, run_dir: Path | None = None, owned: Any = None) -> Rig:
    rig = KitAppRig()
    rig.app.allow(f"{LISTED}\n{OWNED}\n")
    rig.app.owned("0004000000abcd00 1 4096\nend = 1\n")
    ledger = EffectLedger(tmp_path / "eff", "r1")
    arm = Arm(rig)
    client = KitClient("n1", tmp_path, rig, rig.processes, arm, KIT, effects=ledger, run_id="r1", poll_s=0.0, max_polls=3)
    guard, log, seen = FakeGuard(guard_yes), FakeLog(), []

    def vet(path: Path) -> scan.Vetted:
        seen.append(path)
        if untracked is not None:
            raise scan.Untracked(untracked)
        return scan.Vetted(path.read_bytes(), None, hits)  # type: ignore[arg-type]

    deps = RunDeps(Manifests(), arm, "n1", ledger, vet=vet, owned=owned or (_owned_is_the_one if owned_check else _owned_any),
                   guard_of=lambda session: guard, log=log, catch_live=lambda: False, faulted=lambda t: False, run_dir=lambda: run_dir,
                   kill=arm.kill)
    tools = {s.name: s.fn for s in build_kit_tools(client, deps)}
    return Rig(rig, client, deps, guard, log, ledger, arm, tools, seen)
