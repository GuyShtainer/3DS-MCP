"""``python -m threeds_mcp stress``: the start, the guard, the cleanup of a killed run, the ramp and the stop's cleanup (MULTI-CONSOLE 4.2-4.4).

``run_stress`` takes every outside thing as an argument (the TTY test, the state folder, the heavy-job check, the readers, the server builder), so a
test drives it with fakes. ``main_stress`` is the thin CLI wrapper that passes the real ones. Only Guy starts it, never an agent.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import anyio
import anyio.from_thread
import anyio.to_thread

from threeds_mcp.guard import current_front
from threeds_mcp.guardapp import words
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.results import Refused, ResultClass, ToolResult
from threeds_mcp.stress import readers
from threeds_mcp.stress.cleanup import run_cleanup
from threeds_mcp.stress.fence import NoTty, RunnerFence, require_tty
from threeds_mcp.stress.puts import PREFIX_FORMAT, PREFIX_ROOT, PutJournal
from threeds_mcp.stress.runner import RampResult, Schedule, StressEnv, SummaryWriter, end_streams, run_ramp
from threeds_mcp.stress.stoprules import Readings, start_refusal

STRESS_FOLDER = "stress"
PUTS_NAME = "puts.jsonl"
FILE_BYTES = 1024 * 1024
BIND_WAIT_S = 180.0
EXIT_OK, EXIT_STOPPED, EXIT_REFUSED = 0, 1, 2


@dataclass
class Server:
    """What the runner needs of the in-process server: one fenced call, the guard's binding, the console ids, and the close."""

    call: Callable[[str, str, Mapping[str, Any]], Awaitable[ToolResult]]
    guard_hello: Callable[[], Awaitable[bool]]
    guard_bound: Callable[[], Awaitable[bool]]
    console_ids: Sequence[str]
    close: Callable[[], Awaitable[None]]
    link_down: Callable[[], Mapping[str, float]] = lambda: {}


@dataclass
class StressOptions:
    folder: str = ""  # the granted folder on each card the runner's 1 MB files go to (empty: no put or get part)
    max_steps: int = 6
    schedule: Schedule = field(default_factory=Schedule)
    burst: bool = True
    bind_wait_s: float = BIND_WAIT_S


def default_sample(pid: int | None = None, run: readers.Run = readers.system_run, state: Path | None = None,
                   other_heavy: Callable[[], str | None] = lambda: None) -> Callable[[], Readings]:
    """The real readers as one ``Readings`` (a reader that cannot read raises ``ValueError``; the runner then stops)."""
    process = os.getpid() if pid is None else pid

    def sample() -> Readings:
        used, free = readers.swap_mb(run)
        return Readings(now_s=time.monotonic(), load1=readers.load1(run), cores=readers.cores(), pressure=readers.pressure_level(run),
                        swap_used_mb=used, swap_free_mb=free, server_rss_mb=readers.rss_mb(process, run), other_heavy=other_heavy())

    return sample


def new_gid(now: float | None = None) -> str:
    return time.strftime("%Y%m%dt%H%M%S", time.gmtime(time.time() if now is None else now))


def _result_ok(result: ToolResult) -> bool:
    return result.cls is ResultClass.OK


async def wait_bound(server: Server, out: TextIO, wait_s: float) -> bool:
    """Hello the guard like a server (S5), then wait up to ``wait_s`` for Guy to get time there."""
    if not await server.guard_hello():
        print("the guard is not reachable: start it first (the guard app, or 3ds-mcp guard)", file=out)
        return False
    front = await anyio.to_thread.run_sync(current_front)
    print(f"at the guard: {words.stress_time(front)}", file=out)
    deadline = time.monotonic() + wait_s
    while not await server.guard_bound():
        if time.monotonic() >= deadline:
            print("the guard did not bind the runner in time", file=out)
            return False
        await anyio.sleep(1.0)
    return True


async def put_files(server: Server, journal: PutJournal, folder: str, gid: str, state: Path) -> tuple[dict[str, str], list[Path]]:
    """One 1 MB file per console: the name is journalled (fsync) BEFORE its put. Returns console id -> remote path (only the ones that went)
    and the local files made."""
    remote: dict[str, str] = {}
    local: list[Path] = []
    for cid in server.console_ids:
        name = f"{PREFIX_FORMAT.format(gid=gid)}{cid}.bin"
        path = state / STRESS_FOLDER / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(range(256)) * (FILE_BYTES // 256))
        local.append(path)
        journal.record(cid, folder, name)  # raises before the put when the record could not be made
        result = await server.call(cid, "n3ds_put", {"local": str(path), "path": f"{folder}/{name}"})
        if _result_ok(result):
            remote[cid] = f"{folder}/{name}"
        elif result.cls is ResultClass.REFUSED:
            journal.mark_done(cid, folder, name)  # a REFUSED put sent nothing: the name is not on the card, so it must not block the next start
    return remote, local


def make_deleter(server: Server) -> Callable[[str, str, str], bool]:
    """A sync deleter for ``PutJournal.delete_recorded`` (it runs in a worker thread; each ``n3ds_rm`` runs on the loop). Never a wildcard."""

    def delete(console_id: str, folder: str, name: str) -> bool:
        result = anyio.from_thread.run(server.call, console_id, "n3ds_rm", {"path": f"{folder}/{name}"})
        return _result_ok(result)

    return delete


def _ours(names: Sequence[str]) -> list[str]:
    """The names that are the runner's kind (prefix, no folder part, wildcard or ``..``): only those can be a failure to clean."""
    return [name for name in names if name.startswith(PREFIX_ROOT) and not ({"/", "*"} & set(name) or ".." in name)]


async def startup_cleanup(server: Server, journal: PutJournal) -> list[str]:
    """The names a killed run left (exactly the journal's, prefix ``mcstress-``): deleted before the first step. Returns the runner's names still
    left; a journal line that is not the runner's kind is never deleted and never blocks the start."""
    left = await anyio.to_thread.run_sync(journal.delete_recorded, make_deleter(server))
    return _ours(left)


async def stop_cleanup(server: Server, env: StressEnv, journal: PutJournal, started_streams: set[str], local: list[Path],
                       state: Path, lock_release: Callable[[], None], summary_line: Callable[[], None]) -> dict[str, str]:
    """The stop's cleanup in part 1's order (streams, neutral, files, lock, summary last); every step runs, failures are returned."""
    loop_call = server.call

    def streams() -> None:
        anyio.from_thread.run(end_streams, env, started_streams)

    def neutral() -> None:
        for cid in server.console_ids:
            anyio.from_thread.run(loop_call, cid, "n3ds_neutral", {})

    def files() -> None:
        left = _ours(journal.delete_recorded(make_deleter(server)))
        for path in local:
            path.unlink(missing_ok=True)
        if left:
            raise RuntimeError(f"{len(left)} recorded file(s) could not be deleted: {', '.join(left)}")
        journal.compact()  # a clean run leaves an empty journal (n3-2)

    with anyio.CancelScope(shield=True):
        done = await anyio.to_thread.run_sync(lambda: run_cleanup({"streams": streams, "neutral": neutral, "files": files,
                                                                   "lock": lock_release, "summary": summary_line}))
    return done.failures


async def run_stress_async(server: Server, state: Path, options: StressOptions, env_parts: Mapping[str, Any], out: TextIO,
                           lock_release: Callable[[], None], gid: str) -> int:
    """The whole run once the lock is held and the server is built: bind, startup cleanup, put, ramp, cleanup."""
    journal = PutJournal(state / STRESS_FOLDER / PUTS_NAME, PREFIX_FORMAT.format(gid=gid))
    writer = SummaryWriter(state / STRESS_FOLDER)
    started_streams: set[str] = set()
    files: dict[str, str] = {}
    local: list[Path] = []
    env = StressEnv(call=server.call, guard_bound=server.guard_bound, sample=env_parts["sample"], link_down=server.link_down,
                    quit_pressed=env_parts.get("quit_pressed", lambda: False), put_folder=options.folder)
    ramp: RampResult | None = None
    code = EXIT_OK
    try:
        if not await wait_bound(server, out, options.bind_wait_s):
            return EXIT_REFUSED  # nothing was put yet; the finally below still sends neutral to every console and ends no stream (harmless)
        left = await startup_cleanup(server, journal)
        if left:
            print(f"a killed run's file could not be deleted: {', '.join(left)}; fix it by hand, then start again", file=out)
            return EXIT_REFUSED
        if options.folder:
            files, local = await put_files(server, journal, options.folder, gid, state)
        ramp = await run_ramp(env, list(server.console_ids), options.schedule, writer, started_streams=started_streams, files=files,
                              max_steps=options.max_steps, burst=options.burst)
        code = EXIT_STOPPED if ramp.stopped_by else EXIT_OK
        if ramp.stopped_by:
            print(f"stopped: {ramp.stopped_by}", file=out)
    finally:
        def final_line() -> None:
            writer.write({"step": "end", "gid": gid, "stopped_by": ramp.stopped_by if ramp else None, "at": time.time(),
                          "steps": [s.step for s in ramp.steps] if ramp else []})

        failures = await stop_cleanup(server, env, journal, started_streams, local, state, lock_release, final_line)
        for step, why in failures.items():
            print(f"cleanup step {step} failed: {why}", file=out)
    return EXIT_STOPPED if failures else code


def forget_journal(state: Path, *, stdin_fd: int | None = None, stdout_fd: int | None = None, isatty: Callable[[int], bool] = os.isatty,
                   ask: Callable[[str], str] = input, out: TextIO = sys.stdout, also_busy: Callable[[], str | None] = lambda: None) -> int:
    """``stress --forget-journal`` (m3-5): the way out when a journalled name can no longer be deleted by the stock route. Needs a TTY and the
    heavy lock (no run is going), lists every pending name, and empties the journal only when Guy types ``forget``. The card files stay; Guy
    removes them by hand. Returns the exit code (0 forgotten or nothing to forget, 2 refused)."""
    try:
        require_tty(stdin_fd, stdout_fd, isatty=isatty)
    except NoTty as exc:
        print(f"3ds-mcp stress: {exc}", file=out)
        return EXIT_REFUSED
    try:
        with heavy_lock(state, "stress-forget", also_busy=also_busy):
            journal = PutJournal(state / STRESS_FOLDER / PUTS_NAME, PREFIX_ROOT)
            pending = journal.pending()
            if not pending:
                print("the put journal has nothing pending", file=out)
                return EXIT_OK
            for console_id, folder, name in pending:
                print(f"  {console_id}: {folder}/{name}", file=out)
            if ask("these files are NOT deleted by this; remove them by hand. Type forget to empty the journal: ").strip() != "forget":
                print("the journal is unchanged", file=out)
                return EXIT_REFUSED
            os.truncate(state / STRESS_FOLDER / PUTS_NAME, 0)
            print(f"forgot {len(pending)} name(s)", file=out)
            return EXIT_OK
    except Refused as exc:
        print(f"3ds-mcp stress: REFUSED {exc.reason.value}: {exc.text}", file=out)
        return EXIT_REFUSED


def run_stress(*, state: Path, options: StressOptions, build_server: Callable[[RunnerFence], Awaitable[Server]],
               sample: Callable[[], Readings], stdin_fd: int | None = None, stdout_fd: int | None = None,
               isatty: Callable[[int], bool] = os.isatty, also_busy: Callable[[], str | None] = lambda: None, free_disk_gb: float | None = None,
               out: TextIO = sys.stdout, quit_pressed: Callable[[], bool] = lambda: False, gid: str | None = None) -> int:
    """Start the runner: no TTY refuses (2); ``heavy.lock`` taken for the whole run (held: refused, holder named); the start checks; then the run."""
    try:
        require_tty(stdin_fd, stdout_fd, isatty=isatty)
    except NoTty as exc:
        print(f"3ds-mcp stress: {exc}", file=out)
        return EXIT_REFUSED
    stack = contextlib.ExitStack()  # the lock is released by the cleanup's "lock" step (stack.close), and again, harmlessly, on any exit
    try:
        with stack:
            stack.enter_context(heavy_lock(state, "stress", also_busy=also_busy))
            first = sample()
            refusal = start_refusal(free_disk_gb=free_disk_gb if free_disk_gb is not None else shutil.disk_usage(state).free / 1024**3,
                                    load1=first.load1, cores=first.cores, pressure=first.pressure, swap_free_mb=first.swap_free_mb,
                                    other_heavy=first.other_heavy)
            if refusal:
                print(f"3ds-mcp stress: not started: {refusal}", file=out)
                return EXIT_REFUSED
            return anyio.run(_with_server, state, options, build_server, sample, out, quit_pressed, gid or new_gid(), stack.close)
    except Refused as exc:
        print(f"3ds-mcp stress: REFUSED {exc.reason.value}: {exc.text}", file=out)
        return EXIT_REFUSED


async def _with_server(state: Path, options: StressOptions, build_server: Callable[[RunnerFence], Awaitable[Server]],
                       sample: Callable[[], Readings], out: TextIO, quit_pressed: Callable[[], bool], gid: str, lock_release: Callable[[], None]) -> int:
    fence = RunnerFence(PREFIX_ROOT)  # a killed run's names (another gid) must be deletable too; the journal keeps the new gid's prefix for puts
    server = await build_server(fence)
    try:
        return await run_stress_async(server, state, options, {"sample": sample, "quit_pressed": quit_pressed}, out, lock_release, gid)
    finally:
        await server.close()


def quit_flag() -> Callable[[], bool]:
    """A background thread that reads the terminal; ``q`` then Enter sets the flag the stop rules read."""
    pressed = threading.Event()

    def watch() -> None:
        for line in sys.stdin:
            if line.strip().lower() == "q":
                pressed.set()
                return

    threading.Thread(target=watch, daemon=True, name="stress-quit").start()
    return pressed.is_set

