"""The ``3ds-mcp run`` command line (B4 plan sections 2.1, 2.4 to 2.8, 4.2).

``add_run(sub)`` adds the sub-command to ``cli.py``'s parser; ``run_main(args)`` runs it and returns the exit code. It
only wires the wave-1 and wave-2 modules together: selection (``select``), the emulator batch (``emu``), report mode
(``reportmode``), the private batch index and the K8 comparison (``batch``), the reports (``report``), the scrubber
(``scrub``) and the exit-code rule (``exitcode``). Hardware mode parses, then refuses with a plain line: CL2 builds it.

Whatever goes wrong after the batch started is a code, never a stack trace: SIGINT and SIGTERM end the command with 4
(``interrupted``), any other exception with 6 after the modes' own cleanup, and an UNKNOWN outcome always wins (3). Every
line that reaches stdout or stderr goes through ``Scrub``; the heavy modules are imported only when a mode needs them,
so adding the sub-command costs the other commands nothing.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

from threeds_mcp.config import ConfigError, resolve_host, state_dir
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.exitcode import exit_code
from threeds_mcp.runcli.scrub import REASON_CODES, REPO_SOURCE, Scrub

if TYPE_CHECKING:
    from threeds_mcp.runcli.select import Selected

MODES = ("emulator", "hardware", "report")
HARDWARE_TEXT = "hardware mode is not built in this version"
CATALOG_TEXT = "planned against: full catalog (estimate)"
MIN_KNOWN_CHARS = 2
TRACEBACK_LINES = 40
BATCH_ID_TRIES = 60


class _Usage(Exception):
    """A command line that cannot run (exit 2). The text is safe to print after scrubbing."""


class _Interrupted(BaseException):
    """SIGINT or SIGTERM arrived. A ``BaseException`` so no ``except Exception`` in a library can swallow it."""


@dataclass(frozen=True)
class RunDeps:
    """The outside world of one command, each field ``None`` for the real thing (the seams of the tests)."""

    environ: Mapping[str, str] | None = None
    loader: Callable[[], Any] | None = None
    runs_root: Path | None = None
    host: Callable[[], str] | None = None
    emulator: Callable[..., list[Outcome]] | None = None
    resolve: Callable[[str, Mapping[str, str]], Any] | None = None
    now: Callable[[], datetime] | None = None


class _Tally:
    """What the command knows so far, so an exception or a signal can still be turned into the right code."""

    def __init__(self) -> None:
        self.outcomes: list[Outcome] = []
        self.scrub: Scrub | None = None


def add_run(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """The ``run`` sub-command: run recipes headless and write CI reports (item mcp-345)."""
    run = sub.add_parser(
        "run", help="run recipes in CI: JUnit and Markdown reports, an exit code per outcome (see docs/user/run.md)",
        description="3ds-mcp run RECIPE... (--emulator | --hardware) | --report RUN...  "
                    "RECIPE is <app>/<name> or a glob like <app>/*; put the names before the options.",
    )  # fmt: skip
    run.add_argument("targets", nargs="*", metavar="RECIPE", help="recipes (<app>/<name> or a glob); with --report: run folder names")
    run.add_argument("--emulator", action="store_true", help="run on the headless emulator (no console, no guard)")
    run.add_argument("--hardware", action="store_true", help="run on the console (not built in this version)")
    run.add_argument("--report", action="store_true", help="only report: the names are finished run folders")
    run.add_argument("--take-over", action="store_true", dest="take_over", help="hardware: bind over another client's lease")
    run.add_argument("--bind-wait", type=int, default=300, metavar="S", dest="bind_wait",
                     help="hardware: seconds to wait for the grant (default 300, at most 900)")  # fmt: skip
    run.add_argument("--junit", type=Path, metavar="FILE", help="write a JUnit XML report")
    run.add_argument("--md", type=Path, metavar="FILE", help="write a Markdown report")
    run.add_argument("--input", action="append", metavar="KEY=VALUE", help="a recipe input, for every recipe (repeatable)")
    run.add_argument("--baseline", metavar="BATCH|last", help="compare with an earlier batch of the same kind (K8)")
    run.add_argument("--fail-on-diff", action="store_true", dest="fail_on_diff", help="exit 1 when the comparison finds a difference")
    run.add_argument("--allow-unproven", action="store_true", dest="allow_unproven", help="UNPROVEN counts as PASS")
    run.add_argument("--stop-on-fail", action="store_true", dest="stop_on_fail", help="stop after the first FAIL")
    run.add_argument("--list", action="store_true", dest="list_only", help="print the selection and each plan's lease need; run nothing")


def run_main(args: argparse.Namespace, deps: RunDeps | None = None) -> int:
    """Run the command ``add_run`` parsed and return its exit code (plan section 2.4). Never raises."""
    deps = deps or RunDeps()
    tally = _Tally()
    interrupted = False
    try:
        with _signals():
            return _execute(args, deps, tally)
    except (_Interrupted, KeyboardInterrupt):
        interrupted = True
        print("3ds-mcp run: interrupted", file=sys.stderr)
    except Exception:  # noqa: BLE001 - M-6: after cleanup, a bug is exit 6 with a scrubbed traceback, never a raw one
        _print_traceback(tally, deps, args)
    return exit_code(tally.outcomes, allow_unproven=args.allow_unproven, fail_on_diff=args.fail_on_diff,
                     refused_before_run=False, runner_error=not interrupted, interrupted=interrupted)  # fmt: skip


@contextmanager
def _signals() -> Iterator[None]:
    """Turn the first SIGINT or SIGTERM into ``_Interrupted``; later ones during the cleanup are ignored. Handlers are
    put back on the way out. Off the main thread nothing can be installed, so nothing is."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    fired = False

    def handler(number: int, _frame: FrameType | None) -> None:
        nonlocal fired
        if fired:
            return
        fired = True
        raise _Interrupted(signal.Signals(number).name)

    previous = {number: signal.signal(number, handler) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, old in previous.items():
            if old is not None:
                signal.signal(number, old)


def _print_traceback(tally: _Tally, deps: RunDeps, args: argparse.Namespace) -> None:
    """The exit-6 report: the exception's type and a scrubbed traceback on stderr (T11e)."""
    scrub = tally.scrub or Scrub(_host(deps, args), "", ())
    kind = sys.exc_info()[0]
    print(f"3ds-mcp run: runner error ({kind.__name__ if kind else 'unknown'}); the run stopped", file=sys.stderr)
    for line in traceback.format_exc().splitlines()[-TRACEBACK_LINES:]:
        print(scrub.text(line), file=sys.stderr)


def _host(deps: RunDeps, args: argparse.Namespace) -> str:
    """The configured console address, only so the scrubber can remove it; empty when none is configured."""
    try:
        return deps.host() if deps.host else resolve_host(getattr(args, "host", None))
    except (ConfigError, OSError):  # m13: an unreadable console.toml is no reason for a raw traceback
        return ""


def _execute(args: argparse.Namespace, deps: RunDeps, tally: _Tally) -> int:
    try:
        mode = _mode(args)
        inputs = _inputs(args.input or [])
        if mode == "hardware":
            raise _Usage(HARDWARE_TEXT)
        loader = deps.loader() if deps.loader else _default_loader()
        tally.scrub = scrub = _build_scrub(loader, _host(deps, args))
    except _Usage as exc:
        print(f"3ds-mcp run: {exc}", file=sys.stderr)
        return 2
    try:
        return _go(args, deps, tally, mode, inputs, loader, scrub)
    except _Usage as exc:
        print(f"3ds-mcp run: {scrub.text(str(exc))}", file=sys.stderr)
        return 2


def _mode(args: argparse.Namespace) -> str:
    """``emulator``, ``hardware`` or ``report``; ``list`` for ``--list`` (which needs no mode)."""
    chosen = [m for m in MODES if getattr(args, m)]
    if args.list_only:
        if args.report or len(chosen) > 1:
            raise _Usage("--list does not go with --report or with two modes")
        return "list"
    if len(chosen) != 1:
        raise _Usage("name exactly one of --emulator, --hardware or --report")
    return chosen[0]


def _inputs(items: Sequence[str]) -> dict[str, str]:
    from threeds_mcp.recipes.emu_bind import HARNESS_ONLY_ARGS  # noqa: PLC0415

    out: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise _Usage("--input is KEY=VALUE")
        if key in HARNESS_ONLY_ARGS:
            raise _Usage(f"--input {key} is an emulator switch, not a recipe input")
        out[key] = value
    return out


def _default_loader() -> Any:
    from threeds_mcp.manifests.registry import default_recipes_dir  # noqa: PLC0415
    from threeds_mcp.recipes.loader import RecipeLoader  # noqa: PLC0415

    return RecipeLoader(default_recipes_dir(), state_dir())


def _build_scrub(loader: Any, host: str) -> Scrub:
    """The scrubber of this command: the configured host, and every string of a recipe that is not from the repo (its app,
    name and step ids, 2 characters or more; matched as whole tokens, so a short name cannot mangle a longer word)."""
    known: set[str] = set()
    for entry in loader.listing():
        if entry.source == REPO_SOURCE or not entry.app:
            continue
        known.update((entry.app, entry.name))
        if entry.status == "ok":
            try:
                known.update(step.id for step in loader.find(entry.app, entry.name).recipe.all_steps)
            except Exception:  # noqa: BLE001 - a recipe that cannot be read adds no step ids; its app and name are already known
                continue
    return Scrub(host, "", sorted(s for s in known if len(s) >= MIN_KNOWN_CHARS))


def _go(args: argparse.Namespace, deps: RunDeps, tally: _Tally, mode: str, inputs: dict[str, str], loader: Any, scrub: Scrub) -> int:
    root = deps.runs_root if deps.runs_root is not None else state_dir() / "runs"
    environ = deps.environ if deps.environ is not None else os.environ
    if mode == "list":
        return _list(args, deps, root, environ, loader, scrub, inputs)
    from threeds_mcp.runcli.batch import BatchIndex  # noqa: PLC0415

    index = BatchIndex(root)
    shas: dict[str, str] = {}
    if mode == "report":
        outcomes, shas = _report(args, root, loader)
        base = _baseline(args, index, mode, deps)
    else:
        selected = _select(loader, args.targets)
        base = _baseline(args, index, mode, deps)
        build = _read_build(environ)
        runner = deps.emulator or _real_emulator(deps, root, environ, tally)
        outcomes = runner(selected, inputs, root, build, environ, stop_on_fail=args.stop_on_fail)
        shas = {f"{s.entry.app}/{s.entry.name}": getattr(s.loaded, "sha256", "") for s in selected}
    tally.outcomes = list(outcomes)
    batch_id, base_doc = base
    refused_before_run = bool(outcomes) and all(o.cause == "plan" for o in outcomes)
    return _finish(args, tally, mode, batch_id, base_doc, shas, scrub, root, index, refused_before_run)


def _select(loader: Any, targets: Sequence[str]) -> list[Selected]:
    from threeds_mcp.runcli.select import SelectError, select  # noqa: PLC0415 - heavy (recipes.loader pulls in mcp); the hook must not import it

    try:
        return select(loader, list(targets))
    except SelectError as exc:
        raise _Usage(str(exc)) from None


def _report(args: argparse.Namespace, root: Path, loader: Any) -> tuple[list[Outcome], dict[str, str]]:
    from threeds_mcp.runcli.reportmode import ReportRefused, report_runs_with_sha  # noqa: PLC0415

    try:
        return report_runs_with_sha(args.targets, root, loader)
    except ReportRefused as exc:
        raise _Usage(str(exc)) from None


def _read_build(environ: Mapping[str, str]) -> Any:
    from threeds_mcp.recipes.emu_bind import read_build  # noqa: PLC0415

    return read_build(environ)


def _real_emulator(deps: RunDeps, root: Path, environ: Mapping[str, str], tally: _Tally) -> Callable[..., list[Outcome]]:
    """The real emulator runner; each finished recipe is appended to ``tally.outcomes`` as it ends (m1)."""
    from threeds_mcp.runcli.emu import run_emulator_cli  # noqa: PLC0415

    def run_with_tally(*a: Any, **k: Any) -> list[Outcome]:
        if deps.resolve is not None:
            k["resolve"] = deps.resolve
        return run_emulator_cli(*a, partial=tally.outcomes, **k)

    return run_with_tally


def _baseline(args: argparse.Namespace, index: Any, mode: str, deps: RunDeps) -> tuple[str, dict[str, Any] | None]:
    """The new batch's id (never one that exists) and the baseline batch, checked before anything runs."""
    from threeds_mcp.runcli.batch import BatchError, BatchIndex, find_baseline  # noqa: PLC0415

    now = deps.now() if deps.now else datetime.now(UTC)
    taken = set(index.ids())
    try:
        batch_id = next(i for i in (BatchIndex.new_id(mode, now + timedelta(seconds=n)) for n in range(BATCH_ID_TRIES)) if i not in taken)
        return batch_id, (find_baseline(index, mode, batch_id, args.baseline) if args.baseline else None)
    except (BatchError, StopIteration) as exc:
        raise _Usage(str(exc) or "no free batch id") from None


def _list(args: argparse.Namespace, deps: RunDeps, root: Path, environ: Mapping[str, str], loader: Any, scrub: Scrub,
          inputs: Mapping[str, str]) -> int:  # fmt: skip
    """``--list``: the selection with public labels and each plan's lease need; nothing runs, nothing is written."""
    from threeds_mcp.runcli.lease import batch_need_s  # noqa: PLC0415

    selected = _select(loader, args.targets)
    resolve = deps.resolve or _default_resolve(loader, root, environ)
    print(CATALOG_TEXT)
    plans = []
    for item in selected:
        planned = resolve(f"{item.entry.app}/{item.entry.name}", inputs)
        if hasattr(planned, "lease_required_s"):
            plans.append(planned)
            print(f"{item.label}  lease {int(planned.lease_required_s)} s")  # a public label is never scrubbed
        else:
            reason = planned.reason.value if getattr(planned, "reason", None) else "refused"
            print(f"{item.label}  plan refused: {reason if reason in REASON_CODES else 'refused'}")
    if plans and len(plans) == len(selected):
        print(f"batch lease need: {int(batch_need_s(plans))} s (60 s extra per recipe)")
    return 0


def _default_resolve(loader: Any, root: Path, environ: Mapping[str, str]) -> Callable[[str, Mapping[str, str]], Any]:
    from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir  # noqa: PLC0415
    from threeds_mcp.runcli.emuplan import CliEmuBinding  # noqa: PLC0415

    binding = CliEmuBinding(manifests=ManifestRegistry(state_dir(), recipes_dir=default_recipes_dir()), loader=lambda: loader,
                            runs_root=lambda: root, environ=environ, noise=lambda: None, workdir=lambda: root / "_jobs")  # fmt: skip
    return binding.resolve


def _index_doc(outcomes: Sequence[Outcome], shas: Mapping[str, str], mode: str, batch_id: str) -> dict[str, Any]:
    """The batch index's shape in memory, for ``compare`` (the file is written once, with the final exit code)."""
    return {"batch_id": batch_id, "mode": mode, "recipes": [
        {"key": o.key, "sha256": shas.get(o.key, ""), "source": o.source, "run": o.run_private, "verdict": o.verdict.value,
         "reason": o.reason, "skipped": list(o.skipped)} for o in outcomes]}  # fmt: skip


def _compare(root: Path, tally: _Tally, mode: str, batch_id: str, base: dict[str, Any], shas: Mapping[str, str]) -> str:
    """Put each pair's difference count on its outcomes (K8); return the line to print. A diff never changes a verdict."""
    from threeds_mcp.runcli import batch  # noqa: PLC0415

    result = batch.compare(root, base, _index_doc(tally.outcomes, shas, mode, batch_id))
    counts = {(p["key"], p.get("n", 0)): p["count"] for p in result["pairs"] if "count" in p}
    seen: dict[str, int] = {}
    updated = []
    for o in tally.outcomes:
        n = seen.get(o.key, 0)
        seen[o.key] = n + 1
        updated.append(replace(o, diff={"differences": counts[o.key, n]} if counts.get((o.key, n)) else {}) if (o.key, n) in counts else o)
    tally.outcomes = updated
    lost = sum(1 for p in result["pairs"] if "incomparable" in p)
    extra = f", {lost} incomparable" if lost else ""
    passed = base.get("skipped_unreadable")
    note = f"; skipped unreadable batch {', '.join(str(i) for i in passed)}" if isinstance(passed, list) and passed else ""
    return (f"baseline: {base['batch_id']}: {len(result['pairs']) - lost} pair(s), {result['differences']} difference(s), "
            f"{len(result['unpaired'])} not paired{extra}{note}")  # fmt: skip


def _finish(args: argparse.Namespace, tally: _Tally, mode: str, batch_id: str, base: dict[str, Any] | None, shas: Mapping[str, str],
            scrub: Scrub, root: Path, index: Any, refused_before_run: bool) -> int:  # fmt: skip
    """Compare, decide the code, write the reports and the index, print the summary."""
    baseline_line = ""
    if args.baseline:
        baseline_line = _compare(root, tally, mode, batch_id, base, shas) if base is not None else "baseline: no baseline"
    outcomes = tally.outcomes
    code = exit_code(outcomes, allow_unproven=args.allow_unproven, fail_on_diff=args.fail_on_diff,
                     refused_before_run=refused_before_run, runner_error=False, interrupted=False)  # fmt: skip
    catalog = CATALOG_TEXT if mode == "emulator" else ""
    from threeds_mcp.runcli.batch import BatchError  # noqa: PLC0415

    written = code
    stored: list[bool] = []

    def store() -> None:
        _store_index(root, index, batch_id, mode, outcomes, written, shas, catalog, base)
        stored.append(True)

    code = _write_index(scrub, code, store)
    code = _write_reports(args, outcomes, scrub, mode, batch_id, catalog, code)
    if stored and code != written:  # m-d: the report step moved the code; the index carries the final one
        with contextlib.suppress(OSError, BatchError):
            index.rewrite(batch_id, code)
    _summary(scrub, outcomes, mode, batch_id, baseline_line, code)
    return code


def _store_index(root: Path, index: Any, batch_id: str, mode: str, outcomes: Sequence[Outcome], code: int, shas: Mapping[str, str],
                 catalog: str, base: dict[str, Any] | None) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)  # BatchIndex makes only _batches, not the runs folder above it
    index.write(batch_id, mode, outcomes, exit_code=code, recipe_sha=shas, catalog_kind=catalog,
                build_id=next((o.build for o in outcomes if o.build), ""), baseline=base["batch_id"] if base else "")  # fmt: skip


def _write_index(scrub: Scrub, code: int, write: Callable[[], None]) -> int:
    """Write the batch index first, so a lost index is known before the reports carry the final code. A disk error is exit 4
    (output not writable, m7); 1, 2 and 3 stay."""
    try:
        write()
    except OSError as exc:
        print(f"3ds-mcp run: cannot write the batch index: {scrub.text(exc.strerror or type(exc).__name__)}", file=sys.stderr)
        return 4 if code in (0, 5) else code
    return code


def _write_reports(args: argparse.Namespace, outcomes: Sequence[Outcome], scrub: Scrub, mode: str, batch_id: str, catalog: str,
                   code: int) -> int:  # fmt: skip
    """Write the JUnit and Markdown files asked for; a file that cannot be written turns 0 or 5 into 4 (not run,
    infrastructure) and is named on stderr without its path. The Markdown file carries the final code."""
    from threeds_mcp.runcli import report  # noqa: PLC0415

    if args.junit is not None:
        code = _try_write(scrub, code, lambda: report.write_junit(args.junit, outcomes, scrub, mode=mode))
    if args.md is not None:
        code = _try_write(scrub, code, lambda: report.write_markdown(args.md, outcomes, scrub, mode=mode, batch_id=batch_id,
                                                                     exit_code=code, catalog=catalog))  # fmt: skip
    return code


def _try_write(scrub: Scrub, code: int, write: Callable[[], None]) -> int:
    from threeds_mcp.runcli.report import ReportWriteError  # noqa: PLC0415

    try:
        write()
    except ReportWriteError as exc:
        print(f"3ds-mcp run: {scrub.text(str(exc))}", file=sys.stderr)
        return 4 if code in (0, 5) else code  # 1, 2 and 3 are worse than a lost report and stay
    return code


def _summary(scrub: Scrub, outcomes: Sequence[Outcome], mode: str, batch_id: str, baseline_line: str, code: int) -> None:
    print(f"3ds-mcp run ({mode}): batch {batch_id}")
    for clean in (scrub.outcome(o) for o in outcomes):
        parts = [clean.label, clean.verdict.value, clean.reason or clean.cause]
        if clean.step >= 0:
            parts.append(f"step {clean.step}")
        if clean.run_public:
            parts.append(f"run {clean.run_public}")
        print("  ".join(p for p in parts if p))
    print("counts: " + ", ".join(f"{v.value} {sum(1 for o in outcomes if o.verdict is v)}" for v in Verdict))
    if baseline_line:
        print(baseline_line)
    print(f"exit {code}")


__all__ = ["RunDeps", "add_run", "run_main"]
