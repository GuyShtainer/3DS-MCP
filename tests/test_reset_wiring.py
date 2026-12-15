"""K12 through the real ``_reset_deps``: the extras lister uses the delete wall (S5, N13), the install key (S1) and the job wait (N10)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.link import client as link
from threeds_mcp.server.results import ResultClass
from threeds_mcp.server.wiring import _reset_deps

pytestmark = pytest.mark.anyio
GRANTED = ["/3ds/demo"]
ENTRY = SimpleNamespace  # name, size, is_dir, mtime


class FakeRunner:
    """Runs the call at once on a fake link, as LinkRunner.run does after the connect, and renders its Settled."""

    def __init__(self) -> None:
        self.grants = SimpleNamespace(folders=list(GRANTED))
        self.decided: list[str] = []

    async def decide(self, tool: str, *, link_only: bool = False) -> Any:
        self.decided.append(tool)
        return SimpleNamespace(refusal=None, route="link")

    async def run(self, session: Any, tool: str, what: str, call: Any, *, decision: Any, render_with: Any, margin_s: float, **_: Any) -> Any:
        return render_with(call(object(), 5.0))


class FakeOps:
    listed: list[str] = []

    def __init__(self, lk: Any) -> None:
        pass

    def list(self, path: str, budget_s: float) -> link.Settled:
        FakeOps.listed.append(path)
        return link.Settled(link.ResultKind.OK, "ok", "listed", value=[ENTRY(name="old.bin", size=3, is_dir=False, mtime=0)])


class FakeJobs:
    def __init__(self) -> None:
        self.asked: list[Any] = []

    def get(self, job_id: Any) -> Any:
        self.asked.append(job_id)
        return None


def deps(manifests: Any = None, jobs: Any = None) -> Any:
    FakeOps.listed = []
    runner = FakeRunner()
    manifests = manifests or SimpleNamespace(get=lambda app: SimpleNamespace(title_id="0004000000000001"))
    return _reset_deps([], SimpleNamespace(), jobs or FakeJobs(), runner.grants, LinkFiles(runner), manifests, ops_of=FakeOps)  # type: ignore[arg-type]


async def test_s5_the_extras_walk_lists_a_granted_folder_with_the_delete_wall() -> None:
    result = await deps().ls(None, "/3ds/demo/data")
    assert result.cls is ResultClass.OK, result.text
    assert [row["name"] for row in result.data["entries"]] == ["old.bin"] and FakeOps.listed == ["/3ds/demo/data"]


async def test_s5_a_folder_outside_the_grants_is_refused_before_any_list() -> None:
    result = await deps().ls(None, "/luma/config")
    assert result.cls is not ResultClass.OK and FakeOps.listed == []


async def test_n10_an_empty_job_id_never_asks_the_job_list() -> None:
    jobs = FakeJobs()
    state, message = await deps(jobs=jobs).wait_job("")
    assert state == "unknown" and "job id" in message and jobs.asked == []  # jobs.get(None) would have answered the newest job


async def test_s1_the_install_key_names_the_title_and_the_console_not_the_profile() -> None:
    d = deps()
    assert d.install_key("demo") == d.install_key("demo") and "0004000000000001" in d.install_key("demo")
    assert d.install_key("demo") != deps(SimpleNamespace(get=lambda app: SimpleNamespace(title_id="0004000000000002"))).install_key("demo")


async def test_n2_is_running_compares_names_the_way_the_process_list_does() -> None:
    """K16-FIXN2: the manifest name "3DS-MCP kit" and the listed `3DS-MCP` are one process."""
    client = SimpleNamespace(
        resolve_target=lambda app: SimpleNamespace(process_name="3DS-MCP kit"),
        processes=_listed,
    )
    runner = FakeRunner()
    rd = _reset_deps([], client, FakeJobs(), runner.grants, LinkFiles(runner), SimpleNamespace(), ops_of=FakeOps)  # type: ignore[arg-type]
    assert await rd.is_running("kit") is True


async def _listed() -> list[Any]:
    return [SimpleNamespace(pid=5, name="3DS-MCP")]
