"""Shared pieces of the M4-1 tests: the ``fakeconsole`` host tool built with the Mac's C compiler (allowed for these tests,
Guy 2026-11-18) and run as a subprocess, and the clocks. Throwaway keys only."""

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.link._shared import HOST_DIR, KEY_HEX


@pytest.fixture(scope="session")
def fakeconsole(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("make") is None or not any(shutil.which(cc) for cc in ("cc", "clang", "gcc")):
        pytest.skip("no C compiler (cc, clang or gcc) or make on this machine: the fake console cannot be built")
    build = tmp_path_factory.mktemp("fakeconsole_m4")
    target = build / "fakeconsole"
    done = subprocess.run(["make", "-C", str(HOST_DIR), f"BUILD={build}", str(target)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return target


@pytest.fixture(scope="session")
def fakeconsole_close(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """CLOSE-SWITCH part B: the same fake console built with ``-DMCP_APP_CLOSE`` (the module's debug build), so a close can be served."""
    if shutil.which("make") is None or not any(shutil.which(cc) for cc in ("cc", "clang", "gcc")):
        pytest.skip("no C compiler (cc, clang or gcc) or make on this machine: the fake console cannot be built")
    build = tmp_path_factory.mktemp("fakeconsole_m4_close")
    target = build / "fakeconsole_close"
    done = subprocess.run(["make", "-C", str(HOST_DIR), f"BUILD={build}", str(target)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return target


@pytest.fixture(scope="session")
def fakeconsole_au(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """AU4d: the fake console with the trial switch on (``MCP_AUTO_UPDATE``, no ``MCP_LAUNCH``): the console's auto set. It runs the
    module's own trial code, a build number of its own (``--build N``) and the trial options of the AU2b brief."""
    if shutil.which("make") is None or not any(shutil.which(cc) for cc in ("cc", "clang", "gcc")):
        pytest.skip("no C compiler (cc, clang or gcc) or make on this machine: the fake console cannot be built")
    build = tmp_path_factory.mktemp("fakeconsole_m4_au")
    target = build / "fakeconsole_au"
    done = subprocess.run(["make", "-C", str(HOST_DIR), f"BUILD={build}", str(target)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return target


class Fake:
    """One fakeconsole child on a free loopback port. It serves ONE connection at a time (so a test using it holds one role at
    a time); the fault switches are the options."""

    def __init__(self, binary: Path, *options: str, key_hex: str = KEY_HEX) -> None:
        self.proc = subprocess.Popen(
            [str(binary), "--port", "0", "--idle-s", "30", "--key-hex", key_hex, *options],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
        line = self.proc.stdout.readline()
        assert line.startswith("port "), line
        self.port = int(line.split()[1])

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=5)
        self.proc.stdout.close()


@pytest.fixture
def fake(fakeconsole):
    started: list[Fake] = []

    def make(*options: str, key_hex: str = KEY_HEX) -> Fake:
        item = Fake(fakeconsole, *options, key_hex=key_hex)
        started.append(item)
        return item

    yield make
    for item in started:
        item.stop()


@pytest.fixture
def fake_au(fakeconsole_au):
    """Like ``fake``, for the trial binary. A later option wins over the ``--idle-s 30`` of ``Fake``."""
    started: list[Fake] = []

    def make(*options: str, key_hex: str = KEY_HEX) -> Fake:
        item = Fake(fakeconsole_au, *options, key_hex=key_hex)
        started.append(item)
        return item

    yield make
    for item in started:
        item.stop()


@pytest.fixture(autouse=True)
def _no_real_build_folder(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """A RouteTable built without a build_dir reads install.DEFAULT_BUILD_DIR (the worktree's real rosalina-mcp/out/, written by
    real builds). Point that default at an empty folder for every link test, so no result depends on what builds left there."""
    from threeds_mcp.rosalina import install  # noqa: PLC0415

    monkeypatch.setattr(install, "DEFAULT_BUILD_DIR", tmp_path_factory.mktemp("no_builds"))
