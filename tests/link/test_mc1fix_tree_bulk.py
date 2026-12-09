"""MC-1-FIX S6: a folder copy holds ``bulk.lock`` for the whole job (the job thread gives it back), and a second one on another
console is REFUSED ``bulk_busy`` naming the first."""

from __future__ import annotations

import pytest

from tests.link.test_m6c import make_tree, rig_for, wait_for_job  # noqa: F401 - rig_for is the fixture of test_m6c's rig
from threeds_mcp.files import treejob
from threeds_mcp.server.budgets import release_bulk, take_bulk
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


async def test_tree_put_is_refused_bulk_busy_while_another_console_holds_the_lock(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])
    t = rig_for()
    src = make_tree(tmp_path, 2)
    held = take_bulk("n2", "n3ds_tree_put")  # another console's job
    try:
        text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-bulk")
    finally:
        release_bulk(held)
    assert text.startswith("REFUSED") and "bulk_busy" in text and "n2" in text, text
    assert t.jobs.get(None) is None  # no job was started


class Deferred:
    """A thread stand-in that does not run its target until the test says so (the job is "running" and holds its lock)."""

    def __init__(self, target, name, daemon):
        self.target, self.name = target, name

    def start(self):
        pass

    def join(self, timeout=None):
        pass


async def test_a_running_tree_job_holds_the_lock_and_gives_it_back_when_it_ends(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])
    holder = {}

    def factory(target, name, daemon):
        holder["thread"] = Deferred(target, name, daemon)
        return holder["thread"]

    t = rig_for(jobs=treejob.TreeJobs(thread_factory=factory))
    src = make_tree(tmp_path, 3)
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-hold")
    assert text.startswith("OK"), text
    with pytest.raises(Refused) as caught:  # the job exists and has not run: it already holds the Mac's bulk budget
        take_bulk("n2", "n3ds_tree_put")
    assert caught.value.reason is Reason.BULK_BUSY
    holder["thread"].target()  # the job runs to its end
    assert t.jobs.get(None).state == "done"
    release_bulk(take_bulk("n2", "n3ds_tree_put"))  # free again
