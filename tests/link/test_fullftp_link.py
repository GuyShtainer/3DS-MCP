"""The link's replace words (FULL-FTP-PLAN 4.2, T4L): "no" writes nothing when one file differs, and equal files go on."""

from __future__ import annotations

from pathlib import Path

from tests.link.test_m6c import ROOT, FakeClock, FakeSd, new_job, run_preflight, scanned  # noqa: F401 - the fixture
from threeds_mcp.files.treejob import TreeFile, TreePlan, preflight


def changes(sd: FakeSd) -> list[tuple[str, str]]:
    return [call for call in sd.calls if call[0] in ("mkdir", "write")]


def other_bytes(item: TreeFile) -> bytes:
    data = Path(item.src).read_bytes()
    return bytes([data[0] ^ 1]) + data[1:]


def one_file(plan: TreePlan) -> TreePlan:
    return TreePlan(plan.root, plan.files[:1], ())


def test_no_refuses_one_difference_of_equal_size_before_anything_is_made(scanned):  # noqa: F811
    plan = scanned(3)
    there, sd = plan.files[2], FakeSd(FakeClock())  # the last one: a job that only looks as it goes would have written two
    sd.files[f"{ROOT}/{there.rel}"] = other_bytes(there)

    job = new_job(plan, sd, sd.clock, replace="no")
    job.run()

    assert (job.state, job.code) == ("failed", "exists") and there.rel in job.message and "1 files" in job.message
    assert changes(sd) == [] and sd.files == {f"{ROOT}/{there.rel}": other_bytes(there)}


def test_no_with_equal_bytes_goes_on_and_hashes_the_file_once(scanned):  # noqa: F811
    plan = scanned(3)
    there, sd = plan.files[0], FakeSd(FakeClock())  # what a paused job leaves behind
    path = f"{ROOT}/{there.rel}"
    sd.files[path] = Path(there.src).read_bytes()

    job = new_job(plan, sd, sd.clock, replace="no")
    job.run()

    assert (job.state, job.skipped, job.files_done) == ("done", 1, 3), job.message
    assert ("write", path) not in sd.calls and sd.calls.count(("hash", path)) == 1
    assert "1 files were already on the card" in job.message and "2 files copied" in job.message


def test_skip_leaves_what_is_there_and_does_not_prove_it(scanned):  # noqa: F811
    plan = scanned(3)
    there, sd = plan.files[1], FakeSd(FakeClock())
    path = f"{ROOT}/{there.rel}"
    sd.files[path] = b"older"

    job = new_job(plan, sd, sd.clock, replace="skip")
    job.run()

    assert (job.state, job.skipped) == ("done", 1), job.message
    assert sd.files[path] == b"older" and ("write", path) not in sd.calls and ("hash", path) not in sd.calls
    assert "left as they are (1 of another size)" in job.message
    assert job.lines[there.rel]["status"] == "left" and job.mismatches == []


def test_preflight_refuses_another_size_only_for_no_and_a_plan_of_one_file_works(scanned):  # noqa: F811
    plan = one_file(scanned(2))
    there, sd = plan.files[0], FakeSd(FakeClock())
    sd.files[f"{ROOT}/{there.rel}"] = b"older"

    refused = preflight(plan, ROOT, sd, lambda op, path, grants: None, ["/3ds"], replace="no")
    assert refused.problems and refused.problems[0].startswith("exists:") and there.rel in refused.problems[0]
    skipped = preflight(plan, ROOT, sd, lambda op, path, grants: None, ["/3ds"], replace="skip")
    assert not skipped.problems and skipped.to_send == 0
    replaced = run_preflight(plan, sd)
    assert not replaced.problems and replaced.to_send == there.size

    del sd.files[f"{ROOT}/{there.rel}"]
    job = new_job(plan, sd, sd.clock, replace="no")
    job.run()
    assert (job.state, job.files_done) == ("done", 1) and sd.files[f"{ROOT}/{there.rel}"] == Path(there.src).read_bytes()
