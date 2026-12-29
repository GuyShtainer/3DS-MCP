"""The shim and the desk, with no emulator: the fence (EMU-PLAN T1.6) and a killed desk (T1.8).

The stand-in bridge (``standin_bridge.py``) takes the emulator's place. ``192.0.2.1`` is a documentation address: it
stands for "a real console", and nothing ever reaches it.
"""

from __future__ import annotations

import ast
import json
import os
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


def test_the_desks_guard_told_to_send_elsewhere_ends_the_desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    told = tmp_path / "told.py"  # the desk itself, with its guard's sender given another address
    told.write_text(f"""import sys
sys.path.insert(0, {str(REPO)!r})
from tools.emu import desk
from threeds_mcp import guard
real = guard.make_udp_sender
guard.make_udp_sender = lambda _host, port: real({ELSEWHERE!r}, port)
sys.exit(desk.main())
""", encoding="utf-8")  # fmt: skip
    monkeypatch.setattr(desk, "__file__", str(told))
    root = tmp_path / "desk"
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


def test_a_killed_desk_leaves_nothing(tmp_path: Path) -> None:
    root = tmp_path / "desk"
    answer = desk.start(root, desk.load_consoles(None, ["e1"]), STANDIN, show=False)
    assert answer["ok"], answer
    sleeper = subprocess.Popen(["/bin/sleep", "60"])
    try:
        desk.ask(root, {"command": "snapshot", "out": str(tmp_path / "window.png")})  # starts the feed too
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
