"""Phase 3 m14 (PLAN 9, "After D and H2 have both merged"): the REAL host-compiled C core (``debugprobe/core``) against the REAL
server code (``threeds_mcp/appprobe``) over a fake FS directory, so the two implementations of the state machine cannot drift
unseen. The fakes of lane H2 model the core's rules in Python; this test removes the model.

How: ``tests/hostprobe/host_cli.c`` wraps the core with a POSIX directory as the SD card and a virtual clock; it is compiled
here in a temp directory (skipped when there is no ``cc``). Python owns virtual time (``tests.fakes.appprobe.World``): an event
sets the CLI's tick count and runs one ``mcpprobe_core_tick`` every ``poll_ms`` (and a 60 Hz ``frame_end``), while the real
``ProbeService`` / ``FilesTransport`` run on the same clock over the same directory (through the fake files service, whose
folder is a view of that directory). Every FS call of the core is instantaneous on this clock and the core's FS rules
(rename never onto an existing name, no delete of an open file) are checked inside the CLI: ``violations()`` must stay 0."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator, MutableMapping
from pathlib import Path

import pytest

from tests.appprobe_support import PCal, ProbeManifest, Sym
from tests.fakes.appprobe import FakeGdbList, FakeProbeFiles, Sd, World, pixel
from tests.fakes.manifests import FakeManifests
from tests.fakes.run import FakeRun
from threeds_mcp.appprobe.hush import HushWindows
from threeds_mcp.appprobe.service import ProbeService
from threeds_mcp.appprobe.transport_files import Effect, ProbeFailed
from threeds_mcp.server.facade import ProcessInfo
from threeds_mcp.server.results import Reason, Refused, Unknown

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("cc")
pytestmark = [pytest.mark.anyio, pytest.mark.skipif(CC is None, reason="no C compiler (cc) on this machine")]
HZ = 268_111_856
PROC8 = "0MCPTEST"
MANIFEST = ProbeManifest(
    name="testapp", title_id="000400000F3DE700", process_name=PROC8, symbols=(Sym("mcpprobe_mailbox", 309072),),
)  # fmt: skip


@pytest.fixture(scope="module")
def host_cli(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The CLI built from the real core sources with the plan's flags (-std=c11 -Wall -Wextra -Werror on the core)."""
    out = tmp_path_factory.mktemp("hostprobe") / "host_cli"
    core = sorted((ROOT / "debugprobe" / "core").glob("mcpprobe_*.c"))
    cmd = [CC, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Wno-unused-parameter", "-I", str(ROOT / "debugprobe" / "core"),
           "-I", str(ROOT / "debugprobe" / "include"), "-o", str(out), str(ROOT / "tests" / "hostprobe" / "host_cli.c"),
           *map(str, core)]  # fmt: skip
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return out


class DirNames(MutableMapping[str, bytes]):
    """``Sd.names`` as a view of a directory: the fake files service and the C core see the same files."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def __getitem__(self, name: str) -> bytes:
        try:
            return (self.folder / name).read_bytes()
        except FileNotFoundError:
            raise KeyError(name) from None

    def __setitem__(self, name: str, data: bytes) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / name).write_bytes(data)

    def __delitem__(self, name: str) -> None:
        try:
            (self.folder / name).unlink()
        except FileNotFoundError:
            raise KeyError(name) from None

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(p.name for p in self.folder.iterdir())) if self.folder.is_dir() else iter(())

    def __len__(self) -> int:
        return sum(1 for _ in self)


class HostCore:
    """The CLI process plus the virtual-time events that drive it."""

    def __init__(self, cli: Path, sdmc: Path, world: World, *, frame_cap: int = 288_000, seed: int | None = None,
                 fs_delay_ms: int = 0) -> None:  # fmt: skip
        self.world, self.boot_t = world, world.t - 5.0
        self.proc = subprocess.Popen([str(cli), str(sdmc)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.running = True
        self.frames = True
        self.ticks_run = 0
        self._sync()
        assert self.send(f"init {frame_cap}" + ("" if seed is None else f" {seed}")) == "ok"
        for _ in range(8):  # the setup steps (folder, stale .tmp sweep, boot block) run in the first ticks
            self.send("tick")
        if fs_delay_ms:  # review m13: every FS call of the core takes platform time, so its expiry checks see a moving clock
            self.send(f"fsdelay {fs_delay_ms}")
        world.at(world.t + 0.25, self._poll)
        world.at(world.t + 1 / 60, self._frame)

    def send(self, line: str) -> str:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        reply = self.proc.stdout.readline().strip()
        assert reply.startswith("ok"), (line, reply)
        return reply

    def _sync(self) -> None:
        self.send(f"set {round((self.world.t - self.boot_t) * HZ)}")

    def _poll(self) -> None:
        if not self.running:
            return
        self._sync()
        _, sleep, used = self.send("tick").split()
        self.ticks_run += 1
        # the step took ``used`` ms of platform time (its FS calls); the next one follows after the thread's sleep. Server events
        # that fall inside the step see the files as the step left them (a simplification, the same one as for zero time)
        self.world.at(self.world.t + int(used) / 1000.0 + max(int(sleep), 1) / 1000.0, self._poll)

    def _frame(self) -> None:
        if not self.running:
            return
        if self.frames:
            self._sync()
            self.send("frame_end")
        self.world.at(self.world.t + 1 / 60, self._frame)

    def violations(self) -> tuple[int, str]:
        _, count, *msg = self.send("viol").split(" ", 2)
        return int(count), " ".join(msg)

    def log(self, text: str) -> None:
        self._sync()
        self.send(f"log {text}")

    def close(self) -> None:
        self.running = False
        try:
            self.send("quit")
        except AssertionError:
            pass
        self.proc.wait(timeout=5)


class CRig:
    """The real service on the real core."""

    def __init__(self, cli: Path, tmp_path: Path, *, params: dict | None = None, frame_cap: int = 288_000,
                 fs_delay_ms: int = 0) -> None:  # fmt: skip
        self.world = World()
        self.sdmc = tmp_path / "sdmc"
        self.sdmc.mkdir()
        self.folder = self.sdmc / "3ds-mcp" / "probe" / PROC8
        self.sd = Sd(self.world)
        self.sd.names = DirNames(self.folder)  # type: ignore[assignment]
        self.core = HostCore(cli, self.sdmc, self.world, frame_cap=frame_cap, fs_delay_ms=fs_delay_ms)
        self.cli, self.frame_cap = cli, frame_cap
        assert self.folder.is_dir(), "the core did not create its folder"
        self.files = FakeProbeFiles(self.world, self.sd)
        self.gdb = FakeGdbList()
        self.cal = PCal(params)
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir()
        self.hush = HushWindows(self.state_dir, self.world.wall, self.world.mono, "test-boot")
        self.service = self.new_service()
        self.pending: list[str] = []

    def new_service(self) -> ProbeService:
        """A fresh server run (a new session) over the same SD card, hush record and process list."""
        return ProbeService(
            files=self.files, gdb=self.gdb, manifests=FakeManifests(MANIFEST), calibration=self.cal, run=FakeRun(),
            hush=self.hush, timebase=self.world,
        )  # fmt: skip

    def effect(self) -> Effect:
        return Effect(self.pending.append, self.pending.clear, lambda: 1e9)

    def restart_app(self, seed: int = 0x7777) -> None:
        """The app restarts: a new process id, a new boot nonce, the same card. The server keeps its session and hush record."""
        self.core.close()
        self.gdb.found[0] = ProcessInfo(43, PROC8)
        self.core = HostCore(self.cli, self.sdmc, self.world, frame_cap=self.frame_cap, seed=seed)

    def check(self) -> None:
        count, msg = self.core.violations()
        assert count == 0, f"the core broke a platform rule: {msg}"
        assert self.pending == [], "an effect mark was left set"
        assert self.core.proc.poll() is None, "the CLI died"


@pytest.fixture
def rig(host_cli: Path, tmp_path: Path, isolated_env) -> Iterator[CRig]:
    r = CRig(host_cli, tmp_path)
    try:
        yield r
    finally:
        r.core.close()


# ------------------------------------------------------------------------------------------------ the tests
async def test_status_hello_and_state_over_the_real_core(rig: CRig) -> None:
    data = await rig.service.status("testapp", rig.effect())
    assert data["abi"] == "1.0" and data["build_id"] == "0123456789ab+probe" and data["proc8"] == PROC8
    assert "ready" in data["state"] and "files_ok" in data["state"] and data["fit"]["valid"]
    assert data["poll_ms"] == 250 and data["answers_skipped"] == 0
    again = await rig.service.status("testapp", rig.effect())  # a fit exists: a state request this time
    assert again["last_request"]["seq"] > data["last_request"]["seq"] and again["fit"]["observations"] == 2
    assert rig.service.hello_seen(MANIFEST, 42)
    names = set(DirNames(rig.folder))
    assert not any(n.endswith(".tmp") for n in names) and any(n.startswith("rsp-") for n in names)
    assert (rig.folder / "boot.txt").read_text().count("mcpprobe_nonce=") == 1  # the probe's own boot block, once
    rig.check()


async def test_counters_log_and_reset_agree_with_the_core(rig: CRig) -> None:
    rig.core.send("add edges 7")
    first = await rig.service.counters("testapp", rig.effect())
    assert first["counters"]["edges"] == 7 and first["frames"] > 20  # 60 frames a second of virtual time since the start
    assert 15_000 < first["frame_us_last"] < 18_000 and first["max_epoch"] == 0
    rig.core.log("first line")
    rig.core.log("second line")
    one = await rig.service.log("testapp", rig.effect())
    assert [line.split(" ", 1)[1] for line in one["lines"]] == ["first line", "second line"] and one["lost_to_wrap"] == 0
    rig.core.log("third line")
    two = await rig.service.log("testapp", rig.effect())
    assert [line.split(" ", 1)[1] for line in two["lines"]] == ["third line"]  # only what is new since the cursor
    assert (await rig.service.log("testapp", rig.effect()))["lines"] == []
    reset = await rig.service.counters("testapp", rig.effect(), reset_max=True)
    assert reset["max_epoch_after_reset"] == 1
    after = await rig.service.counters("testapp", rig.effect())
    assert after["max_epoch"] == 1 and after["frame_us_max"] < 20_000  # the max restarted from the reset
    rig.check()


async def test_the_log_survives_a_wrap_with_lost_bytes_counted(rig: CRig) -> None:
    await rig.service.log("testapp", rig.effect())
    for i in range(400):  # far more than the 16 KiB ring holds in one go (~40 bytes a line)
        rig.core.log(f"burst {i:04d} " + "x" * 30)
    out = await rig.service.log("testapp", rig.effect(), max_lines=3000)
    assert out["lost_to_wrap"] > 0 and out["lines"] and out["lines"][-1].endswith("burst 0399 " + "x" * 30)
    assert all("burst" in line for line in out["lines"]), "a cut first line came through (the core dropped it already)"
    rig.check()


async def test_the_bottom_frame_decodes_to_the_pixels_the_cores_getter_returned(rig: CRig) -> None:
    rig.cal.params["probe_frame_max_s"] = 120.0
    out = await rig.service.frame("testapp", rig.effect(), screen="bottom", eye="left")
    head = out.frame.header
    assert (head.width, head.height, head.screen, head.eye, head.format) == (320, 240, 1, 0, 2)
    rgb = out.frame.to_rgb()
    for x, y in ((0, 0), (319, 239), (17, 99), (200, 3), (5, 230)):
        r, g, b = pixel(1, x, y)
        assert tuple(rgb[(y * 320 + x) * 3 : (y * 320 + x) * 3 + 3]) == (r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2), (x, y)
    assert head.app_frame > 0 and out.png.startswith(b"\x89PNG")
    kind = await _classify(rig.service.frame("testapp", rig.effect(), screen="top", eye="right"))
    assert kind == ("FAILED", Reason.PROBE_NO_EYE)  # 2D mode: no right eye
    rig.core.send("is3d 1")
    assert (await rig.service.frame("testapp", rig.effect(), screen="top", eye="right")).frame.header.eye == 1
    rig.check()


async def test_too_big_carries_the_size_needed_in_the_cores_own_header(host_cli: Path, tmp_path: Path, isolated_env) -> None:
    r = CRig(host_cli, tmp_path, params={"probe_frame_max_s": 120.0}, frame_cap=153_600)  # the smallest legal frame section
    try:
        r.core.send("fmt 0")  # RGBA8: a 400 x 240 top frame is 384 000 bytes
        with pytest.raises(ProbeFailed) as exc:
            await r.service.frame("testapp", r.effect(), screen="top", eye="left")
        assert exc.value.reason is Reason.PROBE_TOO_BIG
        assert exc.value.data == {"needed_bytes": 384_000, "capacity_bytes": 153_600}
        r.core.send("fmt 2")  # RGB565 at 320 x 240 = 153 600 bytes fits exactly
        bottom = await r.service.frame("testapp", r.effect(), screen="bottom", eye="left")
        assert bottom.frame.header.pixel_bytes == 153_600
        r.check()
    finally:
        r.core.close()


async def test_a_hush_freezes_the_core_and_the_proof_covers_it(rig: CRig) -> None:
    await rig.service.status("testapp", rig.effect())
    before = await rig.service.status("testapp", rig.effect())
    polls_before = rig.core.ticks_run
    out = await rig.service.hush("testapp", 20, rig.effect())
    assert out["seconds"] == 20 and out["hush_until_ms"] > 0
    with pytest.raises(Refused) as exc:
        rig.service.precheck("status", "testapp")  # the tools' precheck: the server's own window, before any packet
    assert exc.value.reason is Reason.PROBE_HUSHED
    names_during = set(DirNames(rig.folder))
    rig.world.advance(10.0)  # inside the window the core lists nothing and touches nothing
    assert set(DirNames(rig.folder)) == names_during
    rig.world.advance(60.0)  # and the window (with the margin) ends
    proof = (await rig.service.status("testapp", rig.effect()))["hush_proof"]
    assert proof["hush_count_advanced_by_one"] and proof["polls_frozen"] and proof["fs_calls_frozen"]
    assert rig.core.ticks_run > polls_before
    assert before["fit"]["valid"]
    rig.check()


async def test_a_new_server_session_takes_over_and_the_cleanup_rule_holds(rig: CRig) -> None:
    await rig.service.status("testapp", rig.effect())
    await rig.service.counters("testapp", rig.effect())
    old_session = rig.service.transport.session
    second = rig.new_service()  # a server restart: a new random session, no fit
    assert second.transport.session != old_session
    data = await second.status("testapp", rig.effect())
    assert data["abi"] == "1.0"
    counters = await second.counters("testapp", rig.effect())  # a non-hello of the new session is accepted too
    assert counters["frames"] > 0
    rig.world.advance(5.0)
    names = sorted(DirNames(rig.folder))
    mine = f"-{second.transport.session:08x}-"
    old = f"-{old_session:08x}-"
    assert any(mine in n for n in names)
    # the core deletes another session's answered names only once the new session proved itself with a non-hello
    assert not any(old in n and n.startswith(("rsp-", "req-", "go-")) for n in names), names
    rig.check()


async def test_a_wake_makes_the_core_ignore_everything_but_a_hello(rig: CRig) -> None:
    await rig.service.status("testapp", rig.effect())
    rig.core.send("apt 2")  # ONWAKEUP: the probe clock may have jumped; only a hello is taken until one is answered
    kind = await _classify(rig.service.counters("testapp", rig.effect()))
    assert kind[0] == "FAILED" and kind[1] is Reason.PROBE_NO_ANSWER  # the state request is ignored, the verdict is FAILED
    assert rig.pending == []
    recovered = await rig.service.status("testapp", rig.effect())  # the next call must come back with a hello
    assert recovered["clock_epoch"] >= 1
    assert (await rig.service.counters("testapp", rig.effect()))["frames"] > 0
    rig.check()


async def test_the_cores_answers_are_never_an_unknown_for_the_server(rig: CRig) -> None:
    """A long mixed run: every call ends OK, nothing latches (no UNKNOWN anywhere), and the core breaks no platform rule."""
    rig.cal.params["probe_frame_max_s"] = 120.0
    for round_no in range(4):
        await rig.service.status("testapp", rig.effect())
        await rig.service.counters("testapp", rig.effect(), reset_max=bool(round_no % 2))
        rig.core.log(f"round {round_no}")
        assert (await rig.service.log("testapp", rig.effect()))["lines"][-1].endswith(f"round {round_no}")
    await rig.service.frame("testapp", rig.effect(), screen="top", eye="left")
    rig.check()


async def _classify(coro) -> tuple[str, Reason | None]:  # noqa: ANN001
    try:
        await coro
    except Refused as exc:
        return "REFUSED", exc.reason
    except Unknown as exc:
        return "UNKNOWN", exc.reason
    except ProbeFailed as exc:
        return "FAILED", exc.reason
    return "OK", None


# ------------------------------------------------------------------------------------------ PM8 against the real core (review B2)
async def test_an_expired_request_is_counted_and_never_answered_by_the_real_core(rig: CRig) -> None:
    before = await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())  # a state request: the fit is what the expiry is computed from
    answers = sum(1 for n in DirNames(rig.folder) if n.startswith("rsp-"))
    kind = await _classify(rig.service.submit_raw("testapp", rig.effect(), expired=True))
    assert kind == ("FAILED", Reason.PROBE_NO_ANSWER)  # the verdict ran to E + S; nothing answered
    rig.world.advance(5.0)
    after = await rig.service.status("testapp", rig.effect())
    assert after["expired"] == before["expired"] + 1 and after["rejected"] == before["rejected"]
    assert after["last_request"]["seq"] > before["last_request"]["seq"]
    assert sum(1 for n in DirNames(rig.folder) if n.startswith("rsp-")) <= answers + 2  # only the status calls' own answers
    rig.check()


async def test_after_a_core_restart_the_old_nonce_request_is_ignored_and_the_next_hello_resyncs(rig: CRig) -> None:
    await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())
    old_nonce = rig.service._apps["testapp"].link.nonce  # noqa: SLF001
    assert old_nonce is not None
    rig.restart_app()
    first = await rig.service.status("testapp", rig.effect())  # the new pid: a hello builds the new fit and nonce
    assert first["boot_nonce"] != f"{old_nonce:08x}" and first["rejected"] == 0
    kind = await _classify(rig.service.submit_raw("testapp", rig.effect(), stale_nonce=old_nonce))
    assert kind == ("FAILED", Reason.PROBE_NO_ANSWER)
    rig.world.advance(5.0)
    after = await rig.service.status("testapp", rig.effect())  # the NO_ANSWER dropped the fit: a hello resyncs, nothing was lost
    assert after["rejected"] == 1 and after["expired"] == 0 and after["boot_nonce"] == first["boot_nonce"] and after["fit"]["valid"]
    assert (await rig.service.counters("testapp", rig.effect()))["frames"] > 0
    rig.check()


# ------------------------------------------------------------------------------------------ non-zero platform time (review m13)
async def test_the_whole_exchange_with_fs_calls_that_take_time_meets_the_real_verdict(host_cli: Path, tmp_path: Path, isolated_env) -> None:
    """50 ms per FS call: the core's expiry and check-to-act path now runs on a clock that moves while it works."""
    r = CRig(host_cli, tmp_path, params={"probe_frame_max_s": 120.0}, fs_delay_ms=50)
    try:
        data = await r.service.status("testapp", r.effect())
        assert data["abi"] == "1.0" and data["fit"]["valid"]
        await r.service.status("testapp", r.effect())
        counters = await r.service.counters("testapp", r.effect(), reset_max=True)
        assert counters["max_epoch_after_reset"] == 1
        r.core.log("slow line")
        assert (await r.service.log("testapp", r.effect()))["lines"][-1].endswith("slow line")
        assert (await r.service.frame("testapp", r.effect(), screen="bottom", eye="left")).frame.header.width == 320
        out = await r.service.hush("testapp", 5, r.effect())
        assert out["seconds"] == 5
        r.world.advance(60.0)
        proof = (await r.service.status("testapp", r.effect()))["hush_proof"]
        assert proof["hush_count_advanced_by_one"] and proof["polls_frozen"]
        assert await _classify(r.service.submit_raw("testapp", r.effect(), expired=True)) == ("FAILED", Reason.PROBE_NO_ANSWER)
        r.world.advance(5.0)
        after = await r.service.status("testapp", r.effect())
        assert after["expired"] == 1
        r.check()
    finally:
        r.core.close()


# ------------------------------------------------------------------------------------------ the hush span bound (RECHECK Rm1)
SLOW = {"probe_chunk_ms": 100.0, "probe_op_ms": 100.0, "probe_clock_margin_ms": 100.0, "probe_check_ms": 500.0, "probe_frame_max_s": 120.0}   # S = 300 ms


def _stale_tmps(folder: Path, n: int) -> None:
    for i in range(n):
        (folder / f"rsp-0000dead-{i + 1:08x}.tmp").write_bytes(b"half an answer")


@pytest.mark.parametrize("stale", [0, 4])
async def test_the_hush_span_bound_holds_for_the_real_core_with_up_to_four_stale_tmp_names(host_cli: Path, tmp_path: Path, isolated_env,
                                                                                         stale: int) -> None:
    """Between the expiry check and the ``app_ms`` sample the real core sweeps up to 4 stale ``.tmp`` names and opens its own
    ``.tmp``: five FS calls of up to ``op_ms`` each, so ``S`` (one call) is not a bound of the gap. 80 ms per call is inside
    ``probe_op_ms``; the span comes out 400 ms short, which the old bound ``arg * 1000 - S`` (at most 300 ms short) refused as
    UNKNOWN PROBE_HUSH_UNREADABLE and a latch."""
    r = CRig(host_cli, tmp_path, params=SLOW, fs_delay_ms=80)
    try:
        await r.service.status("testapp", r.effect())
        _stale_tmps(r.folder, stale)
        out = await r.service.hush("testapp", 5, r.effect())
        assert out["seconds"] == 5 and out["window_narrowed"]
        r.check()
    finally:
        r.core.close()


def test_the_python_sweep_bound_mirrors_the_cores_sweep_limit() -> None:
    """``SWEEP_TMPS_MAX`` is the ``max`` that ``answer()`` hands to ``sweep_tmps``; if the core changes it, this fails."""
    import re

    from threeds_mcp.appprobe.service import SWEEP_TMPS_MAX

    text = (ROOT / "debugprobe" / "core" / "mcpprobe_req.c").read_text()
    found = re.findall(r"if \(!sweep_tmps\(c, (\d+)\)\) \{ /\* before each answer \*/", text)
    assert found == [str(SWEEP_TMPS_MAX)], found
