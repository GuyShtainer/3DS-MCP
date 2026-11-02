"""Review M3: ``tools/azahar_probe.py`` (the Azahar functional gate's host script) against the REAL host-built C core, so the
script is proven before the Mac uses it on ``debugprobe/ctr/`` for the first time. The script and the core share one virtual clock
(``tests.fakes.appprobe.World``); the folder is a real directory the core's CLI also sees (``tests/test_hostprobe_core.py``)."""

from __future__ import annotations

import pytest

from tests.fakes.appprobe import World
from tests.test_hostprobe_core import PROC8, CRig, DirNames, host_cli, rig  # noqa: F401 - fixtures
from threeds_mcp.appprobe import request as rq
from tools import azahar_probe as az

pytestmark = pytest.mark.skipif(not __import__("shutil").which("cc"), reason="no C compiler (cc) on this machine")


class WorldClock:
    """The script's clock on the test's virtual time: a sleep advances the world (the core runs inside it)."""

    def __init__(self, world: World) -> None:
        self.world = world

    def mono(self) -> float:
        return self.world.mono()

    def sleep(self, seconds: float) -> None:
        self.world.advance(seconds)


def client_for(rig: CRig, *, proc8: str = PROC8, wait_s: float = 15.0) -> az.Client:
    return az.Client(rig.folder, proc8, WorldClock(rig.world), say=lambda _t: None, wait_s=wait_s)


def test_every_step_passes_against_the_real_core(rig: CRig) -> None:
    said: list[str] = []
    report = az.run(client_for(rig), say=said.append)
    assert [s.name for s in report.steps] == ["hello", "state", "frame bottom", "frame top", "frame top right eye", "hush", "hush proof", "reset"]
    assert report.passed, report.lines()
    assert "320x240 RGB565" in report.steps[2].detail and "400x240" in report.steps[3].detail and "NO_EYE" in report.steps[4].detail
    assert "hush counted once" in report.steps[6].detail and "max epoch 0 -> 1" in report.steps[7].detail
    assert all(line.startswith("PASS") for line in said) and len(said) == 8
    rig.check()                                                     # the core broke no platform rule while the script drove it


def test_3d_on_the_right_eye_comes_back_as_a_frame(rig: CRig) -> None:
    rig.core.send("is3d 1")
    report = az.run(client_for(rig))
    assert report.passed and "400x240" in report.steps[4].detail
    rig.check()


def test_the_script_writes_only_exclusive_req_and_go_names_of_its_own_session(rig: CRig, monkeypatch: pytest.MonkeyPatch) -> None:
    client = client_for(rig)
    created: list[str] = []
    real = az.Client._create

    def spy(path, data):  # noqa: ANN001, ANN202
        created.append(path.name)
        assert path.parent == rig.folder and not path.exists(), "an exclusive create in the probe folder, never an overwrite"
        real(path, data)

    monkeypatch.setattr(az.Client, "_create", staticmethod(spy))
    assert az.run(client).passed
    session = f"{client.session:08x}"
    assert created and all(n.startswith((f"req-{session}-", f"go-{session}-")) for n in created)
    assert len(created) == 2 * client.seq                            # one req- and one marker per request, nothing else
    # the marker names are the server's own builder's
    assert all(rq.parse_marker_name(n) for n in created if n.startswith("go-"))


def test_the_requests_use_the_hellos_nonce_and_an_expiry_in_the_apps_clock(rig: CRig) -> None:
    client = client_for(rig)
    pub = client.hello()
    assert client.nonce == pub.header.boot_nonce and client.offset_ms is not None
    seen = []
    real = client.submit

    def watch(cmd, **kw):  # noqa: ANN001, ANN202
        before = set(DirNames(rig.folder))
        response = real(cmd, **kw)
        new = [n for n in set(DirNames(rig.folder)) - before if n.startswith("go-")]
        seen.extend(new)
        return response

    client.submit = watch  # type: ignore[method-assign]
    client.state()
    marker = rq.parse_marker_name(seen[0]) if seen else None
    assert marker is not None and marker.exp != 0
    ahead = (marker.exp - client.app_now_ms()) % az.U32
    assert 55_000 < ahead <= az.REQUEST_LIFE_MS                       # a minute from the app's clock when it was made, minus what has passed


def test_a_wrong_process_name_is_a_failed_hello_and_the_run_stops_there(rig: CRig) -> None:
    report = az.run(client_for(rig, proc8="OTHERAPP"))
    assert [s.name for s in report.steps] == ["hello"] and not report.passed and "proc8" in report.steps[0].detail


def test_an_app_that_never_answers_is_one_failed_step_not_a_hang(rig: CRig) -> None:
    rig.core.running = False
    report = az.run(client_for(rig, wait_s=3.0))
    assert [s.name for s in report.steps] == ["hello"] and not report.steps[0].ok and "no answer" in report.steps[0].detail


def test_main_prints_and_returns_the_exit_code(rig: CRig, capsys: pytest.CaptureFixture[str]) -> None:
    said: list[str] = []
    assert az.main(["--sd", str(rig.sdmc), "--proc8", PROC8], clock=WorldClock(rig.world), say=said.append) == 0
    assert said[-1].startswith("ALL PASS") and any(line.startswith("PASS  hello") for line in said)
    assert az.main(["--sd", str(rig.sdmc / "nowhere")], clock=WorldClock(rig.world), say=said.append) == 2
    assert "refused" in said[-1] and "Nothing was written" in said[-1]
    rig.check()
