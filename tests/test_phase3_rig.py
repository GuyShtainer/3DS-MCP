"""Phase 3 review B1 and m6: the sitting script's REAL rig (``tools/phase3_rig.real_rig_factory``) built through the server's
own wiring and run against the loopback fakes of the console (the socket-level vFile and GDB stubs, the FTP model and the
real-time probe app of the stdio end-to-end rig). Not only ``FakeProbeFiles``: the real ``SdFiles`` (rule 7, ``put_new``,
the vFile client), the real ``GdbClient`` and ``MemoryTransport`` and the real ``ProbeService`` with a ``RecordingTransport``.

Real time: the probe timing is the calibration's minimum, so one exchange takes about a second."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import anyio
import pytest

from tests.fakes.e2e import (
    BOOT,
    EDGES,
    FLAGS,
    PROBE_FLAGS,
    TickingStub,
    boot_txt,
    calibration_toml,
    mailbox_memory,
    server_env,
    write_state,
)
from tests.fakes.e2e import MAILBOX_ADDR
from tests.fakes.e2e_probe import FOLDER as PROBE_FOLDER
from tests.fakes.e2e_probe import E2EProbeApp
from tests.fakes.files import SHOT_DIR, FakeVFileStub
from tests.fakes.ftpd_model import ModelFtpd
from threeds_mcp.appprobe.transport_files import Effect
from threeds_mcp.config import state_dir
from threeds_mcp.files.vfile import VFileClient
from threeds_mcp.manifests import ManifestRegistry, default_recipes_dir
from threeds_mcp.manifests.accept import AcceptanceStore
from threeds_mcp.run import RunStore
from threeds_mcp.screens.image import make_test_bmp
from tools import phase3_rows as rows
from tools.phase3_rig import RealConsolePort, RunForwarder, ServiceRig, real_rig_factory

pytestmark = pytest.mark.anyio
FAST = "probe_answer_ms = 1000\nprobe_put_s = 2\nprobe_check_ms = 100\nprobe_chunk_ms = 100\nprobe_op_ms = 100\nprobe_clock_margin_ms = 100\n"
ARM = "sdmc:/3ds-mcp/fsmatrix/arm.txt"


class Marks:
    """An ``Effect`` that records what the transport and the port told it."""

    def __init__(self) -> None:
        self.marked: list[str] = []
        self.cleared = 0
        self.effect = Effect(self.marked.append, self._clear, lambda: 1e9)

    def _clear(self) -> None:
        self.cleared += 1
        self.marked.clear()


class Console:
    """The fakes and the real rig built over them."""

    def __init__(self) -> None:
        self.vfile = FakeVFileStub({BOOT: boot_txt(), EDGES: b"1,1,A,down\n"})
        self.vfile.dirs |= {"sdmc:/3ds-mcp/probe", PROBE_FOLDER, "sdmc:/3ds-mcp/fsmatrix"}
        self.ftpd = ModelFtpd({"/luma/screenshots/shota_top.bmp": b"x", "/luma/screenshots/shota_bot.bmp": b"x"})
        self.probe = E2EProbeApp(self.vfile.files)
        self.stub = TickingStub()
        self.stub.memory[MAILBOX_ADDR] = mailbox_memory()
        self.rig: ServiceRig | None = None
        self.run: RunStore | None = None

    def close(self) -> None:
        if self.rig is not None:
            self.rig.close()
        self.probe.close()
        self.vfile.close()
        self.ftpd.close()


def accept_manifests() -> None:
    """The human's earlier yes to the shipped recipes (the guard confirm), as the acceptance store holds it."""
    registry = ManifestRegistry(state_dir(), recipes_dir=default_recipes_dir(),
                                elf_dirs=[state_dir() / "elf", default_recipes_dir().parent / "testapp"])  # fmt: skip
    registry.reload()
    for entry in registry.pending():
        AcceptanceStore(state_dir()).record(entry.model)


async def build(monkeypatch: pytest.MonkeyPatch, *, bind: bool = True, flags: tuple[str, ...] = FLAGS + PROBE_FLAGS):
    console = Console()
    write_state(calibration=calibration_toml(flags=flags, extra_params=FAST + "probe_frame_max_s = 120\n", halt_budget_s=1.0))
    accept_manifests()
    async with console.stub.serving():
        for key, value in server_env(console.stub.port, console.vfile.port, console.ftpd.port, 1).items():
            monkeypatch.setenv(key, value)
        console.probe.start()
        args = rows.build_parser().parse_args([])
        console.rig = await anyio.to_thread.run_sync(real_rig_factory, args, state_dir())
        if bind:
            console.run = RunStore(state_dir(), rows._RealClock(), inflight=lambda: 0)  # noqa: SLF001
            console.run.start("rig-test")
            console.rig.bind_run(console.run)
        try:
            yield console
        finally:
            await anyio.to_thread.run_sync(console.close)


@pytest.fixture
async def built(monkeypatch: pytest.MonkeyPatch):
    async for console in build(monkeypatch):
        yield console


async def in_thread(fn, *args, **kwargs):  # noqa: ANN001, ANN201
    return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))


# ------------------------------------------------------------------------------------------------ the port
async def test_the_console_port_stats_reads_and_counts_open_errors_through_the_real_files_service(built: Console) -> None:
    rig = built.rig
    assert rig is not None and isinstance(rig.port, RealConsolePort)
    folder = await in_thread(rig.stat, "sdmc:/3ds-mcp/testapp")
    assert folder.exists
    boot = await in_thread(rig.stat, BOOT)
    assert boot.exists and await in_thread(rig.size, BOOT) == len(boot_txt())
    assert not (await in_thread(rig.stat, "sdmc:/3ds-mcp/testapp/none.csv")).exists
    assert (await in_thread(rig.stat, f"{PROBE_FOLDER}")).exists                # the generic stat is allowed in the probe tree
    assert await in_thread(rig.read_range, BOOT, 0, 10) == boot_txt()[:10]
    assert await in_thread(rig.read_range, BOOT, 5, 3) == boot_txt()[5:8]
    with pytest.raises(rows.RigError):
        await in_thread(rig.read_range, f"{PROBE_FOLDER}/boot.txt", 0, 4)         # the policy closes the probe tree to reads
    assert await in_thread(rig.open_error_count) == 0                            # a stat of a missing name is not an open error
    assert await in_thread(rig.pid_of, "0MCPTEST") == 42 and await in_thread(rig.pid_of, "nothere") is None
    assert await in_thread(rig.has_flag, "gdb_attach") and not await in_thread(rig.has_flag, "gdb_read_running")


async def test_put_uses_phase_1s_fenced_put_marks_before_and_clears_after_and_an_f_minus_1_open_is_counted(built: Console) -> None:
    rig = built.rig
    assert rig is not None
    marks = Marks()
    out = await in_thread(rig.put, ARM, b"arm\n", effect=marks.effect)
    assert out.ok and built.vfile.files[ARM] == b"arm\n" and marks.marked == [] and marks.cleared == 1
    assert any(entry.get("event") == "own_file" for entry in built.run.records("own_file")), "the put wrote its record into the script's run"
    refused = await in_thread(rig.put, "sdmc:/luma/x.bin", b"x", effect=marks.effect)
    assert (refused.kind, refused.reason) == (rows.REFUSED, "PATH_POLICY") and marks.marked == [] and "sdmc:/luma/x.bin" not in built.vfile.files
    built.vfile.emfile_next_opens = 1                                             # the server answers F-1 (EMFILE) to the next open
    again = await in_thread(rig.put, "sdmc:/3ds-mcp/fsmatrix/arm2.txt", b"x", effect=marks.effect)
    assert again.ok
    assert await in_thread(rig.open_error_count) == 1


async def test_without_a_bound_run_nothing_is_sent_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """RECHECK Rm6: ``put_new`` records only after its create, so the forwarder alone could not stop an unrecorded write. The rig refuses
    every sending method with a RigError before any mark or packet while the run is unbound (the old test expected a RecordError from
    ``put``, but a ``hello`` would have written its ``req-`` and marker unrecorded)."""
    async for console in build(monkeypatch, bind=False):
        marks = Marks()
        writes = lambda: [n for n in console.vfile.files if n.startswith("sdmc:/3ds-mcp/probe") or n == ARM]  # noqa: E731
        before = writes()
        for call in (lambda: console.rig.put(ARM, b"arm\n", effect=marks.effect), lambda: console.rig.hello(effect=marks.effect),
                     lambda: console.rig.state(effect=marks.effect), lambda: console.rig.reset(effect=marks.effect),
                     lambda: console.rig.frame(1, 0, effect=marks.effect), lambda: console.rig.hush(5, effect=marks.effect),
                     lambda: console.rig.submit_raw("state", stale_nonce=1, expired=False, effect=marks.effect),
                     lambda: console.rig.mem_pub(halted=True, effect=marks.effect)):
            with pytest.raises(rows.RigError, match="not bound"):
                await in_thread(call)
        assert marks.marked == [] and marks.cleared == 0, "no mark was set"
        assert writes() == before and ARM not in console.vfile.files, "no byte was written"
        assert not console.probe.accepted, "no request reached the app"
        console.rig.bind_run(RunStore(state_dir(), rows._RealClock(), inflight=lambda: 0))   # noqa: SLF001 - an unstarted run still binds
        assert console.rig._run_proxy.bound                                      # noqa: SLF001


async def test_the_screenshot_folder_is_listed_over_ftpd_and_a_shot_taken_by_hand_is_read_as_this_runs_own(built: Console) -> None:
    rig = built.rig
    assert rig is not None
    top = await in_thread(rig.shot_names, 0)
    bottom = await in_thread(rig.shot_names, 1)
    assert top == ["shota_top.bmp"] and bottom == ["shota_bot.bmp"]
    built.vfile.files[f"{SHOT_DIR}/{top[0]}"] = make_test_bmp(64, 48, lambda x, y: (x % 256, y % 256, 7))
    image = await in_thread(rig.read_shot, top[0])
    assert (image.width, image.height) == (64, 48)
    assert image.rgb[(5 * 64 + 9) * 3 : (5 * 64 + 9) * 3 + 3] == bytes((9, 5, 7))
    with pytest.raises(rows.RigError):
        await in_thread(rig.read_shot, "../x_top.bmp")


async def test_the_listing_needs_ftpd_and_says_so(built: Console) -> None:
    built.ftpd.close()                                                           # ftpd is not running: the port is closed
    with pytest.raises(rows.RigError, match="ftpd"):
        await in_thread(built.rig.shot_names, 0)


# ------------------------------------------------------------------------------------------------ the probe through the rig
async def test_hello_state_and_the_hostile_request_through_the_real_wiring(built: Console) -> None:
    rig = built.rig
    assert rig is not None
    marks = Marks()
    hello = await in_thread(rig.hello, effect=marks.effect)
    assert hello.ok and hello.data["pid"] == 42 and hello.data["header"]["poll_ms"] == 250 and marks.marked == []
    state = await in_thread(rig.state, effect=marks.effect)
    assert state.ok and state.data["seq"] > hello.data["seq"] and rig.fit() is not None
    taken = list(built.probe.accepted)
    assert taken[0][0] == 0 and taken[-1][0] == 1                                 # (a second hello may come first: W is only 1 s here)
    # the hostile request: the same put_new / marker / verdict, answered by nobody
    t0 = rig.server_ms()
    stale = await in_thread(rig.submit_raw, "state", stale_nonce=0x0BADBEEF, expired=False, effect=marks.effect)
    assert (stale.kind, stale.reason) == (rows.FAILED, "PROBE_NO_ANSWER") and marks.marked == []
    assert rig.server_ms() - t0 >= 2000 + 1000, "the verdict went through E + S"
    commands = lambda: [(cmd, seq) for cmd, _s, seq in built.probe.accepted if cmd != 0]  # noqa: E731 - hellos may come first
    assert commands() == [(cmd, seq) for cmd, _s, seq in taken if cmd != 0]       # the app took neither hostile request
    expired = await in_thread(rig.submit_raw, "state", stale_nonce=None, expired=True, effect=marks.effect)
    assert (expired.kind, expired.reason) == (rows.FAILED, "PROBE_NO_ANSWER")
    assert commands() == [(cmd, seq) for cmd, _s, seq in taken if cmd != 0]
    assert await in_thread(rig.open_error_count) == 0
    with pytest.raises(rows.RigError):
        await in_thread(rig.submit_raw, "hush", stale_nonce=None, expired=True, effect=marks.effect)
    back = await in_thread(rig.hello, effect=marks.effect)                        # the NO_ANSWER dropped the fit: a hello resyncs
    assert back.ok


async def test_halted_comes_from_what_the_gdb_client_did(built: Console) -> None:
    rig = built.rig
    assert rig is not None
    marks = Marks()
    out = await in_thread(rig.mem_pub, halted=False, effect=marks.effect)         # gdb_read_running is off: the client halts every time
    assert out.ok and out.data["halted"] is True and out.data["requested_halted"] is False
    assert out.data["pub"]["header"]["boot_nonce"] == 0x5EED1234 and "frames" in out.data["pub"]["counters"]
    assert built.stub.sent("vAttach"), "the client really attached and halted"


# ------------------------------------------------------------------------------------------------ refusals before anything is sent
async def test_an_inert_or_unaccepted_console_is_refused_by_the_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    write_state(calibration=calibration_toml(flags=FLAGS), accept=False)
    args = rows.build_parser().parse_args([])
    with pytest.raises(rows.RigError, match="not accepted"):
        await in_thread(real_rig_factory, args, state_dir())


async def test_no_console_toml_is_refused_by_the_factory(isolated_env) -> None:
    write_state(calibration="", host=False)
    args = rows.build_parser().parse_args([])
    with pytest.raises(rows.RigError):
        await in_thread(real_rig_factory, args, state_dir())


# ------------------------------------------------------------------------------------------------ pins (review m6)
def _attrs_on(source: str, owner: str) -> set[str]:
    """Every ``self.<owner>.X`` attribute name used in ``source`` (a class body, dedented)."""
    import textwrap

    found = set()
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and node.value.attr == owner \
                and isinstance(node.value.value, ast.Name) and node.value.value.id == "self":
            found.add(node.attr)
    return found


def test_the_rig_touches_only_public_members_of_the_probe_service() -> None:
    """m6: an H2 refactor must break loudly. Every ``self.service.X`` the rig uses is public, and exists on the class."""
    from threeds_mcp.appprobe.service import ProbeService

    used = _attrs_on(inspect.getsource(ServiceRig), "service")
    assert used, "the rig uses the service"
    assert not [name for name in used if name.startswith("_")], used
    instance_attributes = {"transport", "cal", "gdb"}                              # set in ProbeService.__init__
    for name in used - instance_attributes:
        assert callable(getattr(ProbeService, name)), name
    init = inspect.getsource(ProbeService.__init__)
    for name in instance_attributes:
        assert f"self.{name}" in init or f", self.{name}" in init or name in init, name
    for name in ("hello", "state", "reset", "submit_raw", "fit_bounds", "cached_log_bytes", "frame_capacity", "manifest_of", "precheck",
                 "check_hush", "note_processes", "frame", "hush"):
        assert name in used or callable(getattr(ProbeService, name)), name


def test_the_rig_reads_no_private_member_of_any_service() -> None:
    text = Path(inspect.getsourcefile(ServiceRig)).read_text()  # type: ignore[arg-type]
    for needle in ("service._", "self.memory._", "self.client._", "port._apps", ".link.fit"):
        assert needle not in text, needle


def test_the_run_forwarder_fails_closed_until_it_is_bound() -> None:
    from threeds_mcp.run import RecordError

    forwarder = RunForwarder()
    assert not forwarder.bound and forwarder.current() is None and forwarder.records("own_file") == [] and forwarder.unknown_pending() == ""
    with pytest.raises(RecordError):
        forwarder.record({"event": "put_new"})

    class Run:
        def __init__(self) -> None:
            self.lines: list[dict] = []

        def record(self, entry) -> None:  # noqa: ANN001
            self.lines.append(entry)

    run = Run()
    forwarder.bind(run)
    forwarder.record({"event": "x"})
    assert run.lines == [{"event": "x"}]


def test_main_without_deps_uses_the_real_rig_and_a_missing_console_is_a_refusal_not_a_crash(isolated_env, capsys) -> None:
    """The default ``Deps`` of ``main`` connects the real rig (B1). With no console.toml the script prints a refusal and exits 2."""
    write_state(calibration="", host=False)
    code = rows.main(["--state-dir", str(state_dir()), "--results", str(state_dir() / "R.md")])
    assert code == 2 and "refused:" in capsys.readouterr().out


def test_the_vfile_client_counts_open_failures_and_unanswered_creates() -> None:
    stub = FakeVFileStub({"sdmc:/3ds-mcp/a.txt": b"x"})
    stub.dirs |= {"sdmc:/3ds-mcp"}
    try:
        client = VFileClient("127.0.0.1", connect=stub.connect, pause_s=0.0)
        client.read_file("sdmc:/3ds-mcp/a.txt", lambda n: None)
        assert client.open_errors == 0
        stub.emfile_next_opens = 1
        client.read_file("sdmc:/3ds-mcp/a.txt", lambda n: None)                    # the EMFILE is retried once and succeeds
        assert client.open_errors == 1
        with pytest.raises(Exception):  # noqa: B017, PT011 - rule 7 stops it locally: no packet, no count
            client.read_file("sdmc:/3ds-mcp/none.txt", lambda n: None)
        assert client.open_errors == 1
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------------ PM6 through Sitting (RECHECK RM1)
def _sitting(console: Console):  # noqa: ANN202
    deps = rows.Deps(say=lambda _t: None, ask=lambda _p: "y", rig_factory=lambda *_a: console.rig)
    args = rows.build_parser().parse_args(["--state-dir", str(state_dir()), "--results", str(state_dir() / "R.md")])
    sitting = rows.Sitting(args, deps, console.rig, console.run, state_dir(), rows._new_state())  # noqa: SLF001
    sitting.rows["PM2"] = {"status": rows.PASS, "numbers": {}, "note": "", "utc": "", "step": ""}
    return sitting


async def test_pm6_through_sitting_with_the_real_rig_flag_off_counts_halted_reads_by_what_the_client_did(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rows, "PM6_HALTED_READS", 2)
    async for console in build(monkeypatch):
        sitting = _sitting(console)
        assert not console.rig.has_flag("gdb_read_running")
        await in_thread(sitting.run_rows, ["PM6"], set())
        row = sitting.rows["PM6"]
        assert row["numbers"]["halted_reads"] == 2 and "skipped" in str(row["numbers"]["continued_reads"]), row
        assert "NOT RUN" not in row["note"] and "halted=" not in row["note"], row
        assert row["status"] != rows.NOT_RUN, row                     # the reads were counted as halted, then judged on the fields


async def test_pm6_through_sitting_with_the_real_rig_flag_on_never_counts_a_continued_read_as_halted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reproduction of RM1: with ``gdb_read_running`` cleared the first read attaches and leaves the process running, every read
    reports ``halted`` False, and the row used to count three ``mem_pub(halted=True)`` calls as H8's halted reads."""
    monkeypatch.setattr(rows, "PM6_CONTINUED_READS", 3)
    async for console in build(monkeypatch, flags=FLAGS + PROBE_FLAGS + ("gdb_read_running",)):
        sitting = _sitting(console)
        assert console.rig.has_flag("gdb_read_running")
        probe = await in_thread(console.rig.mem_pub, halted=True, effect=Marks().effect)
        assert probe.ok and probe.data["halted"] is False, "the client reads the process running whatever the row asks"
        await in_thread(sitting.run_rows, ["PM6"], set())
        row = sitting.rows["PM6"]
        assert str(row["numbers"]["halted_reads"]).startswith("none"), row
        assert row["status"] != rows.PASS and "halted" not in sitting.ctx.get("pm6_phases", {}), row
        assert row["numbers"]["continued_reads"] == 3, row
        assert "no halted phase is on record" in row["note"], row
