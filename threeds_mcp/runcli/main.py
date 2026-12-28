"""The ``3ds-mcp run`` command line (B4 plan sections 2.1, 2.4 to 2.8, 4.2).

``add_run(sub)`` adds the sub-command to ``cli.py``'s parser; ``run_main(args)`` runs it and returns the exit code. It
only wires the wave-1 and wave-2 modules together: selection (``select``), the emulator batch (``emu``), report mode
(``reportmode``), the private batch index and the K8 comparison (``batch``), the reports (``report``), the scrubber
(``scrub``) and the exit-code rule (``exitcode``). Hardware mode (``--hardware``) starts and runs the batch through
``hwstart`` and ``hardware``, which load only when that mode runs.

Whatever goes wrong after the batch started is a code, never a stack trace: SIGINT and SIGTERM end the command with 4
(``interrupted``), any other exception with 6 after the modes' own cleanup, and an UNKNOWN outcome always wins (3). Every
line that reaches stdout or stderr goes through ``Scrub``; the heavy modules are imported only when a mode needs them,
so adding the sub-command costs the other commands nothing.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

from threeds_mcp.config import ONE_CONSOLE_ID, ConfigError, console_state_dir, resolve_host, state_dir, validate_console_id
from threeds_mcp.runcli.codes import UNACCEPTED_TEXT, Outcome, Verdict
from threeds_mcp.runcli.exitcode import exit_code
from threeds_mcp.runcli.scrub import REASON_CODES, REPO_SOURCE, Scrub

if TYPE_CHECKING:
    from threeds_mcp.runcli.select import Selected

MODES = ("emulator", "hardware", "report")
HOST_WITH_HARDWARE_TEXT = "the hardware runner uses the configured console (--console ID), not --host"
CONSOLE_MODE_TEXT = "--console goes with --hardware or --report only"
BIND_WAIT_MAX_S = 900
CATALOG_TEXT = "planned against: full catalog (estimate)"
MIN_KNOWN_CHARS = 2
TRACEBACK_LINES = 40
BATCH_ID_TRIES = 60


class _Usage(Exception):
    """A command line that cannot run (exit 2). The text is safe to print after scrubbing."""


class _Interrupted(BaseException):
    """SIGINT or SIGTERM arrived. A ``BaseException`` so no ``except Exception`` in a library can swallow it."""


@dataclass
class HwRun:
    """What the hardware seam hands back: the outcomes (in selection order), whether a signal ended the batch, the exit code a
    refusal forces (0: none; 2, 3 or 4) with its one plain line, and the slot's runs folder once the start got that far."""

    outcomes: list[Outcome]
    interrupted: bool = False
    forced: int = 0
    message: str = ""
    runs_root: Path | None = None


@dataclass(frozen=True)
class RunDeps:
    """The outside world of one command, each field ``None`` for the real thing (the seams of the tests)."""

    environ: Mapping[str, str] | None = None
    loader: Callable[[], Any] | None = None
    runs_root: Path | None = None
    host: Callable[[], str] | None = None
    emulator: Callable[..., list[Outcome]] | None = None
    hardware: Callable[..., HwRun] | None = None
    resolve: Callable[[str, Mapping[str, str]], Any] | None = None
    now: Callable[[], datetime] | None = None


@dataclass
class _Ctx:
    """What a batch that has started needs to be written, also after a fault. ``base`` is (new batch id, baseline batch or None);
    None until the runs folder is known."""

    mode: str
    root: Path
    started_at: datetime
    selected: Sequence[Selected] = ()
    shas: Mapping[str, str] = field(default_factory=dict)
    base: tuple[str, dict[str, Any] | None] | None = None


class _Tally:
    """What the command knows so far, so an exception or a signal can still be turned into the right code."""

    def __init__(self) -> None:
        self.outcomes: list[Outcome] = []
        self.scrub: Scrub | None = None
        self.batch: _Ctx | None = None


def add_run(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """The ``run`` sub-command: run recipes headless and write CI reports (item mcp-345)."""
    run = sub.add_parser(
        "run", help="run recipes in CI: JUnit and Markdown reports, an exit code per outcome (see docs/user/run.md)",
        description="3ds-mcp run RECIPE... (--emulator | --hardware) | --report RUN...  "
                    "RECIPE is <app>/<name> or a glob like <app>/*; put the names before the options.",
    )  # fmt: skip
    run.add_argument("targets", nargs="*", metavar="RECIPE", help="recipes (<app>/<name> or a glob); with --report: run folder names")
    run.add_argument("--emulator", action="store_true", help="run on the headless emulator (no console, no guard)")
    run.add_argument("--hardware", action="store_true", help="run on the console (a terminal only, never inside Claude Code; "
                     "the guard app or window grants the lease)")  # fmt: skip
    run.add_argument("--console", metavar="ID", help="hardware: the console to run on (needed when several are set up); report: whose runs to read")
    run.add_argument("--report", action="store_true", help="only report: the names are finished run folders")
    run.add_argument("--take-over", action="store_true", dest="take_over", help="hardware: bind over another client's lease")
    run.add_argument("--bind-wait", type=int, default=300, metavar="S", dest="bind_wait",
                     help=f"hardware: seconds to wait for the grant (default 300, at most {BIND_WAIT_MAX_S})")  # fmt: skip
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
        written = _finish_after_fault(args, tally)
        if written is not None:
            return written
    return exit_code(tally.outcomes, allow_unproven=args.allow_unproven, fail_on_diff=args.fail_on_diff,
                     refused_before_run=False, runner_error=not interrupted, interrupted=interrupted)  # fmt: skip


def _finish_after_fault(args: argparse.Namespace, tally: _Tally) -> int | None:
    """Exit 6 after the batch started: the recipes without an outcome are NOT_RUN 'stopped', then the batch index and the reports
    are written as usual. Returns the code (3 or 6), or None when there is no batch or it cannot be written."""
    ctx, scrub = tally.batch, tally.scrub
    if ctx is None or scrub is None:
        return None
    try:
        from threeds_mcp.runcli.batch import BatchIndex  # noqa: PLC0415

        tally.outcomes = list(tally.outcomes) + [
            Outcome(f"{s.entry.app}/{s.entry.name}", s.label, s.entry.source, Verdict.NOT_RUN, cause="stopped")
            for s in ctx.selected[len(tally.outcomes):]]  # fmt: skip
        index = BatchIndex(ctx.root)
        batch_id, base_doc = ctx.base or _baseline(None, index, ctx.mode, ctx.started_at)
        return _finish(args, tally, ctx.mode, batch_id, base_doc, ctx.shas, scrub, ctx.root, index, False, runner_error=True)
    except Exception:  # noqa: BLE001 - the fault is already reported; a second one must not print a raw traceback
        print("3ds-mcp run: the batch index and reports could not be written", file=sys.stderr)
        return None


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
            signal.signal(number, signal.SIG_DFL if old is None else old)  # None: the old handler was not installed from Python


def _print_traceback(tally: _Tally, deps: RunDeps, args: argparse.Namespace) -> None:
    """The exit-6 report: the exception's type and a scrubbed traceback on stderr (T11e)."""
    scrub = tally.scrub or Scrub(_host(deps, args), getattr(args, "console", None) or "", ())
    kind = sys.exc_info()[0]
    print(f"3ds-mcp run: runner error ({kind.__name__ if kind else 'unknown'}); the run stopped", file=sys.stderr)
    for line in traceback.format_exc().splitlines()[-TRACEBACK_LINES:]:
        print(scrub.text(line), file=sys.stderr)


def _host(deps: RunDeps, args: argparse.Namespace) -> str:
    """The configured console address, only so the scrubber can remove it; empty when none is configured. Hardware mode reads
    the chosen console's own file (``--console``), never ``--host`` (m-e)."""
    try:
        if deps.host:
            return deps.host()
        if getattr(args, "hardware", False) or getattr(args, "console", None) is not None:
            return resolve_host(None, getattr(args, "console", None))
        return resolve_host(getattr(args, "host", None))
    except (ConfigError, OSError):  # m13: an unreadable console.toml is no reason for a raw traceback
        return ""


def _execute(args: argparse.Namespace, deps: RunDeps, tally: _Tally) -> int:
    try:
        mode = _mode(args)
        inputs = _inputs(args.input or [])
        _check_console_flags(args, mode)
        loader = deps.loader() if deps.loader else _default_loader()
        tally.scrub = scrub = _build_scrub(loader, _host(deps, args), args.console or "" if mode in ("hardware", "report") else "")
    except _Usage as exc:
        print(f"3ds-mcp run: {exc}", file=sys.stderr)
        return 2
    try:
        with _scrubbed_logging(tally):
            return _go(args, deps, tally, mode, inputs, loader, scrub)
    except _Usage as exc:
        print(f"3ds-mcp run: {scrub.text(str(exc))}", file=sys.stderr)
        return 2


class _ScrubFormatter(logging.Formatter):
    """A log record (message and traceback) goes through the run's scrubber before it reaches stderr (plan 4.2)."""

    def __init__(self, tally: _Tally) -> None:
        super().__init__("%(name)s: %(message)s")
        self._tally = tally

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return self._tally.scrub.text(text) if self._tally.scrub else text


@contextmanager
def _scrubbed_logging(tally: _Tally) -> Iterator[None]:
    """For the life of the run every log record the gate and the dispatcher write goes through ``tally.scrub`` (the root handler and
    ``logging.lastResort`` are both ours, then put back). Without it Python's last-resort handler prints WARNING+ records raw."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(_ScrubFormatter(tally))
    root, last_resort = logging.getLogger(), logging.lastResort
    root.addHandler(handler)
    logging.lastResort = handler
    try:
        yield
    finally:
        logging.lastResort = last_resort
        root.removeHandler(handler)


def _check_console_flags(args: argparse.Namespace, mode: str) -> None:
    """``--console`` goes with ``--hardware`` or ``--report`` and must have the id form; the top-level ``--host`` does not go with
    ``--hardware``."""
    if mode not in ("hardware", "report"):
        if args.console is not None:
            raise _Usage(CONSOLE_MODE_TEXT)
        return
    if mode == "hardware" and getattr(args, "host", None):
        raise _Usage(HOST_WITH_HARDWARE_TEXT)
    if args.console is not None:
        try:
            validate_console_id(args.console)
        except ConfigError as exc:
            raise _Usage(str(exc)) from None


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


def _build_scrub(loader: Any, host: str, console_id: str = "", names: Sequence[str] = ()) -> Scrub:
    """The scrubber of this command: the configured host, the console id (hardware), and every string of a recipe that is not
    from the repo (its app, name and step ids, 2 characters or more; matched as whole tokens, so a short name cannot mangle a
    longer word). ``names`` are the accepted manifest names of a hardware start."""
    known: set[str] = set(names)
    for entry in loader.listing():
        if entry.source == REPO_SOURCE or not entry.app:
            continue
        known.update((entry.app, entry.name))
        if entry.status == "ok":
            try:
                known.update(step.id for step in loader.find(entry.app, entry.name).recipe.all_steps)
            except Exception:  # noqa: BLE001 - a recipe that cannot be read adds no step ids; its app and name are already known
                continue
    return Scrub(host, console_id, sorted(s for s in known if len(s) >= MIN_KNOWN_CHARS))


def _go(args: argparse.Namespace, deps: RunDeps, tally: _Tally, mode: str, inputs: dict[str, str], loader: Any, scrub: Scrub) -> int:
    root = deps.runs_root if deps.runs_root is not None else _default_root(args, mode)
    environ = deps.environ if deps.environ is not None else os.environ
    if mode == "list":
        return _list(args, deps, root, environ, loader, scrub, inputs)
    from threeds_mcp.runcli.batch import BatchIndex  # noqa: PLC0415

    index = BatchIndex(root)
    started_at = deps.now() if deps.now else datetime.now(UTC)
    shas: dict[str, str] = {}
    forced, interrupted = 0, False
    if mode == "report":
        outcomes, shas = _report(args, root, loader)
        tally.outcomes = list(outcomes)
        ctx = tally.batch = _Ctx(mode, root, started_at, shas=shas)
        ctx.base = _baseline(args.baseline, index, mode, started_at)
    else:
        selected = _select(loader, args.targets)
        shas = {f"{s.entry.app}/{s.entry.name}": getattr(s.loaded, "sha256", "") for s in selected}
        ctx = tally.batch = _Ctx(mode, root, started_at, selected, shas)
        # the real hardware start names the runs folder, and the baseline is read from it then (still before any guard call)
        if mode != "hardware" or deps.hardware is not None:
            ctx.base = _baseline(args.baseline, index, mode, started_at)
        if mode == "hardware":
            ran = _hardware(args, deps, tally, loader, environ, selected, inputs)
            outcomes, forced, interrupted = ran.outcomes, ran.forced, ran.interrupted
            if ran.message:
                print(f"3ds-mcp run: {(tally.scrub or scrub).text(ran.message)}", file=sys.stderr)
            if ran.runs_root is not None:  # the slot's own folder holds the batch index
                ctx.root = ran.runs_root
            if ctx.root != root:
                root = ctx.root
                index = BatchIndex(root)
            scrub = tally.scrub or scrub
        else:
            build = _read_build(environ)
            runner = deps.emulator or _real_emulator(deps, root, environ, tally)
            outcomes = runner(selected, inputs, root, build, environ, stop_on_fail=args.stop_on_fail)
    tally.outcomes = list(outcomes)
    batch_id, base_doc = ctx.base or _baseline(None, index, mode, started_at)  # None: refused before the runs folder was known
    refused_before_run = bool(outcomes) and all(o.cause == "plan" for o in outcomes)
    return _finish(args, tally, mode, batch_id, base_doc, shas, scrub, root, index, refused_before_run, forced=forced,
                   interrupted=interrupted)  # fmt: skip


def _default_root(args: argparse.Namespace, mode: str) -> Path:
    """The runs folder before anything started: the named console's own folder in hardware and report mode (the hardware start
    returns the real one)."""
    if mode == "hardware" or (mode == "report" and args.console is not None):
        return console_state_dir(args.console or ONE_CONSOLE_ID) / "runs"
    return state_dir() / "runs"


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


def _hardware(args: argparse.Namespace, deps: RunDeps, tally: _Tally, loader: Any, environ: Mapping[str, str], selected: Sequence[Selected],
              inputs: Mapping[str, str]) -> HwRun:  # fmt: skip
    """Run the batch through the hardware seam (``deps.hardware``, or the real start and loop)."""
    runner = deps.hardware or _real_hardware(args, deps, tally, loader, environ)
    wait = max(0, min(args.bind_wait, BIND_WAIT_MAX_S))
    return runner(selected, inputs, console=args.console, take_over=args.take_over, bind_wait_s=wait, stop_on_fail=args.stop_on_fail)


class _RealClock:
    """The clock the bind wait polls (``monotonic`` and an async ``sleep``)."""

    @staticmethod
    def monotonic() -> float:
        import time  # noqa: PLC0415

        return time.monotonic()

    @staticmethod
    async def sleep(seconds: float) -> None:
        import anyio  # noqa: PLC0415

        await anyio.sleep(seconds)


def _real_hardware(args: argparse.Namespace, deps: RunDeps, tally: _Tally, loader: Any, environ: Mapping[str, str]) -> Callable[..., HwRun]:
    """The real hardware runner. ``hwstart`` and ``hardware`` load here and nowhere else (the hook path must not). A refusal is a
    ``HwRun`` with every recipe NOT_RUN and the refusal's code; a signal cancels the batch (its cleanup runs) and marks it interrupted."""

    def run(selected: Sequence[Selected], inputs: Mapping[str, str], *, console: str | None, take_over: bool, bind_wait_s: float,
            stop_on_fail: bool) -> HwRun:  # fmt: skip
        import anyio  # noqa: PLC0415

        from threeds_mcp.runcli import hardware, hwstart  # noqa: PLC0415
        from threeds_mcp.server.asyncguard import AsyncGuard  # noqa: PLC0415

        def say(text: str) -> None:
            print((tally.scrub.text(text) if tally.scrub else text), file=sys.stderr)

        root: list[Path] = []

        def on_root(runs: Path) -> None:
            ctx = tally.batch
            if ctx is not None:
                from threeds_mcp.runcli.batch import BatchIndex  # noqa: PLC0415

                ctx.root = runs
                ctx.base = _baseline(args.baseline, BatchIndex(runs), "hardware", ctx.started_at)

        async def body() -> HwRun | hwstart.HwRefusal | _Usage:
            try:
                started = await hwstart.start_hardware(selected, inputs, console=console, take_over=take_over, bind_wait_s=bind_wait_s,
                                                       environ={**os.environ, **environ}, isatty=os.isatty, guard=AsyncGuard(),
                                                       clock=_RealClock(), say=say, on_root=on_root)  # fmt: skip
            except (hwstart.HwRefusal, _Usage) as refusal:  # _Usage: a baseline that cannot be read
                return refusal
            root.append(started.runs_root)
            try:
                chosen = argparse.Namespace(**{**vars(args), "console": started.console_id})  # its address, also without --console
                tally.scrub = _build_scrub(loader, _host(deps, chosen), started.console_id, started.manifest_names)
            except BaseException:
                await started.close()
                raise
            done = await hardware.run_hardware(started, selected, inputs, stop_on_fail=stop_on_fail, loader=loader, say=say,
                                               outcomes=tally.outcomes)  # fmt: skip
            return HwRun(list(done), runs_root=started.runs_root)

        result, interrupted = anyio.run(hardware.with_signals, body)
        if isinstance(result, _Usage):
            raise result
        if isinstance(result, hwstart.HwRefusal):
            not_run = [Outcome(f"{s.entry.app}/{s.entry.name}", s.label, s.entry.source, Verdict.NOT_RUN, cause=result.cause) for s in selected]
            return HwRun(not_run, forced=result.code, message=result.text)
        if result is None:  # a signal: what was judged so far is in the tally
            return HwRun(list(tally.outcomes), interrupted=True, runs_root=root[0] if root else None)
        return result

    return run


def _baseline(wanted: str | None, index: Any, mode: str, now: datetime) -> tuple[str, dict[str, Any] | None]:
    """The new batch's id (never one that exists) and the baseline batch, checked before anything runs."""
    from threeds_mcp.runcli.batch import BatchError, BatchIndex, find_baseline  # noqa: PLC0415

    taken = set(index.ids())
    try:
        batch_id = next(i for i in (BatchIndex.new_id(mode, now + timedelta(seconds=n)) for n in range(BATCH_ID_TRIES)) if i not in taken)
        return batch_id, (find_baseline(index, mode, batch_id, wanted) if wanted else None)
    except (BatchError, StopIteration) as exc:
        raise _Usage(str(exc) or "no free batch id") from None


def _list(args: argparse.Namespace, deps: RunDeps, root: Path, environ: Mapping[str, str], loader: Any, scrub: Scrub,
          inputs: Mapping[str, str]) -> int:  # fmt: skip
    """``--list``: the selection with public labels and each plan's lease need; nothing runs, nothing is written."""
    from threeds_mcp.runcli.lease import batch_need_s  # noqa: PLC0415
    from threeds_mcp.runcli.select import own_inputs  # noqa: PLC0415

    selected = _select(loader, args.targets)
    resolve = deps.resolve or _default_resolve(loader, root, environ, args.emulator)
    print(CATALOG_TEXT)
    plans = []
    for item, own in zip(selected, own_inputs(selected, inputs), strict=True):
        planned = resolve(f"{item.entry.app}/{item.entry.name}", own)
        if hasattr(planned, "lease_required_s"):
            plans.append(planned)
            print(f"{item.label}  lease {int(planned.lease_required_s)} s")  # a public label is never scrubbed
        else:
            reason = planned.reason.value if getattr(planned, "reason", None) else "refused"
            print(f"{item.label}  plan refused: {reason if reason in REASON_CODES else 'refused'}")
    if plans and len(plans) == len(selected):
        print(f"batch lease need: {int(batch_need_s(plans))} s (60 s extra per recipe)")
    return 0


def _default_resolve(loader: Any, root: Path, environ: Mapping[str, str], emulator: bool) -> Callable[[str, Mapping[str, str]], Any]:
    """The planner of ``--list``. Only with ``--emulator`` does a manifest nobody accepted count, as in the run itself."""
    from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir  # noqa: PLC0415
    from threeds_mcp.runcli.emuplan import CliEmuBinding, EmulatorManifests  # noqa: PLC0415

    registry = ManifestRegistry(state_dir(), recipes_dir=default_recipes_dir())
    binding = CliEmuBinding(manifests=EmulatorManifests(registry) if emulator else registry, loader=lambda: loader,
                            runs_root=lambda: root, environ=environ, noise=lambda: None, workdir=lambda: root / "_jobs")  # fmt: skip
    return binding.resolve


def _index_doc(outcomes: Sequence[Outcome], shas: Mapping[str, str], mode: str, batch_id: str) -> dict[str, Any]:
    """The batch index's shape in memory, for ``compare`` (the file is written once, with the final exit code)."""
    return {"batch_id": batch_id, "mode": mode, "recipes": [
        {"key": o.key, "sha256": shas.get(o.key, ""), "source": o.source, "run": o.run_private, "verdict": o.verdict.value,
         "reason": o.reason, "skipped": list(o.skipped), "unaccepted": o.unaccepted} for o in outcomes]}  # fmt: skip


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
            scrub: Scrub, root: Path, index: Any, refused_before_run: bool, *, forced: int = 0, interrupted: bool = False, runner_error: bool = False) -> int:  # fmt: skip
    """Compare, decide the code, write the reports and the index, print the summary. ``forced`` is the code a hardware refusal
    sets (2, 3 or 4; ``exit_code`` alone gives 3 only for an UNKNOWN outcome); ``interrupted`` is a signal that ended the batch;
    ``runner_error`` is a fault that ended it."""
    tally.batch = None  # written once: a fault inside this function must not come back here
    baseline_line = ""
    if args.baseline:
        baseline_line = _compare(root, tally, mode, batch_id, base, shas) if base is not None else "baseline: no baseline"
    outcomes = tally.outcomes
    code = forced or exit_code(outcomes, allow_unproven=args.allow_unproven, fail_on_diff=args.fail_on_diff,
                               refused_before_run=refused_before_run, runner_error=runner_error, interrupted=interrupted)  # fmt: skip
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
        if clean.unaccepted:
            parts.append(UNACCEPTED_TEXT)
        print("  ".join(p for p in parts if p))
    print("counts: " + ", ".join(f"{v.value} {sum(1 for o in outcomes if o.verdict is v)}" for v in Verdict))
    if baseline_line:
        print(baseline_line)
    print(f"exit {code}")


__all__ = ["RunDeps", "add_run", "run_main"]
