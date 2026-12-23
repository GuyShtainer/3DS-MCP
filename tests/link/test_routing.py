"""M4-2: detection (PLAN 9.2), the route table, a call that never changes road, n3ds_status, and n3ds_reboot (PLAN 4.8) with its
proof by boot count. Scripted consoles and a fast clock: no real waits (120 fake seconds take about a second). Throwaway keys;
test addresses are loopback."""

import socket
import struct
import time

import anyio
import pytest

from tests.link.waitclock import WaitClock
from tests.fakes.screens import make_screen_rig
from tests.link.scripted import Conn, ScriptedConsole, status_payload
from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_REBOOT, Detection, detect
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.linktools import build_link_tools
from threeds_mcp.server.results import Reason
from threeds_mcp.server.routing import STATUS_GROUPS, RouteTable, decide

KEY = bytes(range(70, 102))
SCALE = 200.0
CAPS_NO_REBOOT = 0b11
CAPS_ALL = 0x1FFF


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Console(ScriptedConsole):
    """A scripted console whose HELLO_R flags and capabilities the test chooses."""

    def __init__(self, *a, hello_flags=None, caps=CAPS_ALL, **kw):
        self.hello_flags, self.caps = hello_flags, caps
        super().__init__(*a, **kw)

    def _hello(self, conn):
        flags = self.hello_flags if self.hello_flags is not None else (1 if self.key else 0)
        hello = frames.HelloR(3, 7, 13, 4, b"\0\0\0\0", flags, self.caps, bytes(range(0x40, 0x50)))
        conn.send(frames.T_HELLO_R, frames.encode_hello_r(hello))


@pytest.fixture
def make():
    made = []

    def build(scenario=None, **kw):
        console = Console(KEY, scenario, **kw)
        made.append(console)
        return console

    yield build
    for console in made:
        console.stop()


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def detect_at(port, key=KEY):
    return detect("127.0.0.1", port, key, clock=WaitClock(SCALE), io_timeout=10.0)


def det(route="link", code="", caps=CAPS_ALL):
    hello = frames.HelloR(3, 7, 13, 4, b"\0" * 4, 1, caps, bytes(16))
    return Detection(route, code, code, 0.0, hello)


# ---- detection ------------------------------------------------------------------------------------------------------
def test_detect_link_when_auth_passes(make):
    found = detect_at(make(lambda c: c.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=9))})).port)
    assert (found.route, found.code) == ("link", "") and found.caps == CAPS_ALL
    assert found.status is not None and found.status.boot_count == 9
    assert "reboot_self_remove" in found.cap_names()


def test_detect_no_answer_is_stock():
    found = detect_at(closed_port())
    assert (found.route, found.code) == ("stock", "unreachable")


@pytest.mark.parametrize(
    ("flags", "key", "code"),
    [(0x0002 | 1, KEY, "inert"), (0, KEY, "not_paired"), (1, None, "not_paired"), (0x0002 | 1, None, "inert")],
)
def test_detect_hello_answered_but_unusable_is_stock_with_a_note(make, flags, key, code):
    found = detect_at(make(hello_flags=flags).port, key)
    assert (found.route, found.code) == ("stock", code) and found.note


def test_detect_wrong_key_is_stock_bad_key(make):
    found = detect_at(make().port, key=bytes([5]) * 32)
    assert (found.route, found.code) == ("stock", "bad_key")


def test_detect_something_that_is_not_the_fork_is_stock():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    import threading

    def junk():
        conn, _ = server.accept()
        conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + b"x" * 64)
        time.sleep(0.5)
        conn.close()

    threading.Thread(target=junk, daemon=True).start()
    found = detect_at(server.getsockname()[1])
    server.close()
    assert found.route == "stock" and found.code in {"protocol", "lost"}


def test_detect_no_host_is_stock():
    assert detect(None).code == "no_host"


# ---- the route table of PLAN 9.2 ------------------------------------------------------------------------------------
def d(*a, **kw):
    kw.setdefault("bit", None)
    kw.setdefault("link_only", False)
    return decide(*a, tool="n3ds_x", **kw)


@pytest.mark.parametrize("requested", ["auto", "link", "stock"])
def test_never_detected(requested):
    got = d(requested, None)
    assert got.refusal is None
    assert got.route == ("stock" if requested != "link" else "link")


def test_never_detected_link_only_tries_the_link():
    assert d("auto", None, link_only=True).route == "link"


@pytest.mark.parametrize("code", ["unreachable", "not_paired", "inert", "bad_key", "unsupported", "busy"])
def test_stock_detection(code):
    found = det("stock", code)
    auto = d("auto", found)
    assert (auto.route, auto.refusal) == ("stock", None) and code in auto.note  # everything works as today, plus a note
    assert d("stock", found).route == "stock"
    for refused in (d("link", found), d("auto", found, link_only=True)):  # link-only tools say the fix
        assert refused.refusal is not None and refused.refusal.cls.value == "REFUSED" and refused.refusal.text
    assert d("link", found).refusal.reason == {
        "unreachable": Reason.LINK_UNREACHABLE, "not_paired": Reason.LINK_NOT_PAIRED, "inert": Reason.LINK_INERT,
        "bad_key": Reason.LINK_BAD_KEY, "unsupported": Reason.LINK_UNSUPPORTED, "busy": Reason.LINK_UNREACHABLE,
    }[code]


def test_link_detection_routes_every_capability_the_console_reports():
    found = det("link")
    assert d("auto", found, bit=1).route == "link" and d("link", found, bit=1).route == "link"
    assert d("stock", found, bit=1).route == "stock"  # an explicit stock is honoured


def test_link_detection_without_the_bit_the_rest_stay_stock():
    found = det("link", caps=CAPS_NO_REBOOT)
    auto = d("auto", found, bit=CAP_REBOOT)
    assert (auto.route, auto.refusal is None) == ("stock", True) and "reboot" in auto.note
    assert d("link", found, bit=CAP_REBOOT).refusal.reason is Reason.LINK_UNSUPPORTED
    assert d("auto", found, bit=CAP_REBOOT, link_only=True).refusal.reason is Reason.LINK_UNSUPPORTED


def test_a_link_only_tool_has_no_stock_route():
    assert d("stock", det("link"), link_only=True).refusal.reason is Reason.BAD_ARGUMENT


@pytest.mark.anyio
async def test_table_detects_again_only_after_a_loss():
    runs = []
    table = RouteTable(lambda: runs.append(1) or det(), lambda: 0.0)
    # FTP-F2a (FTP-PLAN 3.1): nothing detected yet is detected first, because FTP is never chosen on "not known"
    assert (await table.resolve("auto", bit=1, tool="t")).route == "link" and len(runs) == 1
    assert (await table.resolve("auto", bit=1, tool="t")).route == "link" and len(runs) == 1
    table.mark_lost("test")
    await table.resolve("auto", bit=1, tool="t")
    assert len(runs) == 2 and not table.describe()["redetect_due"]


def test_describe_never_connects_and_hides_the_address(make):
    console = make(lambda c: c.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=3))}))
    table = RouteTable(lambda: detect_at(console.port), lambda: 100.0)
    assert table.describe()["current"] == "unknown"
    assert console.connections == []
    table.refresh()
    seen = len(console.connections)
    data = table.describe()
    assert len(console.connections) == seen  # describe asked nothing
    assert data["current"] == "link" and data["fork"]["build"] == 7 and data["capabilities"]["bits"] == CAPS_ALL
    assert data["console"]["boot_count"] == 3 and "not_reported_yet" in data
    assert "127.0.0.1" not in repr(data) and KEY.hex() not in repr(data)


# ---- the tools, through the gate ------------------------------------------------------------------------------------
def reboot_scenario(boot_after=6, reboot_reply=None, raise_after_ok=True):
    """First connection: STATUS boot 5, REBOOT answers OK and the console goes away. Later ones: boot ``boot_after``."""
    seen = {}

    def reboot(conn: Conn, frame):
        seen["payload"] = frame.payload
        if reboot_reply:
            conn.err(*reboot_reply)
            return
        conn.ok()
        if raise_after_ok:
            raise ConnectionError

    def scenario(conn: Conn):
        boot = 5 if conn.index == 0 else boot_after
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=boot)), frames.T_REBOOT: reboot})

    return scenario, seen


class Rig:
    def __init__(self, console, table, directory):
        self.directory = directory
        self.links: list[link.Link] = []
        self.console, self.table = console, table
        target = link.LinkTarget("127.0.0.1", KEY, console.port)

        def factory(t):
            lk = link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0)
            self.links.append(lk)
            return lk

        specs = build_link_tools(table, link_target=lambda: target, link_factory=factory)
        self.rig = make_screen_rig(directory, extra_specs=specs)

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)


def rig_for(console, directory, detection=None):
    table = RouteTable(lambda: detection or det(), lambda: 0.0)
    table.refresh()
    return Rig(console, table, directory)


@pytest.mark.anyio
async def test_reboot_is_ok_only_by_the_boot_count(make, isolated_env):
    scenario, seen = reboot_scenario()
    rig = rig_for(make(scenario), isolated_env)
    started = time.monotonic()
    text = await rig.text("n3ds_reboot")
    assert text.startswith("OK"), text
    assert "boot_count+1" in text and time.monotonic() - started < 15
    assert seen["payload"][16] == 0  # force clear
    assert rig.table.describe()["redetect_due"]  # the next call looks for the fork again
    assert read_latch(isolated_env) is None


@pytest.mark.anyio
async def test_reboot_force_flag_is_sent(make, isolated_env):
    scenario, seen = reboot_scenario()
    rig = rig_for(make(scenario), isolated_env)
    assert (await rig.text("n3ds_reboot", force=True)).startswith("OK")
    assert seen["payload"][16] == 1


@pytest.mark.anyio
async def test_reboot_no_return_in_120_fake_seconds_is_unknown_and_latches(make, isolated_env):
    def scenario(conn: Conn):
        if conn.index > 0:  # the console does not come back
            return
        scenario0(conn)

    scenario0, _ = reboot_scenario()
    rig = rig_for(make(scenario), isolated_env)
    started = time.monotonic()
    text = await rig.text("n3ds_reboot")
    real = time.monotonic() - started
    assert "UNKNOWN link_unsettled" in text and "no_reconnect" in text, text
    assert real < 15  # no real wait of 120 s
    assert text.startswith("LATCH SET")  # UNKNOWN latches until a human clears it
    again = await rig.text("n3ds_reboot")
    assert "REFUSED latch_set" in again, again  # and the latch refuses the next call


@pytest.mark.anyio
async def test_reboot_waits_the_full_120_clock_seconds(make, isolated_env):
    clocks = []

    def scenario(conn: Conn):
        if conn.index > 0:
            return
        scenario0(conn)

    scenario0, _ = reboot_scenario()
    rig = rig_for(make(scenario), isolated_env)
    start = WaitClock(SCALE).now()
    text = await rig.text("n3ds_reboot")
    clocks.append(WaitClock(SCALE).now() - start)
    assert "UNKNOWN" in text and clocks[0] >= link.RECONNECT_REBOOT_S - 5


@pytest.mark.anyio
async def test_reboot_same_boot_count_for_120_seconds_is_unknown(make, isolated_env):
    scenario, _ = reboot_scenario(boot_after=5, raise_after_ok=False)

    def with_query(conn: Conn):
        boot = 5
        conn.serve({
            frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=boot)),
            frames.T_REBOOT: lambda c, f: c.ok(),
            frames.T_OP_QUERY: lambda c, f: c.ok(bytes([1])),  # started, never ends
        })

    rig = rig_for(make(with_query), isolated_env)
    text = await rig.text("n3ds_reboot")
    assert "UNKNOWN link_unsettled" in text, text
    assert text.startswith("LATCH SET"), text
    del scenario


@pytest.mark.anyio
async def test_reboot_running_title_is_failed_and_asks_for_force_in_words(make, isolated_env):
    scenario, _ = reboot_scenario(reboot_reply=(int(frames.ErrorCode.RUNNING_TITLE), 0))
    rig = rig_for(make(scenario), isolated_env)
    text = await rig.text("n3ds_reboot")
    assert text.startswith("FAILED link_error") and "force=true" in text and "running_title" in text
    assert read_latch(isolated_env) is None


@pytest.mark.anyio
async def test_reboot_refused_with_nothing_sent_when_the_route_says_no(make, isolated_env):
    console = make()
    for found, reason in ((det("stock", "inert"), "link_inert"), (det("stock", "not_paired"), "link_not_paired"),
                          (det("stock", "unreachable"), "link_unreachable"), (det("link", caps=CAPS_NO_REBOOT), "link_unsupported")):  # fmt: skip
        sub = isolated_env / reason
        sub.mkdir()
        rig = rig_for(console, sub, found)
        text = await rig.text("n3ds_reboot")
        assert text.startswith(f"REFUSED {reason}"), text
    assert console.connections == []  # nothing was sent, not even a HELLO


@pytest.mark.anyio
async def test_reboot_without_a_stored_key_is_refused(make, isolated_env):
    table = RouteTable(None, lambda: 0.0)
    specs = build_link_tools(table, link_target=lambda: None)
    rig = make_screen_rig(isolated_env, extra_specs=specs)
    assert (await rig.text("n3ds_reboot")).startswith("REFUSED link_not_paired")


@pytest.mark.anyio
async def test_status_has_the_route_section(make, isolated_env):
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    specs = build_link_tools(table)
    from threeds_mcp.server.app import assemble  # noqa: F401

    rig = make_screen_rig(isolated_env, extra_specs=specs)
    assert table.describe()["capabilities"]["bits"] == CAPS_ALL
    assert "n3ds_reboot" in await rig.text("n3ds_status")


# ---- n3ds_screenshot: auto, link, stock; one road per call ---------------------------------------------------------------
class ShotRig:
    def __init__(self, fake, detection, directory=None, **extra):
        self.table = RouteTable(lambda: detection, lambda: 0.0)
        self.table.refresh()
        self.target = link.LinkTarget("127.0.0.1", bytes(range(32)), fake.port)
        self.targets_asked = 0

        def target():
            self.targets_asked += 1
            return self.target

        self.rig = make_screen_rig(directory, spec_kw={"routes": self.table, "link_target": extra.get("link_target", target)})


def shot_caps(bit1=True):
    return CAPS_ALL if bit1 else 0b1


@pytest.mark.anyio
async def test_screenshot_auto_takes_the_link_when_the_fork_answered(fake, isolated_env):
    rig = ShotRig(fake("--fmt", "2"), det("link"), directory=isolated_env)
    text = await rig.rig.text("n3ds_screenshot", which="both")
    assert text.startswith("OK") and '"route": "link"' in text and "weak route" not in text, text
    assert rig.targets_asked == 1


@pytest.mark.anyio
async def test_screenshot_auto_on_stock_says_weak_route_and_never_touches_the_link(fake, isolated_env):
    rig = ShotRig(fake(), det("stock", "unreachable"), directory=isolated_env)
    assert (await rig.rig.text("n3ds_context", name="test_app")).startswith("OK")
    text = await rig.rig.text("n3ds_screenshot")
    assert text.startswith("OK") and "weak route" in text and '"route": "stock"' in text, text
    assert rig.targets_asked == 0


@pytest.mark.anyio
async def test_screenshot_explicit_link_with_no_fork_is_refused_with_the_reason(fake, isolated_env):
    for found, reason in ((det("stock", "not_paired"), "link_not_paired"), (det("stock", "inert"), "link_inert"),
                          (det("link", caps=0b1), "link_unsupported")):  # fmt: skip
        sub = isolated_env / reason
        sub.mkdir()
        rig = ShotRig(fake(), found, directory=sub)
        text = await rig.rig.text("n3ds_screenshot", route="link")
        assert text.startswith(f"REFUSED {reason}"), text
        assert rig.targets_asked == 0


@pytest.mark.anyio
async def test_screenshot_explicit_stock_ignores_a_live_fork(fake, isolated_env):
    rig = ShotRig(fake(), det("link"), directory=isolated_env)
    await rig.rig.text("n3ds_context", name="test_app")
    text = await rig.rig.text("n3ds_screenshot", route="stock")
    assert '"route": "stock"' in text and rig.targets_asked == 0


@pytest.mark.anyio
async def test_a_call_never_changes_road_half_way(fake, isolated_env):
    """The decision is taken once. The table is flipped to stock while the link call runs (inside the target lookup); the call
    still goes down the link, fails there on its own terms, and the stock macro is never run as a fallback."""
    holder = {}

    def target():
        holder["rig"].table.mark_lost("flipped in the middle")
        holder["rig"].table._detector = lambda: det("stock", "unreachable")  # noqa: SLF001
        return link.LinkTarget("127.0.0.1", KEY, closed_port())

    rig = ShotRig(fake(), det("link"), directory=isolated_env, link_target=target)
    holder["rig"] = rig
    text = await rig.rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED link_unreachable"), text  # this call's own failure, not a stock shot
    assert rig.rig.world.opened == 0 if hasattr(rig.rig.world, "opened") else True


@pytest.mark.anyio
async def test_a_lost_link_call_marks_the_table_for_a_new_detection(fake, isolated_env):
    rig = ShotRig(fake(), det("link"), directory=isolated_env, link_target=lambda: link.LinkTarget("127.0.0.1", KEY, closed_port()))
    text = await rig.rig.text("n3ds_screenshot")
    assert text.startswith("REFUSED link_unreachable"), text
    assert rig.table.describe()["redetect_due"]


@pytest.mark.anyio
async def test_the_default_route_without_a_table_is_stock(isolated_env):
    rig = make_screen_rig(isolated_env)
    await rig.text("n3ds_context", name="test_app")
    assert '"route": "stock"' in await rig.text("n3ds_screenshot")


def test_unused():
    assert anyio and struct


# ---- 3ds-mcp rosalina remove, and tools/wifi_cut.sh (dry run only) -------------------------------------------------------
def test_wifi_cut_dry_run_prints_and_changes_nothing(tmp_path):
    import pathlib
    import subprocess

    stub = tmp_path / "networksetup"  # never the real one: it would read this Mac's Wi-Fi
    stub.write_text("#!/bin/sh\ncase \"$1\" in -listallhardwareports) printf 'Hardware Port: Wi-Fi\\nDevice: en9\\n' ;; -getairportpower) echo \"Wi-Fi Power ($2): On\" ;; *) exit 9 ;; esac\n")
    stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    script = pathlib.Path(__file__).resolve().parents[2] / "tools" / "wifi_cut.sh"
    done = subprocess.run(["sh", str(script), "--dry-run", "5"], capture_output=True, text=True, timeout=30, check=False, env=env)  # noqa: S603, S607
    assert done.returncode == 0 and "dry" in done.stdout.lower(), done
    for bad in (["--dry-run"], ["--dry-run", "0"], ["--dry-run", "abc"], ["--dry-run", "9999"], ["--dry-run", "--device", "a;b", "5"]):
        got = subprocess.run(["sh", str(script), *bad], capture_output=True, text=True, timeout=30, check=False, env=env)  # noqa: S603, S607
        assert got.returncode == 2, (bad, got)


def _remove(console, **kw):
    import io

    from threeds_mcp.rosalina.remove import run_remove

    out, err = io.StringIO(), io.StringIO()
    target = kw.pop("target", link.LinkTarget("127.0.0.1", KEY, console.port))
    code = run_remove(out, err, target=target, link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0), **kw)
    return code, out.getvalue() + err.getvalue()


def test_remove_ok(make):
    console = make(lambda c: c.serve({frames.T_SELF_REMOVE: lambda c, f: c.ok(), frames.T_STATUS: lambda c, f: c.ok(status_payload()), frames.T_OP_QUERY: lambda c, f: c.ok(bytes([2]))}))
    code, text = _remove(console, assume_yes=True)
    assert code == 0 and "rosalina.cxi.off" in text and KEY.hex() not in text, text


def test_remove_failed(make):
    console = make(lambda c: c.serve({frames.T_SELF_REMOVE: lambda c, f: c.err(int(frames.ErrorCode.RUNNING_TITLE), 0), frames.T_STATUS: lambda c, f: c.ok(status_payload())}))  # remove reads STATUS first (AU4a)
    assert _remove(console, assume_yes=True)[0] == 1


def test_remove_no_key_and_no_tty_send_nothing(make):
    console = make()
    assert _remove(console, target=None, assume_yes=True)[0] == 2
    assert _remove(console)[0] == 2  # no tty, no --yes
    assert _remove(console, is_tty=True, ask=lambda _p: "n")[0] == 2
    assert console.connections == []


def _described(payload):
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    table.note_status(frames.decode_status(payload))
    return table.describe()


def test_describe_lists_what_a_72_byte_status_does_not_carry():
    data = _described(status_payload())
    assert data["not_reported_yet"] == list(STATUS_GROUPS)  # every group: nothing past byte 71 is carried
    assert "module_headroom" not in STATUS_GROUPS and "module_headroom" not in data["not_reported_yet"]
    assert "battery_pct" not in data["console"]


def _console_94() -> bytes:
    """What the console sends since M1c-1: the hand-written 94 bytes with bytes 72 and 73 at 0xFF (the M2 glue fills them)."""
    from tests.link.test_frames import vector

    out = bytearray(vector("status_ok_94"))
    out[72] = out[73] = 0xFF
    return bytes(out)


def test_describe_94_byte_status_lists_no_sd_timers_or_battery_charging():
    data = _described(_console_94())
    left = data["not_reported_yet"]
    assert not ({"sd_free", "timers", "battery_charging"} & set(left)), left
    assert {"running_title", "cpu_clock", "permissions", "armed", "grants", "staged_update", "stream"} <= set(left)
    assert data["console"]["sd_free"] == 4 << 30 and data["console"]["quiet_ms_left"] == 1000
    assert "battery_pct" not in data["console"] and {"battery_pct", "charging"} <= set(data["not_read"])


def test_describe_names_the_encoder_core():
    from tests.link.test_frames import vector

    payload = bytearray(vector("status_ok_120"))
    assert _described(bytes(payload))["console"]["encoder"] == "encoder core 3"
    payload[119] = 1
    assert _described(bytes(payload))["console"]["encoder"] == "encoder core 1 (fallback)"
    payload[119] = 0xFF
    data = _described(bytes(payload))
    assert "encoder" not in data["console"] and "enc_core" in data["not_read"]


def test_describe_shows_carried_fields_and_hides_the_running_title():
    from tests.link.test_frames import vector

    data = _described(vector("status_ok_119"))
    assert data["not_reported_yet"] == []  # byte 104 is never filled; only the manifest reports it, once, under its own key (R2-S1, n1)
    assert "module_headroom" not in data["console"] and "module_headroom" not in data["not_read"]
    assert data["module_headroom"] == "not known"  # no manifest in this table: said once
    console = data["console"]
    assert (console["battery_pct"], console["charging"], console["cpu_mhz"], console["delete_setting"]) == (74, True, 804, "own")
    assert console["staged_sha4"] == "deadbeef"
    assert "running_title" not in console and "0004000000abcdef" not in repr(data).lower()  # privacy (nit r4 is open)


def test_describe_byte_104_anomaly_is_reported_and_headroom_stays_once_at_top_level():
    from tests.link.test_frames import vector
    from threeds_mcp.server.linktools import preflight_problems

    payload = bytearray(vector("status_ok_119"))
    payload[104:108] = (4096).to_bytes(4, "little")
    data = _described(bytes(payload))
    assert data["anomalies"] == ["module_headroom_out_of_range"]
    assert any(x.startswith("module_headroom_out_of_range") for x in preflight_problems(frames.decode_status(bytes(payload))))
    assert "module_headroom" not in data["console"] and "module_headroom" not in data["not_read"]
    assert data["module_headroom"] == "not known"  # the one top-level value


def test_describe_partial_status_names_the_missing_groups_and_the_anomalies():
    data = _described(status_payload(tail={"battery_pct": 50, "charging": 2}, length=74))
    assert "battery_charging" not in data["not_reported_yet"] and "sd_free" in data["not_reported_yet"] and "timers" in data["not_reported_yet"]
    assert data["anomalies"] == ["charging_out_of_range"]


def test_describe_says_low_memory_under_the_floor_and_not_at_it():
    """B2: STATUS byte 34 (free SYSTEM) under byte 46 (the floor) puts the words in n3ds_status; equal to the floor does not."""
    under = _described(status_payload(free_system=999, floor=1000))["console"]
    assert under["low_memory"] == "low memory (an applet may be open)"
    at = _described(status_payload(free_system=1000, floor=1000))["console"]
    assert "low_memory" not in at


def _status_with_build(number):
    from tests.link.test_frames import vector

    payload = bytearray(vector("status_ok_119"))
    payload[0:2] = number.to_bytes(2, "little")
    return frames.decode_status(bytes(payload))


def _manifest(folder, name, number, digest, **extra):
    import json

    body = {"sha256": digest * 64, "size": 1000, "size_cap": 2000, "build_number": number, **extra}
    (folder / name).write_text(json.dumps(body), encoding="utf-8")


def _debug_set_of(folder, number):
    table = RouteTable(lambda: det(), lambda: 0.0, build_dir=folder)
    table.refresh()
    table.note_status(_status_with_build(number))
    return table.describe()["debug_set"]


def test_debug_set_is_the_matched_manifests_set_or_release(tmp_path):
    _manifest(tmp_path, "MANIFEST-debug-h1c.json", 7, "a", debug_set="h1c", mode="debug")
    _manifest(tmp_path, "MANIFEST-debug-h1b.json", 8, "b", debug_set="h1b", mode="debug")
    _manifest(tmp_path, "MANIFEST-release.json", 9, "c", mode="release", debug_set="release")
    assert _debug_set_of(tmp_path, 7) == "h1c"
    assert _debug_set_of(tmp_path, 8) == "h1b"
    assert _debug_set_of(tmp_path, 9) == "release"


def test_debug_set_not_known_when_unmatched_or_ambiguous(tmp_path):
    _manifest(tmp_path, "MANIFEST-debug-h1c.json", 7, "a", debug_set="h1c", mode="debug")
    assert _debug_set_of(tmp_path, 3) == "not known"
    _manifest(tmp_path, "MANIFEST-debug-h1b.json", 7, "b", debug_set="h1b", mode="debug")  # same number, other build
    assert _debug_set_of(tmp_path, 7) == "not known"


def test_table_with_its_own_build_dir_ignores_the_default_build_folder(tmp_path, monkeypatch):
    """A manifest with the vector's build number (258) in the DEFAULT folder must not reach a table given another, empty folder."""
    from threeds_mcp.rosalina import install

    default = tmp_path / "default"
    own = tmp_path / "own"
    default.mkdir()
    own.mkdir()
    _manifest(default, "MANIFEST-release.json", 258, "e", mode="release", debug_set="release", headroom=12345)
    monkeypatch.setattr(install, "DEFAULT_BUILD_DIR", default)
    table = RouteTable(lambda: det(), lambda: 0.0, build_dir=own)
    table.refresh()
    table.note_status(_status_with_build(258))
    data = table.describe()
    assert data["module_headroom"] == "not known"
    assert data["debug_set"] == "not known"
