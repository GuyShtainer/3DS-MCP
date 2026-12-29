"""The shim and the desk, with no emulator: the fence (EMU-PLAN T1.6) and a killed desk (T1.8).

The stand-in bridge (``standin_bridge.py``) takes the emulator's place. ``192.0.2.1`` is a documentation address: it
stands for "a real console", and nothing ever reaches it.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.emu import desk, shim  # noqa: E402

ELSEWHERE = "192.0.2.1"  # public-check: allow (a documentation address)
SHIM = str(REPO / "tools" / "emu" / "shim.py")
DESK = str(REPO / "tools" / "emu" / "desk.py")
STANDIN = f"{sys.executable} {Path(__file__).with_name('standin_bridge.py')}"
FENCE_LINE = "outside loopback; ending this process"


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="emu-", dir="/tmp") as folder:
        yield Path(folder)


def made_run(run_dir: Path, socket_dir: Path, host: str = "127.0.0.1") -> Path:
    """A run folder and run file for one console, as the desk writes them."""
    path = run_dir / "run.json"
    path.write_text(json.dumps({"emulated": "EMULATED", "run_dir": str(run_dir), "socket_dir": str(socket_dir),
                                "consoles": {"e1": {"host": host, "ports": {}}}}), encoding="utf-8")  # fmt: skip
    for name in ("config", "state", "home"):
        (run_dir / name).mkdir(exist_ok=True)
    return path


def product_imports(package: Path) -> list[str]:
    """Every import in ``package`` of the emulator tools: the shim, the desk, the bridge."""
    found = []
    for source in sorted(package.rglob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [f"{node.module or ''}.{alias.name}" for alias in node.names]
            else:
                continue
            found += [f"{source.name}: {n}" for n in names if n.split(".")[0] in {"tools", "bridge", "emu", "shim", "desk"}]
    return found


def test_the_product_does_not_know_the_bridge(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text("def late():\n    from tools.emu import desk\n", encoding="utf-8")
    assert product_imports(tmp_path) == ["planted.py: tools.emu.desk"]  # the read does see a late import
    assert product_imports(REPO / "threeds_mcp") == []


def test_a_host_outside_this_mac_ends_the_desk_and_the_shim_before_anything_starts(tmp_path: Path, socket_dir: Path) -> None:
    root = tmp_path / "desk"
    config = tmp_path / "consoles.json"
    config.write_text(json.dumps({"consoles": {"e1": {"host": ELSEWHERE}}}), encoding="utf-8")
    done = subprocess.run([sys.executable, DESK, "--root", str(root), "start", "--config", str(config),
                           "--bridge", STANDIN], capture_output=True, text=True, timeout=60)  # fmt: skip
    assert done.returncode == shim.EXIT_RUN_FILE and "not on this Mac" in done.stdout, done.stdout
    assert not root.exists()  # no run folder, so no process was started
    for role in ("server", "feed"):
        done = subprocess.run([sys.executable, SHIM, role, "--run", str(made_run(tmp_path, socket_dir, ELSEWHERE))],
                              input="", capture_output=True, text=True, timeout=60)  # fmt: skip
        assert done.returncode == shim.EXIT_RUN_FILE, (role, done.stderr)


@pytest.mark.parametrize("role", ["server", "feed"])
def test_a_role_told_to_reach_elsewhere_ends_at_the_first_send(
    role: str, tmp_path: Path, socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threeds_mcp import config

    run_file = made_run(tmp_path, socket_dir)  # the run file is in order; the product's own files point elsewhere
    monkeypatch.setenv("THREEDS_MCP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(tmp_path / "state"))
    for console_id in ("n1", "e1"):
        config.write_console_config(config.ConsoleConfig(ELSEWHERE, "L+Y"), config.console_toml_path(console_id))
        folder = config.console_state_dir(console_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "calibration.toml").write_text("# EMULATED\n", encoding="utf-8")
    config.store_rosalina_key(os.urandom(32), "e1")
    process = subprocess.Popen([sys.executable, SHIM, role, "--run", str(run_file)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)  # fmt: skip
    try:
        code = process.wait(30)  # stdin stays open: a server that sends nothing would still be running
    finally:
        process.kill()
        _out, said = process.communicate()
    assert code == shim.EXIT_FENCE and FENCE_LINE in said, (code, said[-600:])
    assert ELSEWHERE not in said


def test_the_fence_also_holds_guys_own_folders_and_names(tmp_path: Path, socket_dir: Path) -> None:
    real = shim.real_private_folders()[0] / "emu-probe-no-such-file"  # never there: a broken fence opens nothing
    lines = ["import sys", f"sys.path.insert(0, {str(REPO)!r})", "from pathlib import Path", "from tools.emu import shim",
             f"shim.enter(shim.load_run(Path({str(made_run(tmp_path, socket_dir))!r})))",
             "from threeds_mcp import config",
             "print(config.config_dir(), config.state_dir(), config.guard_socket_path(), Path.home(), sep='\\n', flush=True)"]  # fmt: skip
    for attempt, why in ((f"open({str(real)!r})", "Guy's real settings or state folder"),
                         ("import socket; socket.getaddrinfo('console.example', 80)", "lookup outside loopback"),
                         ("import subprocess; subprocess.run(['/sbin/ping', '-c1', '127.0.0.1'])", "talks to the network")):  # fmt: skip
        done = subprocess.run([sys.executable, "-c", "\n".join([*lines, attempt])], capture_output=True, text=True, timeout=60)
        assert done.returncode == shim.EXIT_FENCE and why in done.stderr, (attempt, done.returncode, done.stderr[-400:])
    used = [Path(line) for line in done.stdout.splitlines()]
    assert used == [tmp_path / "config", tmp_path / "state", socket_dir / "guard.sock", tmp_path / "home"]


def changed_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> Path:
    """Make ``desk.start`` run the desk with ``change`` applied first; returns the root for its runs."""
    told = tmp_path / "told.py"
    told.write_text(f"import sys\nsys.path.insert(0, {str(REPO)!r})\nfrom tools.emu import desk\n{change}\n"
                    "sys.exit(desk.main())\n", encoding="utf-8")  # fmt: skip
    monkeypatch.setattr(desk, "__file__", str(told))
    return tmp_path / "desk"


def test_the_desks_guard_told_to_send_elsewhere_ends_the_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = changed_desk(tmp_path, monkeypatch, "from threeds_mcp import guard\nreal = guard.make_udp_sender\n"
                        f"guard.make_udp_sender = lambda _host, port: real({ELSEWHERE!r}, port)")  # fmt: skip
    answer = desk.start(root, desk.load_consoles(None, ["e1"]), STANDIN, show=False)
    try:
        if answer["ok"]:  # the guard sent nothing yet: the first press must send
            with pytest.raises(desk.DeskError):
                desk.ask(root, {"command": "press", "console": "e1", "buttons": ["X"]}, timeout_s=60)
        log = next(root.glob("*/desk.log")).read_text(encoding="utf-8")
        assert FENCE_LINE in log, log[-800:]
        assert not list(root.glob("*/bridge-e1.log")) or "packet " not in next(root.glob("*/bridge-e1.log")).read_text()
    finally:
        desk.stop(root)


def alive(records: list[dict[str, object]]) -> list[object]:
    running = desk.to_end(records, desk.process_table())
    return [r["name"] for r in records if r["pid"] in running]


@pytest.mark.real_time  # the 3 s limit on the children's end
def test_a_killed_desk_leaves_nothing(tmp_path: Path) -> None:
    root = tmp_path / "desk"
    answer = desk.start(root, desk.load_consoles(None, ["e1"]), STANDIN, show=False)
    assert answer["ok"], answer
    sleeper = subprocess.Popen(["/bin/sleep", "60"])
    try:
        shot = desk.ask(root, {"command": "snapshot", "out": str(tmp_path / "window.png")})  # starts the feed too
        swift = shutil.which("swiftc") is not None
        assert shot["ok"] == swift, shot
        run_file = Path(answer["run_dir"]) / "run.json"
        data = json.loads(run_file.read_text(encoding="utf-8"))
        children = data["processes"]
        assert {r["name"] for r in children} == {"fake-e1", "fake-e1-child", "bridge-e1", "server", "feed-e1", "feed-e1-child"}
        assert alive(children) == [r["name"] for r in children]
        os.kill(answer["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 3
        while alive(children) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert alive(children) == []
        # a process that got an old id: the same id as recorded, another start time
        data["processes"].append({"name": "reused", "pid": sleeper.pid, "started": "Mon Jan  1 00:00:00 2001"})
        run_file.write_text(json.dumps(data), encoding="utf-8")
        assert desk.stop(root)["ended"] == []
        with pytest.raises(subprocess.TimeoutExpired):
            sleeper.wait(0.5)
    finally:
        sleeper.kill()
        sleeper.wait()
        desk.stop(root)
    if not swift:
        pytest.skip("no Swift compiler: the window's picture was not checked (the rest of this test passed)")


# -- the desk's refusals (review M3) and its memory rule (M1) ----------------------

TITLE = int(desk.DEFAULT_TITLE, 16)


def shared(state: int = 1, title: int = TITLE) -> desk.Shared:
    return desk.Shared(heartbeat=5, state=state, title=title, frame=1, packets=0)


@pytest.mark.parametrize(
    ("seen", "age", "why"),
    [
        (None, None, "no picture from the emulator yet"),
        (shared(), 1.5, "its heartbeat is 1.5 s old"),
        (shared(state=2), 0.1, "state is 2, not running"),
        (shared(title=TITLE + 1), 0.1, "not the configured one"),
        (shared(), 0.1, ""),
    ],
)
def test_when_the_desk_may_say_yes(seen: desk.Shared | None, age: float | None, why: str) -> None:
    got = desk.refusal_to_confirm(seen, age, TITLE)
    assert (why in got) if why else got == "", got


@pytest.mark.parametrize(
    ("question", "reasons", "why"),
    [
        ("another?", {"e1": ""}, "does not answer this question"),
        ("known?", {}, "no desk call is running"),
        ("known?", {"e1": "", "e2": "old"}, "e2: old"),
        ("known?", {"e1": ""}, ""),
    ],
)
def test_which_questions_the_desk_answers(question: str, reasons: dict[str, str], why: str) -> None:
    got = desk.confirm_refusal(question, ("known?",), reasons)
    assert (why in got) if why else got == "", got


def readings(*rows: tuple[float, float, float]) -> list[desk.Reading]:
    """Rows of (seconds, free fraction, GB swapped out so far)."""
    return [desk.Reading(at, free, int(gb * desk.BYTES_PER_GB)) for at, free, gb in rows]


@pytest.mark.parametrize(
    ("rows", "why"),
    [
        ([], ""),
        ([(0, 0.09, 0), (30, 0.09, 0)], "under 10 %"),
        ([(0, 0.09, 0), (25, 0.09, 0)], ""),  # not yet 30 s
        ([(0, 0.09, 0), (15, 0.11, 0), (30, 0.09, 0)], ""),  # it recovered in between
        ([(0, 0.14, 0), (55, 0.14, 1.1)], "swapped out"),
        ([(0, 0.40, 0), (55, 0.40, 1.6)], ""),  # other programs' swapping while memory is plentiful
        ([(0, 0.14, 0), (30, 0.14, 0.9), (61, 0.14, 1.2)], ""),  # over 1 GB only across more than 60 s
    ],
)
def test_the_memory_rule(rows: list[tuple[float, float, float]], why: str) -> None:
    got = desk.memory_why(readings(*rows))
    assert (why in got and got.startswith(desk.MEMORY_RULE)) if why else got == "", got


def test_the_memory_figures() -> None:
    free, fraction = desk.free_bytes("The system has 1000 (x)\nSystem-wide memory free percentage: 25%\n")
    assert (free, fraction) == (250, 0.25)
    assert desk.swapout_bytes("(page size of 16384 bytes)\nSwapouts:   3.\n") == 3 * 16384
    assert desk.memory_shortfall(1, desk.MEMORY_PER_COPY + desk.MEMORY_SPARE) == 0
    assert desk.memory_shortfall(2, desk.MEMORY_PER_COPY + desk.MEMORY_SPARE) == desk.MEMORY_PER_COPY


def test_renewing_the_lease_answers_no_question_that_arrives_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    from threeds_mcp import guard

    monkeypatch.setattr(guard, "format_screen", lambda *_: None)
    monkeypatch.setattr(desk, "CONFIRM_HOLD_S", 0)
    typed: list[str] = []

    class Handler:
        def active_confirm(self) -> object:
            return "a question"

        def handle(self, key: str) -> None:
            typed.append(key)

    person = desk.Desk.__new__(desk.Desk)
    person.engine, person.handler = None, Handler()
    asyncio.run(person.type_keys("g6\r", give_way=True))
    assert typed == []


def test_the_ready_line_is_told_once(tmp_path: Path) -> None:
    person = desk.Desk.__new__(desk.Desk)
    read_end, person.ready_fd = os.pipe()
    number = person.ready_fd
    person.tell({"ok": True})
    other = os.open(tmp_path / "other", os.O_WRONLY | os.O_CREAT)
    if other != number:  # the closed number now belongs to another file
        os.dup2(other, number)
        os.close(other)
    try:
        person.tell({"ok": False})
    finally:
        os.close(number)
    assert os.read(read_end, 100) == b'{"ok": true}\n' and (tmp_path / "other").read_text() == ""
    os.close(read_end)


# -- a running desk ----------------------------------------------------------------


@contextlib.contextmanager
def running(root: Path, bridge: str = STANDIN) -> Iterator[dict[str, object]]:
    answer = desk.start(root, desk.load_consoles(None, ["e1"]), bridge, show=False)
    try:
        assert answer["ok"], answer
        yield answer
    finally:
        desk.stop(root)


def call(root: Path, tool: str, arguments: dict[str, object] | None = None) -> dict[str, object]:
    return desk.ask(root, {"command": "call", "console": "e1", "tool": tool, "arguments": arguments or {}}, timeout_s=60)


def press(root: Path) -> dict[str, object]:
    return desk.ask(root, {"command": "press", "console": "e1", "buttons": ["X"]}, timeout_s=60)


def bridge_log(run: dict[str, object]) -> str:
    return (Path(str(run["run_dir"])) / "bridge-e1.log").read_text(encoding="utf-8")


def test_a_console_that_is_not_running_gets_no_yes_and_no_call_leaves_it(tmp_path: Path) -> None:
    root = tmp_path / "desk"
    with running(root, f"{STANDIN} --state-word 2 --try-network") as run:
        refused = press(root)
        said = [c for c in refused["confirms"] if c["answer"] == "no"]
        assert not refused["ok"] and said and "state is 2, not running" in said[0]["why"], refused
        for arguments in ({"console": "e2"}, {"steps": [{"args": {"consoles": ["n1"]}}]}):
            got = call(root, "n3ds_status", arguments)
            assert not got["ok"] and "name another console" in got["error"], got
        got = call(root, "n3ds_emu_vs_hw")
        assert not got["ok"] and "the desk refuses n3ds_emu_vs_hw" in got["error"], got
        assert "packet " not in bridge_log(run)
        if not Path(desk.SANDBOX_EXEC).exists():
            pytest.skip("no sandbox-exec: the bridge's network fence was not checked (the refusals passed)")
        assert "network: refused refused; child: refused refused" in bridge_log(run)


def test_a_bridge_that_ends_is_named_in_the_answer(tmp_path: Path) -> None:
    root = tmp_path / "desk"
    with running(root) as run:
        assert press(root)["ok"] and "packet " in bridge_log(run)  # loopback still reaches the fenced bridge
        shot = call(root, "n3ds_screenshot")
        assert shot["ok"] and shot["pictures"] and "emulator" not in shot, shot
        data = json.loads((Path(str(run["run_dir"])) / "run.json").read_text(encoding="utf-8"))
        os.kill(next(r["pid"] for r in data["processes"] if r["name"] == "bridge-e1"), signal.SIGKILL)  # ours
        deadline = time.monotonic() + 10
        while not (notes := desk.ask(root, {"command": "status"})["notes"]) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert notes == ["ended bridge-e1 (exit code -9): nobody asked it to end"]
        assert call(root, "n3ds_screenshot")["emulator"] == notes[0]
        kept = (Path(str(run["run_dir"])) / "record.jsonl").read_text(encoding="utf-8")
        assert "pictures" in kept and f"{run['run_dir']}/state/" not in kept


def test_a_copy_ended_for_memory_says_so_and_one_failed_reading_does_not_stop_the_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trigger = tmp_path / "low"
    change = f"""from pathlib import Path
real_init, real_free, failed = desk.Desk.__init__, desk.free_bytes, []
def init(self, *args):
    real_init(self, *args)
    self.data["desk"]["memory_rule"] = True
def free(text):
    if not failed:
        failed.append(1)
        raise desk.DeskError("planted")
    return real_free(text)
desk.Desk.__init__, desk.Desk.check_memory, desk.free_bytes = init, lambda *_: None, free
desk.memory_why = lambda _r: desk.MEMORY_RULE + "planted" if Path({str(trigger)!r}).exists() else ''"""
    root = changed_desk(tmp_path, monkeypatch, change)
    with running(root) as run:
        time.sleep(6)  # the first reading, the failing one
        trigger.touch()
        deadline = time.monotonic() + 20
        while not (notes := desk.ask(root, {"command": "status"})["notes"]) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert notes == ["ended bridge-e1 (exit code -9): memory rule: planted"]
        assert call(root, "n3ds_screenshot")["emulator"] == notes[0]
        assert "no memory reading" in (Path(str(run["run_dir"])) / "desk.log").read_text(encoding="utf-8")


def test_a_background_job_that_fails_ends_the_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trigger = tmp_path / "fail"
    change = f"""import asyncio
from pathlib import Path
real = desk.Desk.watch_beats
async def watch_beats(self):
    job = asyncio.ensure_future(real(self))
    while not Path({str(trigger)!r}).exists():
        await asyncio.sleep(0.05)
    job.cancel()
    raise RuntimeError("planted job failure")
desk.Desk.watch_beats = watch_beats"""
    root = changed_desk(tmp_path, monkeypatch, change)
    with running(root) as run:
        trigger.touch()
        record = [{"name": "desk", **json.loads((root / "current.json").read_text(encoding="utf-8"))}]
        deadline = time.monotonic() + 10
        while alive(record) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert alive(record) == []
        log = (Path(str(run["run_dir"])) / "desk.log").read_text(encoding="utf-8")
        assert "planted job failure" in log, log[-800:]


def test_a_start_has_a_time_limit_and_one_desk_starts_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "desk"
    root.mkdir()
    consoles = desk.load_consoles(None, ["e1"])
    with (root / "start.lock").open("w") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        try:
            with pytest.raises(desk.DeskError, match="already starting"):
                desk.start(root, consoles, STANDIN, show=False)
        finally:
            desk.stop(root)  # a broken lock leaves a desk running
    monkeypatch.setattr(desk, "START_TIMEOUT_S", 5.0)
    silent = f"{sys.executable} -c 'import time; time.sleep(60)'"
    began = time.monotonic()
    answer = desk.start(root, consoles, silent, show=False)
    try:
        assert not answer["ok"] and "not ready within 5 s" in answer["error"], answer
        assert time.monotonic() - began < 45 and not (root / "current.json").exists()
    finally:
        desk.stop(root)


def test_old_run_folders_are_pruned(tmp_path: Path) -> None:
    names = [f"20260101-0000{n:02d}-x" for n in range(25)]
    for name in [*names, "build"]:
        (tmp_path / name).mkdir()
    desk.prune_runs(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [*names[6:], "build"]
