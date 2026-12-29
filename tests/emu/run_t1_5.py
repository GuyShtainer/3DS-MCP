"""T1.5 of EMU-PLAN (item 362): the whole chain, gate G1 (a) to (d), with one real emulator, in one boot.

    .venv/bin/python -m pytest tests/emu/run_t1_5.py -s

Not collected by name, because it needs the emulator's clone, the test app and the saved state "booted" (git-ignored,
in the main checkout). It starts one headless copy through the desk, opens no window, and leaves the pictures and
``results.json`` in ``rosalina-mcp/out/emu/runs/t15/`` of the main checkout. Nothing here is a hardware result.
A run that the desk's memory rule ended, or that lacked the memory to start, is skipped as "not run".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from threeds_mcp.ir import neutral_packet
from threeds_mcp.script import Step
from tools.emu import desk, layout

OUT = desk.EMU_OUT / "runs" / "t15"
DESK = Path(desk.__file__)
FONT_ELF = desk.EMU_OUT / "testapp-3dsmcp" / "0MCPTEST.elf"
RUN_S = 62  # the speed and work rows are taken over at least 60 s of emulation
PRESSES = 20
DIGITS = ("#### ## ## ####", " # ##  #  # ###", "###  #####  ###", "###  ####  ####", "# ## ####  #  #",
          "####  ###  ####", "####  #### ####", "###  #  #  #  #", "#### ##### ####", "#### ####  ####")  # fmt: skip


def say(*command: str, ok: bool = True) -> dict:
    """One desk command; its answer."""
    done = subprocess.run([sys.executable, str(DESK), *command], capture_output=True, text=True, timeout=400)
    answer = json.loads(done.stdout.strip().splitlines()[-1])
    assert answer["emulated"] == "EMULATED"
    assert not ok or answer["ok"], answer
    return answer


def free_now() -> int:
    text = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, check=True).stdout
    return desk.free_bytes(text)[0]


def not_run_if_memory(run_dir: Path) -> None:
    """Skip when the desk's memory rule ended the emulator: whatever else failed then says nothing."""
    log = run_dir / "desk.log"
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if log.is_file() else []:
        if line.split(" ", 1)[-1].startswith("ended bridge-") and desk.MEMORY_RULE in line:
            pytest.skip(f"not run: {line}")


# -- reading the app's own text off a picture ------------------------------------------


def png_grey(path: Path) -> list[bytes]:
    """The rows of an 8-bit RGB or RGBA PNG, one brightness byte per pixel."""
    data = path.read_bytes()
    width, height, depth, colour = struct.unpack(">IIBB", data[16:26])
    assert depth == 8 and colour in (2, 6) and data[28] == 0, f"{path.name}: not a plain 8-bit colour PNG"
    step = 3 if colour == 2 else 4
    body, at = b"", 8
    while at < len(data):
        length, kind = struct.unpack(">I4s", data[at : at + 8])
        if kind == b"IDAT":
            body += data[at + 8 : at + 8 + length]
        at += 12 + length
    raw, stride = zlib.decompress(body), width * step
    rows, last = [], bytearray(stride)
    for y in range(height):
        mode, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1 : (y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - step] if i >= step else 0
            b, c = last[i], last[i - step] if i >= step else 0
            if mode == 4:
                p = a + b - c
                best = min((abs(p - a), 0, a), (abs(p - b), 1, b), (abs(p - c), 2, c))[2]
            else:
                best = (0, a, b, (a + b) // 2)[mode]
            line[i] = (line[i] + best) & 0xFF
        last = line
        rows.append(bytes(max(line[x], line[x + 1], line[x + 2]) for x in range(0, stride, step)))
    return rows


def console_font() -> list[int]:
    """The 256 glyphs of libctru's console font, each as 64 bits, read out of the test app's ELF."""
    elf = FONT_ELF.read_bytes()
    phoff, shoff = struct.unpack_from("<II", elf, 28)
    phnum, shentsize, shnum = struct.unpack_from("<HHH", elf, 44)
    sections = [struct.unpack_from("<IIIIIIIIII", elf, shoff + n * shentsize) for n in range(shnum)]
    table = next(s for s in sections if s[1] == 2)  # the symbol table
    names = elf[sections[table[6]][4] :]
    for at in range(table[4], table[4] + table[5], 16):
        name, address = struct.unpack_from("<II", elf, at)
        if names[name : names.index(b"\0", name)] == b"default_font_bin":
            break
    for n in range(phnum):
        kind, offset, start, _, size = struct.unpack_from("<IIIII", elf, phoff + n * 32)
        if kind == 1 and start <= address < start + size:
            glyphs = elf[offset + address - start :][: 256 * 8]
            return [int.from_bytes(glyphs[g * 8 : g * 8 + 8], "big") for g in range(256)]
    raise ValueError("no console font in the ELF")


def read_text(rows: list[bytes], font: list[int]) -> list[str]:
    """The picture's 8x8 cells as text, each the closest printable glyph."""
    lines = []
    for top in range(0, len(rows) - 7, 8):
        line = ""
        for left in range(0, len(rows[0]) - 7, 8):
            cell = 0
            for row in rows[top : top + 8]:
                for value in row[left : left + 8]:
                    cell = cell << 1 | (value > 100)
            line += chr(min(range(32, 127), key=lambda g: (font[g] ^ cell).bit_count()))
        lines.append(line)
    return lines


def picture_bytes(path: Path) -> bytes:
    """The window's picture as it is now; empty while there is none (a stream that is restarting)."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def app_frame(state_dir: Path, work: Path, font: list[int]) -> int:
    """The app's own frame counter, read from the top picture the window is drawing."""
    png, jpg = work / "top.png", work / "top.jpg"
    deadline = time.monotonic() + 15
    while not (data := picture_bytes(state_dir / "consoles" / "e1" / "live" / "top.jpg")):
        assert time.monotonic() < deadline, "the window has no top picture"
        time.sleep(0.05)
    jpg.write_bytes(data)
    subprocess.run(["/usr/bin/sips", "-s", "format", "png", str(jpg), "--out", str(png)], check=True, capture_output=True)
    stored = png_grey(png)  # as the console's framebuffer lies: 240 wide, the screen turned a quarter clockwise
    lines = read_text([bytes(row[239 - y] for row in stored) for y in range(240)], font)[2:7]
    number = ""
    for digit in range(10):
        shape = "".join(line[digit * 4 : digit * 4 + 3] for line in lines)
        number += str(DIGITS.index("".join("#" if c == "#" else " " for c in shape)))
    return int(number)


def counters(pictures: list[str], font: list[int]) -> tuple[int, int]:
    """X's presses and releases, from the bottom screen of an MCP screenshot."""
    bottom = next(p for p in pictures if struct.unpack(">I", Path(p).read_bytes()[16:20])[0] == 320)
    text = "\n".join(read_text(png_grey(Path(bottom)), font))
    found = re.search(r"(?<![A-Z])X\s+(\d+)/(\d+)", text)
    assert found, text
    return int(found[1]), int(found[2])


# -- the delays ------------------------------------------------------------------------


def shown_bottom(shared: Path) -> bytes:
    with shared.open("rb") as handle:
        handle.seek(layout.OFF_SEQ)
        start = layout.OFF_BUF1 if struct.unpack("<I", handle.read(4))[0] & 1 else layout.OFF_BUF0
        handle.seek(start + layout.BUF_BOTTOM)
        return handle.read(layout.BOTTOM_W * layout.H * layout.BPP)


def delays(port: int, shared: Path, live: Path) -> tuple[list[float], list[float]]:
    """Press and release X by datagram; milliseconds until the shared file's and the window's picture change."""
    packets = (Step(("X",)).packet(), neutral_packet())
    in_file, in_window = [], []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for number in range(PRESSES * 2):
            time.sleep(1.2 + (number % 7) * 0.013)  # the window's picture settles; no fixed phase
            before, shown = shown_bottom(shared), picture_bytes(live)
            began = time.perf_counter()
            sock.sendto(packets[number % 2], ("127.0.0.1", port))
            file_ms = window_ms = None
            while file_ms is None or window_ms is None:
                now = (time.perf_counter() - began) * 1000
                assert now < 5000, f"a press changed no picture within 5 s (shared file: {file_ms} ms)"
                if file_ms is None and shown_bottom(shared) != before:
                    file_ms = now
                if window_ms is None and picture_bytes(live) not in (shown, b""):
                    window_ms = now
                time.sleep(0.001)
            in_file.append(file_ms)
            in_window.append(window_ms)
    return in_file, in_window


def spread(values: list[float]) -> dict[str, float]:
    return {"min": round(min(values), 1), "median": round(statistics.median(values), 1), "max": round(max(values), 1)}


# -- the run -----------------------------------------------------------------------------


def test_t1_5_the_whole_chain(tmp_path, monkeypatch):
    from threeds_mcp import config
    from threeds_mcp.link.client import LinkClient

    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    font = console_font()
    results: dict = {"emulated": "EMULATED", "load_before": round(os.getloadavg()[0], 1)}

    def note(**fields) -> None:
        results.update(fields)
        (OUT / "results.json").write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
        print(json.dumps(fields))

    # The memory rule of section 2, looked at before anything starts (the desk applies it again itself).
    free_before = free_now()
    if desk.memory_shortfall(1, free_before):
        pytest.skip(f"not run: only {free_before / desk.BYTES_PER_GB:.1f} GB free")
    note(free_gb_before=round(free_before / desk.BYTES_PER_GB, 2))

    began = time.monotonic()
    started = say("start", ok=False)
    if "not enough free memory" in started.get("error", ""):
        pytest.skip(f"not run: {started['error']}")
    assert started["ok"], started
    ready = time.monotonic()
    run_dir = Path(started["run_dir"])
    try:
        run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        assert run["desk"]["memory_rule"] is True
        ports = run["consoles"]["e1"]["ports"]
        shared, state_dir = run_dir / "work" / "e1.screen", run_dir / "state"
        note(start_s=round(ready - began, 1), notes=started["notes"])

        # (d) The direct STATUS call returns the configured title.
        monkeypatch.setenv("THREEDS_MCP_CONFIG_DIR", str(run_dir / "config"))
        monkeypatch.setenv("THREEDS_MCP_ALLOW_LOOPBACK", "1")
        key = config.read_rosalina_key("e1")
        with LinkClient("127.0.0.1", ports["THREEDS_MCP_LINK_PORT"], key) as client:
            title = client.status_info().running_title
        assert title == int(desk.DEFAULT_TITLE, 16), f"G1d: {title}"
        note(g1d_title=f"{title:016X}")

        # (b) Two window snapshots carry "live", and the app's counter is higher in the second.
        first = say("snapshot", str(OUT / "live-before.png"))
        frame_before = app_frame(state_dir, tmp_path, font)

        # (c) One desk press raises the app's X counter by exactly one.
        both = '{"which": "both", "inline_all": true}'
        shot = say("call", "e1", "n3ds_screenshot", both)
        was = counters(shot["pictures"], font)
        pressed = say("press", "e1", "X")
        time.sleep(1.5)
        after = say("call", "e1", "n3ds_screenshot", both)
        now = counters(after["pictures"], font)
        for name, answer in (("mcp-before", shot), ("mcp-after", after)):
            for number, picture in enumerate(answer["pictures"]):
                shutil.copy2(picture, OUT / f"{name}-{number}.png")
        second = say("snapshot", str(OUT / "live-after.png"))
        frame_after = app_frame(state_dir, tmp_path, font)

        assert first["lines"] == second["lines"] == ["e1: live"], (first["lines"], second["lines"])
        assert frame_after > frame_before, f"G1b: {frame_before} then {frame_after}"
        note(g1b_lines=[first["lines"], second["lines"]], g1b_app_frames=[frame_before, frame_after])
        assert now == (was[0] + 1, was[1] + 1), f"G1c: X press/release was {was}, is {now}: {pressed['text']}"
        note(g1c_x_before=was, g1c_x_after=now, g1c_confirms=pressed["confirms"])

        # (a) The delays, then speed and work over the whole session of at least 60 s.
        live = state_dir / "consoles" / "e1" / "live" / "bottom.jpg"
        in_file, in_window = delays(ports["THREEDS_MCP_IR_PORT"], shared, live)
        note(press_to_shared_file_ms=spread(in_file), press_to_window_picture_ms=spread(in_window))
        time.sleep(max(0.0, RUN_S - (time.monotonic() - ready)))
        free_during = free_now()
        note(free_gb_during=round(free_during / desk.BYTES_PER_GB, 2),
             drop_gb=round((free_before - free_during) / desk.BYTES_PER_GB, 2),
             load_during=round(os.getloadavg()[0], 1), desk_notes=say("status")["notes"])  # fmt: skip
    except Exception:
        not_run_if_memory(run_dir)
        raise
    finally:
        say("stop", ok=False)
        for name in ("record.jsonl", "bridge-e1.log", "desk.log", "server.log", "fake-e1.log", "feed-e1.log"):
            if (run_dir / name).is_file():
                shutil.copy2(run_dir / name, OUT / name)

    not_run_if_memory(run_dir)  # the desk's own word comes first: a copy it ended explains what follows
    assert results["desk_notes"] == [], results["desk_notes"]
    closing = [line for line in (run_dir / "bridge-e1.log").read_text(encoding="utf-8").splitlines()
               if line.startswith('{"ticks"')]  # fmt: skip
    assert closing, "the bridge printed no closing numbers"
    speed = json.loads(closing[-1])
    note(bridge=speed)
    work, fps, delay = speed["work_ms_p95"], speed["fps"], results["press_to_shared_file_ms"]["median"]
    note(g1a={"work": "Go" if work < 10 else "Rethink" if work <= 16 else "Stop",
              "speed": "Go" if fps >= 59 else "Rethink" if fps >= 50 else "Stop",
              "delay": "Go" if delay <= 70 else "Rethink" if delay <= 150 else "Stop"})  # fmt: skip
    assert "Stop" not in results["g1a"].values(), results["g1a"]
