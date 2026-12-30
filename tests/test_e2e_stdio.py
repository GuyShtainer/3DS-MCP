"""PLAN 3.10, end to end: the real server process, the SDK's stdio client, the real guard, and loopback fakes of the
console (tests/fakes/e2e.py). The screen tools run in tests/test_e2e_screens.py over lane V's menu model."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import anyio
import pytest

from threeds_mcp.link import frames
from tests.fakes.e2e import EDGES, FLAGS, PROBE_FLAGS, calibration_toml, data_of, e2e_server, write_state
from tests.test_install_cia import TEST_TITLE, build_cia
from threeds_mcp.appprobe.request import encode_script
from threeds_mcp.config import state_dir
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet

pytestmark = pytest.mark.anyio

OWN = "sdmc:/3ds-mcp/testapp/e2e.txt"
# called end to end in tests/test_e2e_screens.py (lane V's menu model); n3ds_camera_frame is not registered (flag off)
SCREEN_TOOLS = {"n3ds_screenshot", "n3ds_template_save", "n3ds_wait_for", "n3ds_wait_for_change"}
LINK_TOOLS = {"n3ds_power_off", "n3ds_clock_set", "n3ds_reboot", "n3ds_app_front", "n3ds_module_update", "n3ds_preflight", "n3ds_keep_awake", "n3ds_quiet", "n3ds_net_release", "n3ds_wireless_off",
              "n3ds_screen", "n3ds_stream_start", "n3ds_stream_stop", "n3ds_watch", "n3ds_record",
              "n3ds_crash_list", "n3ds_find", "n3ds_crash_get", "n3ds_errf_check", "n3ds_tree_put", "n3ds_job_status", "n3ds_job_cancel", "n3ds_grant_folder", "n3ds_grant_revoke", "n3ds_grants",
              "n3ds_title_list", "n3ds_title_install", "n3ds_title_delete",
              "n3ds_3dsx_run", "n3ds_reset_to"}  # n3ds_reset_to is covered with fakes in tests/test_reset_to.py; n3ds_3dsx_run is covered end to end with fakes in tests/test_3dsx_run_tool.py; need a paired fork; n3ds_reboot is covered in tests/link/test_routing.py, n3ds_app_front in tests/link/test_app_front.py, n3ds_module_update in tests/link/test_module_update_tool.py, the four M9 tools in tests/link/test_extras.py, n3ds_wireless_off in tests/link/test_wireless_off.py, n3ds_clock_set in tests/link/test_clock_set.py, n3ds_power_off in tests/link/test_power_off.py
# the four recipe tools are called end to end over stdio in tests/test_recipe_tools_stdio.py (they need a recipe file and a manifest)
RECIPE_TOOLS = {"n3ds_recipe_check", "n3ds_recipe_start", "n3ds_recipe_next", "n3ds_recipe_end"}
EXPLORE_TOOLS = {"n3ds_explore", "n3ds_explore_emu"}  # in group all; end to end in tests/test_explore_e2e.py (it needs the fake app)
LOCAL_TOOLS = {"n3ds_job_status", "n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_release", "n3ds_cia_inspect", "n3ds_run_diff", "n3ds_stereo_depth", "n3ds_record_video", "n3ds_soak_summary", "n3ds_sitting_consent", "n3ds_show_picture", "n3ds_play_sound", "n3ds_sheet"}  # not gated: no transcript line
# n3ds_group is a CONSOLE tool (one fence record, groupslots.py), but this test only calls it with no group open: it refuses before the hook record
# is consumed, so it writes no line here. What a real group action records is checked in tests/test_mc3_slots.py (one fence record, step lines).
# n3ds_together likewise: one plan with no console is refused before the hook record; tests/test_together_stdio.py runs it for real
GROUP_TOOLS = {"n3ds_group", "n3ds_together"}


async def accept_testapp(rig, name: str = "testapp") -> None:
    async with anyio.create_task_group() as tg:
        tg.start_soon(rig.answer, "y")
        text = await rig.call("n3ds_manifest_accept", name=name)
    assert text.startswith("OK"), text


SAVE_PATH = "sdmc:/3ds-mcp/saveapp/a.sav"
SAVE_BYTES = bytes(range(256)) * 20  # 5120 bytes
SAVE_MANIFEST = f"""title = "SAVEAPP"
title_id = "000400000F3DE7AA"
process_name = "SAVEAPP"
saves = ["{SAVE_PATH}"]
optional_saves = ["sdmc:/3ds-mcp/saveapp/b.sav"]
save_copy_kib = 64
"""  # a made-up second app whose saves the stub card holds


def write_save_app() -> None:
    folder = state_dir() / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "saveapp.toml").write_text(SAVE_MANIFEST, encoding="utf-8")


PROBE_CALIBRATION = dict(flags=FLAGS + PROBE_FLAGS, extra_params="probe_frame_max_s = 120\n", halt_budget_s=1.0)  # a bottom frame needs 118 s; the 4 KiB ring read needs 0.55 s of halt


async def test_every_console_tool_once_over_stdio(isolated_env):
    write_state(calibration=calibration_toml(**PROBE_CALIBRATION))
    write_save_app()
    async with e2e_server(launch_link=True) as rig:
        rig.vfile.files[SAVE_PATH] = SAVE_BYTES
        rig.vfile.dirs.add("sdmc:/3ds-mcp/saveapp")
        status = await rig.call("n3ds_status")
        assert status.startswith("OK") and '"inert": false' in status, status
        assert (await rig.call("n3ds_now")).startswith("OK")
        assert (await rig.call("n3ds_stopwatch", action="start")).startswith("OK")
        await accept_testapp(rig)
        await accept_testapp(rig, "saveapp")
        started = await rig.call("n3ds_run_start", label="e2e")
        assert started.startswith("OK"), started
        folder = data_of(started)["folder"]
        # Phase 3: the test app's manifest has `probe`, so a boot-file read (n3ds_context, n3ds_read, n3ds_peek) waits for a
        # `hello` in the running pid. The first probe call is that hello; every probe tool is then called once.
        text = await rig.call("n3ds_probe_status", app="testapp")
        status_data = data_of(text)
        assert text.startswith("OK") and status_data["abi"] == "1.0" and "ready" in status_data["state"], text
        assert [cmd for cmd, _, _ in rig.probe.accepted] == [0], rig.probe.accepted  # no fit yet: the hello alone answers `status`
        text = await rig.call("n3ds_probe_counters", app="testapp", reset_max=True)
        assert text.startswith("OK") and data_of(text)["max_epoch_after_reset"] == 1, text
        text = await rig.call("n3ds_probe_log", app="testapp")
        assert text.startswith("OK") and data_of(text)["lines"], text
        text = await rig.call("n3ds_probe_frame", app="testapp", screen="bottom")
        assert text.startswith("OK") and '"width": 320' in text and Path(data_of(text)["png"]).read_bytes()[:4] == b"\x89PNG", text
        for what in ("status", "counters", "log"):
            text = await rig.call("n3ds_probe_mem", app="testapp", what=what)
            assert text.startswith("OK") and "from memory" in text, (what, text)
        assert "probe line two" in text
        text = await rig.call("n3ds_context", name="test_app")
        assert text.startswith("OK") and "g_frame" in text, text
        text = await rig.call("n3ds_ir_health")
        assert text.startswith("OK") and "X seen" in text, text
        for tool, args in (("n3ds_press", {"buttons": ["A"]}),
                           ("n3ds_sequence", {"steps": [{"buttons": ["B"], "ms": 100}, {"buttons": [], "ms": 50}]}),
                           ("n3ds_touch", {"x": 10, "y": 20}),
                           ("n3ds_swipe", {"x0": 10, "y0": 10, "x1": 100, "y1": 100, "ms": 200}),
                           ("n3ds_circle", {"dx": 0.5, "dy": 0.0, "ms": 100}),
                           ("n3ds_cstick", {"dx": 0.0, "dy": 0.5, "ms": 100})):  # fmt: skip
            text = await rig.call(tool, **args)
            assert text.startswith("OK"), (tool, text)
        text = await rig.call("n3ds_processes")
        assert text.startswith("OK") and "0MCPTEST" in text and "ftpd" in text, text
        text = await rig.call("n3ds_read", target="testapp", symbol="g_frame", length=4)
        assert text.startswith("OK") and "u32_le" in text, text
        text = await rig.call("n3ds_peek", app="testapp", names=["g_frame", "g_ms"])  # Phase 3 H2: typed reads by name (review M4)
        assert text.startswith("OK") and "g_frame" in text and "g_ms" in text, text
        text = await rig.call("n3ds_wait_value", app="testapp", name="g_frame", op="ge", value=0)  # AT3: met at the first read
        assert text.startswith("OK") and data_of(text)["polls"] == 1, text
        text = await rig.call("n3ds_hold", app="testapp", steps=[{"buttons": ["A"], "ms": 1000}])  # AT1b: the test app's manifest allows holds; the proof and its failure paths are in tests/test_hold_tool.py
        assert text.startswith("OK") and "proven" in text, text
        assert (await rig.call("n3ds_clock_refresh")).startswith("OK")
        text = await rig.call("n3ds_exists", path=EDGES)
        assert text.startswith("OK") and "true" in text, text
        text = await rig.call("n3ds_get", path=EDGES)
        assert text.startswith("OK"), text
        local = f"{folder}/upload.txt"
        with open(local, "wb") as handle:
            handle.write(b"hello from the e2e test\n")
        text = await rig.call("n3ds_put", local=local, path=OWN, route="stock")  # auto would now take the open FTP road before stock
        assert text.startswith("OK") and rig.vfile.files[OWN] == b"hello from the e2e test\n", text
        text = await rig.call("n3ds_ls", path="sdmc:/3ds-mcp/testapp/", route="ftp")  # the link is up here, so name the road: the wired FTP one
        assert text.startswith("OK") and "edges.csv" in text and '"route": "ftp"' in text, text
        text = await rig.call("n3ds_put", local=local, path="sdmc:/3ds-mcp/e2e-ftp.txt", route="ftp")
        assert text.startswith("OK") and '"route": "ftp"' in text and '"replaced": false' in text, text
        text = await rig.call("n3ds_hash", path="sdmc:/3ds-mcp/e2e-ftp.txt", route="ftp")  # FTP-F4: the put's bytes, hashed from the card over FTP
        assert text.startswith("OK") and '"route": "ftp"' in text and hashlib.sha256(b"hello from the e2e test\n").hexdigest() in text, text
        got = Path(local).parent / "e2e-got"
        text = await rig.call("n3ds_tree_get", path="sdmc:/3ds-mcp/e2e-ftp.txt", local=str(got))  # a copy job over FTP, waited out: it holds the bulk turn
        assert text.startswith("OK") and '"route": "ftp"' in text, text
        for _ in range(100):
            status = await rig.call("n3ds_job_status", job_id=data_of(text)["job_id"])
            if '"state": "done"' in status:
                break
            await anyio.sleep(0.05)
        assert (got / "e2e-ftp.txt").read_bytes() == b"hello from the e2e test\n", status
        text = await rig.call("n3ds_mkdir", path="sdmc:/3ds-mcp/e2e-dir", route="ftp")
        assert text.startswith("OK") and '"route": "ftp"' in text and "/3ds-mcp/e2e-dir" in rig.ftpd.dirs, text
        text = await rig.call("n3ds_rename", source="sdmc:/3ds-mcp/e2e-ftp.txt", target="sdmc:/3ds-mcp/e2e-dir/moved.txt", route="ftp")
        assert text.startswith("OK") and '"route": "ftp"' in text, text
        assert rig.ftpd.files["/3ds-mcp/e2e-dir/moved.txt"] == b"hello from the e2e test\n" and "/3ds-mcp/e2e-ftp.txt" not in rig.ftpd.files
        text = await rig.call("n3ds_rm", path="sdmc:/3ds-mcp/e2e-dir", recursive=True, route="ftp")  # FTP-F4: the put's file and its folder, gone over FTP
        assert text.startswith("OK") and '"route": "ftp"' in text and "/3ds-mcp/e2e-dir/moved.txt" not in rig.ftpd.files, text
        text = await rig.call("n3ds_rm", path=OWN, route="stock")  # auto takes the open FTP road before stock, like the put above
        assert text.startswith("OK") and OWN not in rig.vfile.files, text
        text = await rig.call("n3ds_kill", target="testapp")  # LF-CLOSE: nothing is sent; the app is still listed
        assert text.startswith("REFUSED") and "close it from HOME" in text, text
        assert rig.link is not None and frames.T_APP_CLOSE not in rig.link.frames_seen, "a close frame was sent"
        assert rig.link.close_refusals == 0 and not rig.link.home_front
        rig.stub.processes[:] = [p for p in rig.stub.processes if p.name != "0MCPTEST"]  # stands in for the hand close (the line the fake's close handler runs)
        text = await rig.call("n3ds_kill", target="testapp")
        assert text.startswith("OK") and "not running" in text, text
        text = await rig.call("n3ds_save_copy", app="testapp")  # the app is gone after the kill (the test app has no saves)
        assert text.startswith("OK") and "0 of 0" in text, text
        text = await rig.call("n3ds_save_copy", app="saveapp")  # a real save through the wired tool, facade and gate
        copied = data_of(text)
        assert text.startswith("OK") and "1 of 2" in text and copied["total_bytes"] == len(SAVE_BYTES), text
        by_path = {row["path"]: row for row in copied["files"]}
        assert by_path[SAVE_PATH]["status"] == "copied" and by_path[SAVE_PATH]["sha1"]
        assert by_path["sdmc:/3ds-mcp/saveapp/b.sav"]["status"] == "missing_optional"
        assert next(Path(copied["folder"]).glob("00-a.sav")).read_bytes() == SAVE_BYTES
        cia = f"{folder}/synthetic.cia"
        with open(cia, "wb") as handle:
            handle.write(build_cia(save_size=0x20000))
        text = await rig.call("n3ds_cia_inspect", path=cia)
        facts = data_of(text)
        assert text.startswith("OK") and facts["title_id"] == f"{TEST_TITLE:016X}" and facts["save_size"] == 0x20000, text
        text = await rig.call("n3ds_launch")
        assert text.startswith("OK"), text
        for tool in ("n3ds_catch_log", "n3ds_catch_end"):  # K1: no catch lives (the launch above is not caught), so each says so
            text = await rig.call(tool)
            assert text.startswith("REFUSED not_caught"), (tool, text)
        text = await rig.call("n3ds_restart", app="testapp")  # AT4: the app was just launched and is listed, so a restart never closes it
        assert text.startswith("REFUSED close_from_home"), text
        text = await rig.call("n3ds_hang_check", seconds=2)  # K3: no catch lives either
        assert text.startswith("REFUSED hang_not_caught"), text
        for tool, args in (("n3ds_regs", {}), ("n3ds_threads", {}), ("n3ds_backtrace", {}), ("n3ds_memmap", {}), ("n3ds_var", {"name": "g_frame"}),
                      ("n3ds_wait_for_global", {"symbol": "g_frame", "value": 1})):
            text = await rig.call(tool, **args)  # K6: the read tools refuse the same way with no catch
            assert text.startswith("REFUSED not_caught"), (tool, text)
        text = await rig.call("n3ds_catch_attach", app="testapp", start=[])  # an empty start list is refused before any packet
        assert text.startswith("REFUSED bad_argument"), text
        text = await rig.call("n3ds_home")
        assert text.startswith("OK"), text
        text = await rig.call("n3ds_home_and_back", app="testapp", away_s=1)  # AT4: the e2e app's frame counter stands still, so nothing is pressed
        assert text.startswith("REFUSED app_not_running") or text.startswith("OK") or text.startswith("FAILED"), text
        script = Path(folder) / "e2e.scr"  # K9b: the e2e app reports ABI 1.0, so each of the five is REFUSED probe_abi with no request byte
        script.write_bytes(encode_script([(0, 0, 0, 0, 0)] * 3))
        for tool, args in (("n3ds_probe_override", {"app": "testapp", "values": {"volume": 9}}),
                           ("n3ds_probe_override_clear", {"app": "testapp"}),
                           ("n3ds_probe_script", {"app": "testapp", "file": str(script)}),
                           ("n3ds_probe_record", {"app": "testapp", "frames": 30}),
                           ("n3ds_probe_ring", {"app": "testapp", "kind": "frames", "last": 10})):  # fmt: skip
            text = await rig.call(tool, **args)
            assert text.startswith("REFUSED probe_abi") and "nothing was sent" in text, (tool, text)
        text = await rig.call("n3ds_probe_record_get", app="testapp", file="rec-00000001-00000001.bin")  # SDL-A5: another session's name is refused before any packet
        assert text.startswith("REFUSED path_policy") and "another server session" in text and "ask log" in text, text
        text = await rig.call("n3ds_probe_hush", app="testapp", seconds=1)  # last of the probe tools: it closes the app to us
        assert text.startswith("OK") and data_of(text)["seconds"] == 1, text
        for tool, args in (("n3ds_probe_status", {"app": "testapp"}), ("n3ds_peek", {"app": "testapp", "names": ["g_frame"]}),
                      ("n3ds_wait_value", {"app": "testapp", "name": "g_frame"})):
            text = await rig.call(tool, **args)  # the server's own window refuses, before any packet
            assert text.startswith("REFUSED probe_hushed"), (tool, text)
        text = await rig.call("n3ds_audio_capture", input="room")  # K14: refused before any ffmpeg start (no yes for this run)
        assert text.startswith("REFUSED room_mic_not_allowed"), text
        # Nothing starts, nothing latches. The server process reads this Mac's own rules file (no variable moves it), so the
        # reason depends on it: no usable rules; or, past them, a worktree or this rig's own guard window. No real keeper can
        # start: the socket is the rig's, and launchd.ELSEWHERE refuses while the test's folders are set.
        text = await rig.call("n3ds_unattended_switch", on=True)
        assert text.startswith(("FAILED: the policy file cannot be used", "FAILED: run it from the main checkout",
                                "FAILED: close the guard window first")) and data_of(text)["on"] is True, text
        # the SDK sends a print to sys.stdout on to stderr, so a `tee` of the switch's lines shows up there
        assert "the policy file cannot be used" not in rig.errlog.read_text(encoding="utf-8")
        text = await rig.call("n3ds_net_fixture", action="status")  # B5: no fixture was started, so this opens no socket
        assert text.startswith("OK"), text
        assert (await rig.call("n3ds_neutral")).startswith("OK")
        assert (await rig.call("n3ds_stop")).startswith("OK")
        text = await rig.call("n3ds_emu_vs_hw", recipe="smoke")  # K13-BIND bound it to the recipe tools: a name without <app>/ is refused before either run (mac_busy if another heavy job holds the Mac)
        assert text.startswith("REFUSED bad_argument: name a recipe as <app>/<name>") or text.startswith("REFUSED mac_busy"), text
        text = await rig.call("n3ds_run_end", verdict="UNPROVEN", note="e2e")
        assert text.startswith("OK"), text
        assert (await rig.call("n3ds_release")).startswith("OK")
        text = await rig.call("n3ds_run_diff", run_a="nosuch-a", run_b="nosuch-b")  # the float | None signature over stdio
        assert text.startswith("REFUSED bad_argument"), text
        text = await rig.call("n3ds_stereo_depth", left="nosuch-left.png", right="nosuch-right.png")  # K21: no file, so no work
        assert text.startswith("REFUSED stereo_pair_missing"), text
        text = await rig.call("n3ds_soak_summary", run="nosuch-run")  # K23: a LOCAL tool; no such run folder, so nothing is written
        assert text.startswith("REFUSED bad_argument"), text
        text = await rig.call("n3ds_sheet", app="nosuch")  # AT6: a LOCAL tool; no sheet file, so it refuses before reading any run
        assert text.startswith("REFUSED bad_argument"), text
        text = await rig.call("n3ds_group", action="verdict")  # MC-3: no group is open, so it refuses before any console is touched
        assert text.startswith("REFUSED console_required"), text
        text = await rig.call("n3ds_together", plans=[])  # MC lane 3: an empty plan list is refused before any console is touched
        assert text.startswith("REFUSED bad_argument"), text
        text = await rig.call("n3ds_sitting_consent", what="stimuli")  # K15: a LOCAL tool; no run is open, so it refuses before any guard confirm
        assert text.startswith("REFUSED bad_argument") and "n3ds_run_start" in text, text
        text = await rig.call("n3ds_show_picture", qr_text="hello")  # K15: no run is open, so no mark: refused before any player
        assert text.startswith("REFUSED bad_argument") and "second screen" in text, text
        text = await rig.call("n3ds_play_sound", tone_hz=440)  # K15: the same refusal, before any tone is written or played
        assert text.startswith("REFUSED bad_argument") and "second screen" in text, text
        text = await rig.call("n3ds_record_video", record="record-none")  # K24: no such record, so no ffmpeg
        assert text.startswith("REFUSED path_policy"), text
        for kit_call in (dict(tool="n3ds_kit_status"), dict(tool="n3ds_kit_save", title="0004000000ABCDEF", op="out"),
                         dict(tool="n3ds_kit_locale", title="0004000000ABCDEF", clear=True),
                         dict(tool="n3ds_plugin_run", local_3gx="x.3gx", app="x"), dict(tool="n3ds_mod_run", files={"a.bin": "a.bin"}, app="x")):  # K11: the same  # K10-3a: no kit client is wired yet (K10-2b)
            name = kit_call.pop("tool")
            text = await rig.call(name, **kit_call)
            assert text.startswith("REFUSED kit_absent"), text  # the rig grants 6 min (360 s), so n3ds_kit_save's 302 s is never lease_short
        listed = {tool.name for tool in (await rig.session.list_tools()).tools}
        await rig.ir.quiet(0.6)
        packets = rig.ir.snapshot()
    assert packets and packets[-1] == NEUTRAL_PACKET
    assert build_packet(["A"]) in packets
    missing = listed - set(rig.calls) - SCREEN_TOOLS - LINK_TOOLS - RECIPE_TOOLS - EXPLORE_TOOLS
    assert not missing, f"tools never called end to end: {sorted(missing)}"
    lines = [json.loads(line) for line in (Path(folder) / "transcript.jsonl").read_text().splitlines()]
    recorded = [line.get("tool") for line in lines if line.get("tool")]
    console_calls = [tool for tool in rig.calls if tool not in LOCAL_TOOLS | GROUP_TOOLS and not tool.startswith("n3ds_kit_") and tool not in ("n3ds_plugin_run", "n3ds_mod_run")]  # the kit calls come after the run ended
    # every gated call in order, from run_start on (the two manifest_accepts came before the run; run_end closes it)
    assert recorded == console_calls[2:-1], recorded


def runs_of(packets: list[bytes]) -> list[bytes]:
    """One entry per press: each run of equal non-neutral packets, in order (neutral packets separate presses)."""
    out: list[bytes] = []
    previous = None
    for packet in packets:
        if packet != previous and packet != NEUTRAL_PACKET:
            out.append(packet)
        previous = packet
    return out


async def test_two_concurrent_calls_never_interleave_packets(isolated_env):
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)
        await rig.settle_menu()
        mark = rig.ir.mark()
        replies: list[str] = []

        async def press(button: str) -> None:
            steps = [{"buttons": [button], "ms": 120}, {"buttons": [], "ms": 100}] * 4
            replies.append(await rig.call("n3ds_sequence", steps=steps))

        async with anyio.create_task_group() as tg:
            tg.start_soon(press, "A")
            tg.start_soon(press, "B")
        await rig.ir.quiet(0.6)
        order = runs_of(rig.ir.since(mark))
    assert all(text.startswith("OK") for text in replies), replies
    a, b = build_packet(["A"]), build_packet(["B"])
    first = order[0]
    second = b if first == a else a
    assert order == [first] * 4 + [second] * 4, "the two scripts interleaved"


async def test_cancellation_over_the_protocol_stops_the_script_and_ends_neutral(isolated_env):
    """The SDK client abandons the call (``notifications/cancelled``); the server aborts the guard's play."""
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)
        await rig.settle_menu()
        await rig.ir.quiet(0.3)
        mark = rig.ir.mark()
        steps = [{"buttons": ["A"], "ms": 120}, {"buttons": [], "ms": 100}] * 40  # 8.8 s
        with anyio.move_on_after(0.8) as scope:
            await rig.call("n3ds_sequence", steps=steps)
        cancelled_at = time.monotonic()
        assert scope.cancelled_caught, "the call finished before the cancel"
        await rig.ir.quiet(0.6)
        timed = rig.ir.timed_since(mark)
        status = await rig.call("n3ds_status")
        after = await rig.call("n3ds_press", buttons=["B"])
    packets = [packet for _, packet in timed]
    a = build_packet(["A"])
    assert 0 < packets.count(a) < 40 * 8 // 4, f"{packets.count(a)} A packets: the script was not cut short"
    assert packets[-1] == NEUTRAL_PACKET
    last_a = max(t for t, packet in timed if packet == a)
    first_neutral = min(t for t, packet in timed if t > last_a and packet == NEUTRAL_PACKET)
    assert first_neutral - cancelled_at < 0.5, f"neutral {first_neutral - cancelled_at:.3f} s after the cancel"
    assert "LATCH" not in status.split("\n", 1)[0], status  # no lock on cancel (mcp-307): an acknowledged abort is not a latch
    assert after.startswith("OK"), after  # the server keeps working after a cancel


async def test_both_combos_are_refused_before_any_packet(isolated_env):
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await rig.ir.quiet(0.3)
        mark = rig.ir.mark()
        texts = [
            await rig.call("n3ds_press", buttons=["L", "Y"]),  # the configured combo (console.toml)
            await rig.call("n3ds_press", buttons=["L", "DOWN", "SELECT"]),  # Rosalina's default combo
            await rig.call("n3ds_sequence", steps=[{"buttons": ["L", "Y", "A"], "ms": 100}]),
            await rig.call("n3ds_sequence", steps=[{"buttons": ["SELECT", "L", "DOWN"], "ms": 100}]),
        ]
        await rig.ir.quiet(0.3)
        sent = rig.ir.since(mark)
    for text in texts:
        assert text.startswith("REFUSED menu_combo"), text
    assert sent == [], "a refused combo sent packets"


async def test_a_lease_with_5_s_left_refuses_a_longer_script_before_any_packet(isolated_env):
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await rig.ir.quiet(0.3)
        rig.guard.engine._lease_until = rig.guard.engine._clock() + 5.0  # the lease ends in 5 s
        mark = rig.ir.mark()
        steps = [{"buttons": ["A"], "ms": 120}, {"buttons": [], "ms": 100}] * 30  # 6.6 s
        text = await rig.call("n3ds_sequence", steps=steps)
        await rig.ir.quiet(0.3)
        sent = rig.ir.since(mark)
    assert text.startswith("REFUSED") and "lease" in text, text
    assert sent == []


async def test_a_changed_calibration_keeps_the_server_inert_until_accepted(isolated_env):
    write_state(calibration=calibration_toml(), accept=False)
    async with e2e_server(bind=False) as rig:
        tools = {tool.name for tool in (await rig.session.list_tools()).tools}
        status = await rig.call("n3ds_status")
        text = await rig.call("n3ds_neutral")
    assert "n3ds_press" not in tools and "n3ds_read" not in tools, tools
    assert '"inert": true' in status and "accept-calibration" in status, status
    assert text.startswith("OK") or text.startswith("REFUSED"), text  # inert-safe tool: answers, never plays input


async def test_a_wifi_drop_owes_a_health_check_that_names_a_reboot(isolated_env):
    """Cross-cutting row: Wi-Fi drop -> health check, "reboot" text."""
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)
        assert (await rig.call("n3ds_context", name="test_app")).startswith("OK")
        await rig.stub.drop_connections()  # the link goes away (a reboot looks the same)
        await anyio.sleep(0.1)
        listed = await rig.call("n3ds_processes")
        refused = await rig.call("n3ds_press", buttons=["A"])
        status = await rig.call("n3ds_status")
        context = await rig.call("n3ds_context", name="test_app")
        health = await rig.call("n3ds_ir_health")
        after = await rig.call("n3ds_press", buttons=["A"])
    assert listed.startswith("OK"), listed  # the client reconnected
    assert refused.startswith("REFUSED health_due") and "reboot" in refused, refused
    assert '"link_losses": 1' in status, status
    assert context.startswith("OK") and health.startswith("OK"), (context, health)
    assert after.startswith("OK"), after


async def test_a_sleeping_console_leaves_the_run_unproven(isolated_env):
    """Cross-cutting row: the console stops answering mid-read -> UNKNOWN + latch, PASS refused, UNPROVEN taken,
    nothing more is sent and the last IR packet stays neutral."""
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)
        await rig.settle_menu()
        assert (await rig.call("n3ds_run_start", label="sleep")).startswith("OK")
        assert (await rig.call("n3ds_press", buttons=["A"])).startswith("OK")
        rig.stub.stall_m = True  # asleep: memory reads never answer
        read = await rig.call("n3ds_read", target="testapp", symbol="g_frame", length=4)
        await rig.ir.quiet(0.6)
        mark = rig.ir.mark()
        refused = await rig.call("n3ds_press", buttons=["A"])
        passed = await rig.call("n3ds_run_end", verdict="PASS")
        unproven = await rig.call("n3ds_run_end", verdict="UNPROVEN", note="console asleep")
        sent = rig.ir.since(mark)
        packets = rig.ir.snapshot()
    assert "UNKNOWN" in read and "LATCH SET" in read, read
    assert refused.startswith("REFUSED latch_set") or "latch" in refused.split("\n", 1)[0].lower(), refused
    assert passed.split("\n", 1)[0].count("REFUSED") == 1, passed
    assert "OK" in unproven.split("\n", 1)[0], unproven
    assert sent == [] and packets[-1] == NEUTRAL_PACKET


async def test_a_guard_killed_mid_play_gets_a_direct_neutral_and_a_pending_latch(isolated_env):
    """Lane I's row end to end: the guard dies during a play; the server sends neutral itself and leaves
    ``latch-pending`` for the next guard."""
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        await accept_testapp(rig)
        await rig.settle_menu()
        await rig.ir.quiet(0.3)
        steps = [{"buttons": ["A"], "ms": 120}, {"buttons": [], "ms": 100}] * 20

        killed: list[float] = []

        async def kill_guard() -> None:
            await anyio.sleep(0.6)
            rig.kill_guard()
            killed.append(time.monotonic())

        async with anyio.create_task_group() as tg:
            tg.start_soon(kill_guard)
            text = await rig.call("n3ds_sequence", steps=steps)
        await rig.ir.quiet(0.4)
        timed = rig.ir.timed_since(0)
    assert "UNKNOWN" in text and "guard" in text, text
    after_kill = [packet for t, packet in timed if t > killed[0]]
    assert after_kill and set(after_kill) == {NEUTRAL_PACKET}, "the server's own neutral did not arrive"
    assert any(path.name.startswith("latch") for path in state_dir().iterdir()), sorted(p.name for p in state_dir().iterdir())


async def test_cia_inspect_over_stdio_on_a_synthetic_cia(isolated_env):
    """Wiring slice 1: the tool is listed, local (no gate, no run needed) and reports the CIA's facts and its refusals."""
    write_state(calibration=calibration_toml())
    async with e2e_server() as rig:
        listed = {tool.name for tool in (await rig.session.list_tools()).tools}
        assert {"n3ds_cia_inspect", "n3ds_save_copy"} <= listed
        good = isolated_env / "good.cia"
        good.write_bytes(build_cia(save_size=0x20000))
        text = await rig.call("n3ds_cia_inspect", path=str(good))
        facts = data_of(text)
        assert text.startswith("OK") and facts["title_id"] == f"{TEST_TITLE:016X}" and facts["save_size"] == 0x20000, text
        assert facts["cia_size"] == good.stat().st_size and facts["nocrypto"] is True
        await accept_testapp(rig)
        other = isolated_env / "other.cia"
        other.write_bytes(build_cia(0x000400000F3DE701))
        text = await rig.call("n3ds_cia_inspect", path=str(other), app="testapp")
        assert text.startswith("REFUSED title_mismatch"), text
        text = await rig.call("n3ds_cia_inspect", path=str(good), app="testapp")
        assert text.startswith("OK"), text
        bad = isolated_env / "bad.cia"
        bad.write_bytes(b"not a cia" * 10)
        assert (await rig.call("n3ds_cia_inspect", path=str(bad))).startswith("REFUSED cia_invalid")
        enc = isolated_env / "enc.cia"
        enc.write_bytes(build_cia(encrypted=True))
        assert (await rig.call("n3ds_cia_inspect", path=str(enc))).startswith("REFUSED cia_encrypted")
        # a local tool sends nothing to the console: no input packet, no latch
        assert not rig.ir.snapshot()
        assert '"set": false' in await rig.call("n3ds_status")


async def test_the_close_switch_on_makes_the_direct_kill_close_the_app_over_stdio(isolated_env):
    """CLOSE-SWITCH part B end to end: ``app_close = true`` in console.toml, the module with its switch on (the fake): the client's own
    ``n3ds_kill`` presses HOME, closes, and proves the app gone from a fresh process list; the HOME-card fault is named in the reply."""
    from threeds_mcp.config import console_toml_path  # noqa: PLC0415
    from threeds_mcp.server.results import CLOSED_CARD_TEXT  # noqa: PLC0415

    write_state(calibration=calibration_toml())
    with console_toml_path().open("a", encoding="utf-8") as handle:
        handle.write("\napp_close = true\n")
    async with e2e_server(launch_link=True) as rig:
        await accept_testapp(rig)
        rig.stub.processes[:] = [p for p in rig.stub.processes if p.name != "0MCPTEST"]  # not running yet: the launch below starts it
        text = await rig.call("n3ds_launch")
        assert text.startswith("OK"), text
        assert (await rig.call("n3ds_context", name="test_app")).startswith("OK")  # answers the guard question: a HOME press is allowed
        text = await rig.call("n3ds_kill", target="testapp")
        assert text.startswith("OK") and CLOSED_CARD_TEXT in text, text
        assert rig.link is not None and rig.link.frames_seen.count(frames.T_APP_CLOSE) == 2, rig.link.frames_seen
        assert rig.link.close_refusals == 1 and rig.link.home_front
        assert not any(p.name == "0MCPTEST" for p in rig.stub.processes)
