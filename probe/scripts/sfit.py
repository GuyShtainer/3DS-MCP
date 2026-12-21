"""S-FIT runner: rows A, B, C and the soak D of FIT-PLAN section 4 (item mcp-337), and the three judges.

One row per run, one file per run in the run folder: ``sfit_<row>_<label>.json`` (``--try N`` writes ``..._try<N>.json``; a file is
never overwritten, the next free try number is used).  Each file carries ``pass`` (True, False or None when only a judge can say) and the
exact pass line, plus the installed build number from HELLO and the image's sha256 from the label's manifest.  ``stop`` at any prompt
ends the row.  The image swap is the Mac's install step, not this script's: the script refuses a label whose sha256 or build number
differs from the one it recorded earlier in the run folder, refuses a row when HELLO's build number is not the label's manifest
(the FIT images carry their own build number), refuses a label change with no link restart in between (STATUS ``boot_count`` moves on every link start: an install's reboot does
one, so does an MCP page off/on; it is a cheap guard, the build number and the SELFTEST 6 check below are the real image guards),
checks capability bit 15 of a release label against the manifest's ``MCP_LAUNCH`` switch, and sends one SELFTEST 6 at each row start:
a manifest without ``MCP_SELFTEST_TIMING`` (a release image) must answer UNSUPPORTED, one with it (a debug h1b image) must answer.

  A <label> [try]       copy, convert, hash from raw SELFTEST 9 bursts (sized from a raw shot, at most 64 frames and 8 MB; a burst has no encode phase: ``bsend_capture`` stores 0);
                        encode from JPEG (fmt 1) and lossless (fmt 2) SHOTs, each followed by one SELFTEST 6 read
  B <label>             one still screen, JPEG and lossless, both screens: SHA-256 of the decoded pixels and of the received payload bytes,
                        with a raw shot per screen before and after (a screen that moved is INCONCLUSIVE)
  C <label> [try]       screenshot round trip N=50 (still screen) and a 30 s stream at max_fps 0 (test app in front: it moves), counted by
                        frame kind; only real frames are judged
  D <label>             10 min linked and idle (STATUS every 10 s), then two link restarts with capability bit 15 checked after each
  A-judge BASE FIT [BASE2]   B-judge BASE FIT   C-judge BASE FIT [BASE2]
                        BASE and FIT are image labels (the runs are picked by time from this run folder: BASE before FIT, BASE again
                        after it), or give the run-file stems (e.g. sfit_a_h1b-prefit_try1) to choose the runs yourself

Usage: ``sh probe/scripts/sfit.sh A h1b-fit1``.  The link key comes from the server's config folder; this script never prints it.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from probe import runenv
from threeds_mcp.link import client as link_client
from threeds_mcp.link import frames, timing
from threeds_mcp.link import stream as stream_mod

ROOT = Path(__file__).resolve().parents[2]
ROWS = ("A", "B", "C", "D")
JUDGES = ("A-judge", "B-judge", "C-judge")
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
REGISTRY = "sfit_labels.json"
B_FALLBACK = "_b_fallback"                         # the registry key of the first B run that needed another still screen (NN3)
FALLBACK_NOTE = (" An earlier B run of this sitting needed another still screen instead: put up that same screen, not Settings' "
                 "first page (otherwise B-judge cannot compare the images).")
LAST_RUN = "_last"                                 # the registry key of the last run (never a label: labels start with a letter or digit)
SCREENS = {"top": 0, "bottom": 1}                  # the numbering of the image headers and of the burst argument
SCREEN_BITS = {"top": frames.SCREEN_TOP, "bottom": frames.SCREEN_BOTTOM}
ARENA_BYTES = 0x800000                             # BURST_MAX_BYTES (cmd.h:76): the core refuses a burst over it (TOO_BIG)
BURST_FRAMES_MAX = 64
BURST_SAMPLES = 128                                # untorn entries wanted per screen
MAX_BURSTS = 10                                    # a cap on the bursts per screen (torn entries and a halved count need more)
REFUSED_BURST = ("TOO_BIG", "LOW_MEMORY")
SHOTS_PER_FORMAT = 32
STREAM_MIN_REAL = 30                               # row C: real stream frames needed before the stream is judged
STILL_TRIES = 3                                    # row B: screens to try before the row ends INCONCLUSIVE
ROUND_TRIPS = 50
STREAM_S = 30.0
SOAK_MINUTES = 10.0
POLL_S = 10.0
RESTARTS = 2
RECONNECT_TRIES = 12
RECONNECT_STEP_S = 5.0
STREAM_SILENCE_S = 5.0
# Judge limits (FIT-PLAN section 4 row A): base runs agree within 1 % per phase; pass = FIT median <= base +1 %, p90 <= base +2 %.
BASE_AGREE = 0.01
RUN_SPAN = timedelta(hours=12)                     # S4: runs further apart than this are not one sitting
MIN_PLANNED = 0.9                                  # S2: a run with fewer samples than this share of its plan is not judged
STREAM_SPREAD_MAX = 0.05                           # S5: base runs further apart than this in frames/s or inter-frame p50: INCONCLUSIVE
STREAM_FLOOR = 0.02                                # S5: the least spread a limit allows (a stream metric beyond mean +-2 % fails at most)
MEDIAN_LIMIT = 0.01
P90_LIMIT = 0.02
# The phase that fails -> the ladder rung FIT-PLAN "Outcomes" names (encode -> VMJ, hash -> VMH or VMJH, convert/lossless/shot -> VMP).
RUNG = {"encode_jpeg": "VMJ", "hash": "VMH or VMJH", "encode_lossless": "VMP", "convert": "VMP", "copy": "VMP"}
BURST_PHASES = ("copy", "convert", "hash")
ENCODE_PHASES = {"encode_jpeg": 1, "encode_lossless": 2}   # phase name -> SHOT format


class StopRun(RuntimeError):
    """The row ends: the user typed stop, a refusal fired, or the console stopped answering."""


@dataclass
class Env:
    """Everything the runner touches outside itself; tests replace the pieces."""

    connect: Callable[[int], link_client.LinkClient]            # role -> a connection usable as a context manager
    ask: Callable[[str], str] = input
    say: Callable[[str], None] = print
    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    settings: dict = field(default_factory=dict)
    save: Callable[[], None] = field(default=lambda: None)   # main sets it: write the run file as it stands (a stop or a crash keeps the samples)


def shots_tool():
    """tools/rosalina_shots.py as a module (imported, not copied: its ``one_shot`` and ``fetch_record`` are the screenshot path)."""
    path = ROOT / "tools" / "rosalina_shots.py"
    spec = importlib.util.spec_from_file_location("rosalina_shots_tool", path)
    if spec is None or spec.loader is None:
        raise StopRun(f"cannot load {path.name}")
    module = sys.modules.get("rosalina_shots_tool")
    if module is None:
        module = importlib.util.module_from_spec(spec)
        sys.modules["rosalina_shots_tool"] = module
        spec.loader.exec_module(module)
    return module


# ---- statistics --------------------------------------------------------------------------------------------------------
def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile (0..100) of a non-empty list."""
    if not values:
        raise ValueError("no samples")
    ordered = sorted(values)
    pos = (len(ordered) - 1) * pct / 100.0
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def summary(values: list[float]) -> dict[str, float]:
    """Median and p90 of the samples (the numbers row A judges)."""
    return {"n": len(values), "median": percentile(values, 50), "p90": percentile(values, 90)}


# ---- run files, labels, images ----------------------------------------------------------------------------------------
def result_stem(folder: Path, row: str, label: str, try_n: int | None) -> str:
    """``sfit_<row>_<label>``, or ``..._try<N>``: the next free name, an existing file is never overwritten."""
    stem = f"sfit_{row.lower()}_{label}"
    if try_n is None:
        if not (folder / f"{stem}.json").exists():
            return stem
        try_n = 1
    while (folder / f"{stem}_try{try_n}.json").exists():
        try_n += 1
    return f"{stem}_try{try_n}"


def image_manifest(manifest_dir: Path | None, label: str) -> dict:
    """The label's manifest (``<manifest_dir>/<label>/MANIFEST-*.json``): sha256, build number and debug switches; a missing or
    incomplete one stops the row (no guess)."""
    if manifest_dir is None:
        raise StopRun("no --manifest-dir: the image's sha256 cannot be named, so the label cannot be checked")
    found = sorted((manifest_dir / label).glob("MANIFEST-*.json"))
    if len(found) != 1:
        raise StopRun(f"{len(found)} manifests for label {label} in {manifest_dir.name}; exactly one is needed"
                      + ("" if manifest_dir.is_dir() else f" (the sets folder {manifest_dir.name} is missing: set SFIT_SETS)"))
    data = json.loads(found[0].read_text())
    sha, build, switches = data.get("sha256"), data.get("build_number"), data.get("debug_switches", [])
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise StopRun(f"the manifest of {label} holds no sha256")
    if not isinstance(build, int) or isinstance(build, bool):
        raise StopRun(f"the manifest of {label} holds no build_number")
    return {"sha256": sha, "build": build, "switches": list(switches) if isinstance(switches, list) else []}


def check_image(folder: Path, label: str, image: dict, hello: link_client.HelloR | None, boot_count: int,
                answers_selftest: Callable[[], bool] | None = None) -> None:
    """Refuse a row on the wrong image (B2, NS1).  The console must say which image it runs: HELLO's build number equals the label's
    manifest (the FIT images carry their own build number); for a release label, capability bit 15 must match the manifest's
    ``MCP_LAUNCH`` switch; ``answers_selftest()`` (one SELFTEST 6) must be true exactly when the manifest has ``MCP_SELFTEST_TIMING``
    (the h1b and release images of one build number differ in nothing else the console reports); a label seen before keeps its sha256 and
    build number; a change of label needs a link restart in between (``boot_count`` differs from the last run's; it moves on every link
    start, so it is a cheap guard, not proof of an install: the build number and the SELFTEST 6 answer are)."""
    if hello is None:
        raise StopRun("the console sent no HELLO: the installed image cannot be checked")
    if hello.build != image["build"]:
        raise StopRun(f"the console runs build {hello.build}, label {label}'s manifest says build {image['build']}: "
                      "the wrong image is installed (or the console was not rebooted after the install)")
    if label.startswith("release"):
        launch, has = "MCP_LAUNCH" in image["switches"], bool(hello.caps & link_client.CAP_APP_LAUNCH)
        if launch != has:
            raise StopRun(f"label {label}: the manifest says MCP_LAUNCH {'on' if launch else 'off'}, the console reports capability "
                          f"bit 15 {'set' if has else 'clear'}: the wrong image is installed")
    if answers_selftest is not None:
        expected, answers = "MCP_SELFTEST_TIMING" in image["switches"], answers_selftest()
        if expected != answers:
            raise StopRun(f"label {label}: the manifest says SELFTEST 6 {'answers' if expected else 'is UNSUPPORTED'}, the console "
                          f"{'answers' if answers else 'says UNSUPPORTED'}: the wrong image is installed; the expected one is {label} "
                          f"(sha256 {image['sha256'][:12]}, build {image['build']})")
    path = folder / REGISTRY
    book = json.loads(path.read_text()) if path.exists() else {}
    known = book.get(label)
    if known is not None and (known["sha256"] != image["sha256"] or known["build"] != image["build"]):
        raise StopRun(f"label {label} was recorded with another image (sha256 {known['sha256'][:12]}, build {known['build']}); "
                      f"this one is sha256 {image['sha256'][:12]}, build {image['build']}: the labels are mixed")
    last = book.get(LAST_RUN)
    if last is not None and last["label"] != label and last["boot_count"] == boot_count:
        raise StopRun(f"label {label} follows {last['label']} but the console has not restarted its link since (boot count {boot_count}): "
                      "install the image and reboot before this row")
    book[label] = {"sha256": image["sha256"], "build": image["build"]}
    book[LAST_RUN] = {"label": label, "boot_count": boot_count}
    runenv.write_json(path, book)


def fallback_screen(folder: Path) -> str | None:
    """The stem of the B run that needed another still screen than Settings' first page, if any run of this sitting did (NN3)."""
    path = folder / REGISTRY
    return json.loads(path.read_text()).get(B_FALLBACK) if path.exists() else None


def remember_fallback_screen(folder: Path, stem: str) -> None:
    path = folder / REGISTRY
    book = json.loads(path.read_text()) if path.exists() else {}
    book.setdefault(B_FALLBACK, stem)
    runenv.write_json(path, book)


def prompt(env: Env, text: str) -> None:
    """Tell the person what to do and wait for Enter; ``stop`` ends the row."""
    env.say(f"\n>>> {text}")
    if env.ask("    [Enter when done, 'stop' to stop] ").strip().lower() in {"stop", "s"}:
        raise StopRun("the user said stop")


# ---- one link read ----------------------------------------------------------------------------------------------------
def read_ring(env: Env) -> timing.TimingRecord:
    """SELFTEST 6 on a control connection, decoded; a console without it (or a bad record) stops the row."""
    try:
        with env.connect(frames.ROLE_CONTROL) as lk:
            reply = lk.selftest_small(frames.SELFTEST_TIMING, 0, read_data=True)
        return timing.decode(reply.body)
    except (link_client.LinkError, timing.TimingError) as exc:
        raise StopRun(f"no timing record (SELFTEST 6): {type(exc).__name__}: {exc}") from exc


def hello_of(env: Env) -> tuple[link_client.HelloR | None, frames.Status]:
    """HELLO and one STATUS (boot count and uptime) of the installed image."""
    with env.connect(frames.ROLE_CONTROL) as lk:
        return lk.hello, lk.status_info()


def answers_selftest(env: Env) -> bool:
    """One SELFTEST 6 (no data read) on a control connection: True when the console answers it, False on UNSUPPORTED (a release image);
    any other failure stops the row (NS1)."""
    try:
        with env.connect(frames.ROLE_CONTROL) as lk:
            lk.selftest_small(frames.SELFTEST_TIMING, 0)
        return True
    except link_client.ConsoleError as exc:
        if exc.name == "UNSUPPORTED":
            return False
        raise StopRun(f"SELFTEST 6 probe failed: {type(exc).__name__}: {exc}") from exc
    except link_client.LinkError as exc:
        raise StopRun(f"SELFTEST 6 probe failed: {type(exc).__name__}: {exc}") from exc


class BurstRefused(StopRun):
    """The console refused a burst for its size or for free memory (TOO_BIG, LOW_MEMORY): the caller may retry at half."""


def burst_count(frame_bytes: int) -> int:
    """Frames per burst: as many whole raw frames as the 8 MB arena holds, at most 64 (B1)."""
    return max(1, min(BURST_FRAMES_MAX, ARENA_BYTES // max(frame_bytes, 1)))


def burst(env: Env, screen: int, count: int) -> timing.TimingRecord:
    """One raw SELFTEST 9 burst of ``count`` frames on a bulk connection, then the ring: one entry per frame (encode is 0 by design)."""
    try:
        with env.connect(frames.ROLE_BULK) as lk:
            lk.selftest_small(frames.SELFTEST_BURST, frames.pack_burst_arg(screen, False, count), read_data=True)
    except link_client.ConsoleError as exc:
        if exc.name in REFUSED_BURST:
            raise BurstRefused(f"burst of {count} frames refused: {exc.name}") from exc
        raise StopRun(f"burst failed: {type(exc).__name__}: {exc}") from exc
    except link_client.LinkError as exc:
        raise StopRun(f"burst failed: {type(exc).__name__}: {exc}") from exc
    return read_ring(env)


# ---- rows --------------------------------------------------------------------------------------------------------------
def row_a(env: Env, out: dict) -> None:
    """Copy, convert, hash from bursts; encode from JPEG and lossless SHOTs (per screen); stores the per-phase ticks.  Everything is
    written into ``out`` as it arrives and the run file is saved after each burst and every 8 shots (S3)."""
    shots = shots_tool()
    n_shots = env.settings.get("shots", SHOTS_PER_FORMAT)
    wanted_samples = env.settings.get("burst_samples", BURST_SAMPLES)
    samples: dict[str, list[int]] = {f"{p}:{s}": [] for p in (*BURST_PHASES, *ENCODE_PHASES) for s in SCREENS}
    reported: dict[str, list[int]] = {f"{p}:{s}": [] for p in ("send", "total") for s in SCREENS}
    notes = {"torn_dropped": 0, "shot_failures": 0}
    bursts: list[dict] = []
    modes: dict[str, list[str]] = {key: [] for key in samples}      # the mode (rung) and lever mask each phase's samples were taken in

    def note_mode(key: str, record: timing.TimingRecord, *, burst_phase: bool = False) -> None:
        # a burst calls no st_begin/st_mode, so its record's mode is the sizing shot's rung: tag burst phases with the lever mask only (NN2)
        tag = f"burst/{record.lever_mask:#x}" if burst_phase else f"{record.mode}/{record.lever_mask:#x}"
        if tag not in modes[key]:
            modes[key].append(tag)

    out.update(samples=samples, reported=reported, notes=notes, bursts=bursts, modes=modes,
               planned={key: wanted_samples if key.split(":")[0] in BURST_PHASES else n_shots for key in samples})
    for name, screen in SCREENS.items():
        raw = shots.one_shot(lambda: env.connect(frames.ROLE_CONTROL), 0, SCREEN_BITS[name], None, None)
        if raw.error or not raw.header_lens.get(name):
            raise StopRun(f"raw {name} shot (to size the bursts) failed: {raw.error or 'no header'}")
        count, halved = burst_count(raw.header_lens[name]), False
        for _ in range(env.settings.get("max_bursts", MAX_BURSTS)):
            if len(samples[f"copy:{name}"]) >= wanted_samples:
                break
            try:
                record = burst(env, screen, count)
                entries = list(record.ring)
            except BurstRefused as exc:
                if halved or count < 2:
                    raise StopRun(f"{exc}, after a retry at half" if halved else str(exc)) from exc
                bursts.append({"screen": name, "frames": count, "refused": str(exc)})
                count, halved = count // 2, True
                continue
            bursts.append({"screen": name, "frames": count, "entries": len(entries)})
            for entry in entries:
                if entry.torn:
                    notes["torn_dropped"] += 1
                    continue
                for phase, ticks in (("copy", entry.capture), ("convert", entry.convert), ("hash", entry.hash)):
                    samples[f"{phase}:{name}"].append(ticks)
                reported[f"send:{name}"].append(entry.send)
            for phase in BURST_PHASES:
                note_mode(f"{phase}:{name}", record, burst_phase=True)
            env.save()
        for phase, fmt in ENCODE_PHASES.items():
            opts = shots.ShotOptions(fmt="jpeg" if fmt == 1 else "lossless", quality=3, scale=1)
            for index in range(n_shots):
                row = shots.one_shot(lambda: env.connect(frames.ROLE_CONTROL), index, SCREEN_BITS[name], None, None, opts)
                record, why = None, row.error
                if not row.error:
                    try:
                        record = read_ring(env)
                    except StopRun as exc:                     # a failed SELFTEST 6 read after a good shot costs that sample only
                        why = str(exc)
                if record is not None and record.mode == 255:
                    record, why = None, "the record is of no shot yet (mode 255)"
                if record is None or record.phase_ticks["encode"] == 0:
                    notes["shot_failures"] += 1
                    env.say(f"{phase} {name} shot {index}: {why or 'encode phase reads 0'}")
                    continue
                samples[f"{phase}:{name}"].append(record.phase_ticks["encode"])
                note_mode(f"{phase}:{name}", record)
                reported[f"total:{name}"].append(record.total_ticks)
                if index % 8 == 7:
                    env.save()
    empty = [key for key, values in samples.items() if not values]
    out["pass"] = None
    out["pass_line"] = ("row A stored; judged by A-judge" if not empty else f"row A INCOMPLETE: no samples for {', '.join(empty)}")
    if empty:
        out["pass"] = False


def row_b(env: Env, out: dict) -> None:
    """Byte-identity evidence on one still screen: a raw shot per screen at the start and again at the end, JPEG and lossless twice
    each in between (hashes of the pixels and of the received payload bytes, wire and header lengths).  A screen that moved
    (raw start differs from raw end, or two shots of one format differ) is INCONCLUSIVE, never a miscompile (B3); the prompt then
    asks for another still screen, up to 3 tries.  Inside the run the lossless pixels must equal the raw pixels."""
    shots = shots_tool()

    def raw_hashes() -> dict[str, str]:
        got = {}
        for name in SCREENS:
            row = shots.one_shot(lambda: env.connect(frames.ROLE_CONTROL), 0, SCREEN_BITS[name], None, None)
            if row.error or name not in row.hashes:
                raise StopRun(f"raw {name} shot failed: {row.error or 'no picture'}")
            got[name] = row.hashes[name]
        return got

    for attempt in range(1, STILL_TRIES + 1):
        raw_start = raw_hashes()
        result: dict[str, dict] = {}
        out.update(frames=result, raw_start=raw_start)
        for fmt in ("jpeg", "lossless"):
            for screens in SCREENS:
                seen = []
                for index in range(2):
                    row = shots.one_shot(lambda: env.connect(frames.ROLE_CONTROL), index, SCREEN_BITS[screens], None, None,
                                         shots.ShotOptions(fmt=fmt, quality=3, scale=1))
                    if row.error:
                        raise StopRun(f"{fmt} {screens} shot failed: {row.error}")
                    seen.append({"pixels_sha256": row.hashes[screens], "payload_sha256": row.payload_sha256,
                                 "wire_bytes": row.total_bytes, "header_len": row.header_lens[screens]})
                result[f"{fmt}:{screens}"] = {**seen[0], "still": seen[0] == seen[1]}
        raw_end = raw_hashes()
        still = raw_start == raw_end and all(v["still"] for v in result.values())
        if still or attempt == STILL_TRIES:
            break
        prompt(env, "The screen moved while it was being shot (two shots of it differ), so this run cannot show whether the encoder "
                    "changed. Open another screen that does not move at all (no clock, no animation, no cursor), then press Enter. "
                    "Use this same screen for every other B run of this sitting (every image), and tell the Mac which one it is.")
    out["fallback_screen"] = attempt > 1               # main carries it into the later B runs' start prompt (NN3)
    out["raw"] = {name: {"start": raw_start[name], "end": raw_end[name]} for name in SCREENS}
    out["frames"], out["still"], out["attempts"] = result, still, attempt
    out["lossless_matches_raw"] = all(result[f"lossless:{n}"]["pixels_sha256"] == raw_start[n] for n in SCREENS)
    if not still:
        out["pass"], out["pass_line"] = None, "row B INCONCLUSIVE: screen not still (raw shots or two shots of one format differ): no evidence"
    elif not out["lossless_matches_raw"]:
        out["pass"], out["pass_line"] = False, "row B FAIL: the lossless pixels differ from the raw pixels of the same still screen"
    else:
        out["pass"], out["pass_line"] = None, "row B stored; judged by B-judge"


def frame_kind(frame: frames.Frame) -> str:
    """``real`` (a JPEG record), ``same`` (the core's 500 ms unchanged-screen record) or ``stopped`` (the stream ended itself)."""
    low = frame.flags & ~0xF0
    if low & frames.STREAM_F_STOPPED:
        return "stopped"
    return "same" if low & frames.STREAM_F_SAME else "real"


STOP_WORDS = {1: "the console's pump did not run for over 2 s", 2: "the socket took no byte of a frame for 3 s",
              3: "frames were made but never taken by the network side", 4: "the encoder made no frame at all (starved or not running)",
              5: "the encoder's errors outnumbered every other drop"}


def stop_note(frame: frames.Frame, after_s: float) -> dict:
    """What a stopped record says: its code, raw detail, the decoded reason and the three counts, and the seconds after STREAM_START it
    arrived.  A payload that is not the 6 bytes of PROTOCOL.md 5 is kept as ``malformed`` with its length, never raised."""
    note: dict = {"after_s": round(after_s, 3)}
    if len(frame.payload) != frames.STREAM_STOPPED_LEN:
        note["malformed"] = len(frame.payload)
        return note
    code, detail = struct.unpack("<HI", frame.payload)
    if code != frames.ErrorCode.IO:
        # only an IO stop (the no-frame stop) carries reason and counts in its detail; for any other code the detail is that code's own
        name = frames.ErrorCode(code).name if code in frames.ErrorCode._value2member_map_ else "unknown"
        note.update(code=code, raw=detail, code_name=name)
        return note
    note.update(code=code, **stream_mod.decode_stop_detail(detail))
    return note


def stop_words(note: dict) -> str:
    """The stop in plain words for the pass line (never "paused": a stopped stream is not a paused screen)."""
    if "malformed" in note:
        return f"the console stopped the stream after {note['after_s']} s (the record was {note['malformed']} bytes, not 6)"
    if "reason" not in note:
        return (f"the console stopped the stream after {note['after_s']} s with code {note['code']} ({note['code_name']}), detail {note['raw']} "
                f"(not a no-frame reason)")
    why = STOP_WORDS.get(note["reason"], "no reason given" if note["reason"] == 0 else "an unknown reason")
    return (f"the console stopped the stream after {note['after_s']} s, reason {note['reason_text']}: {why} "
            f"(dropped stale {note['stale']}, refused {note['refused']}, replaced {note['replaced']})")


def status_after_stop(env: Env) -> dict:
    """After a stopped record or a lost link: STATUS bytes 118 (stream running) and 119 (encoder core: 3, 1 = fallback, -1 = no thread).
    A failure to connect or read is recorded, never raised."""
    try:
        with env.connect(frames.ROLE_CONTROL) as lk:
            status = lk.status_info()
    except (link_client.LinkError, OSError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {"running": status.stream, "enc_core": -1 if status.enc_core is None else status.enc_core}


def row_c(env: Env, out: dict) -> None:
    """Screenshot round trip (raw, both screens, on the still screen) and, with the moving test app in front, a stream at max_fps 0.
    On a paused screen the core sends only a SAME record every 500 ms and no JPEG (cmd_stream.c), so the stream half is judged on
    the real frames alone and is counted by kind (B4)."""
    shots = shots_tool()
    trips = []
    for index in range(env.settings.get("round_trips", ROUND_TRIPS)):
        row = shots.one_shot(lambda: env.connect(frames.ROLE_CONTROL), index, frames.SCREEN_TOP | frames.SCREEN_BOTTOM, None, None)
        if row.error:
            raise StopRun(f"round trip {index} failed: {row.error}")
        trips.append(row.ms)
        out["round_trip_samples_ms"] = trips
    out["round_trip_ms"] = {"n": len(trips), "p50": percentile(trips, 50), "p95": percentile(trips, 95)}
    out["pass"], out["pass_line"] = None, "row C: round trips stored, the stream half not run yet"
    prompt(env, "Screenshots done. Now close System Settings and bring the test app (the COMBO-1 build, already installed) to the "
                "front: its screen moves, which the stream half needs (a still screen makes the core send almost nothing).")
    seconds = env.settings.get("stream_s", STREAM_S)
    real: list[float] = []
    kinds = {"real": 0, "same": 0, "stopped": 0}
    stopped: dict | None = None
    out["stream"] = {"kinds": kinds, "n_real": 0, "judged": False}
    with env.connect(frames.ROLE_STREAM) as lk:
        lk.stream_start(frames.encode_stream_request(3, 3, 1, 0))
        began = env.now()
        try:
            while env.now() - began < seconds:
                frame = lk.read_stream_frame(STREAM_SILENCE_S)
                kind = frame_kind(frame)
                kinds[kind] += 1
                if kind == "stopped":
                    stopped = stop_note(frame, env.now() - began)
                    break
                if kind == "real":
                    real.append(env.now())
        except link_client.LinkError as exc:
            after_s = round(env.now() - began, 3)
            out["stream"] = {"kinds": kinds, "n_real": len(real), "judged": False, "after_s": after_s, "error": f"{type(exc).__name__}: {exc}",
                             "status_after": status_after_stop(env)}
            out["pass"] = None
            out["pass_line"] = (f"row C stored; stream not judged: the link ended {after_s} s after START with {kinds['real']} real frames "
                                f"({type(exc).__name__}: {exc})")
            raise StopRun(f"stream ended early: {type(exc).__name__}: {exc}") from exc
        lk.stream_stop()
    stream: dict = {"kinds": kinds, "n_real": kinds["real"], "n_same": kinds["same"], "judged": len(real) >= STREAM_MIN_REAL}
    if len(real) >= 3:
        gaps = [(b - a) * 1000.0 for a, b in zip(real, real[1:], strict=False)]
        stream.update(seconds=real[-1] - real[0], fps=(len(real) - 1) / (real[-1] - real[0]),
                      gap_ms_p50=percentile(gaps, 50), gap_ms_p95=percentile(gaps, 95))
    if stopped is not None:
        stream["stopped"] = stopped
        stream["status_after"] = status_after_stop(env)
    out["stream"] = stream
    out["pass"] = None
    if stream["judged"] and stopped is not None:
        out["pass_line"] = f"row C stored; judged by C-judge, but the stream was stopped: {stop_words(stopped)}; {kinds['real']} real frames"
    elif stream["judged"]:
        out["pass_line"] = "row C stored; judged by C-judge"
    elif stopped is not None:
        out["pass_line"] = (f"row C stored; stream not judged: {stop_words(stopped)}; {kinds['real']} real frames, {kinds['same']} same first")
    else:
        out["pass_line"] = f"row C stored; stream not judged: {kinds['real']} real frames ({kinds['same']} same), the screen was paused"


def status_sane(status: frames.Status) -> bool:
    """STATUS byte 94 (the running title) is sane while idle at HOME: carried, read and zero.  ``cmd_title_poll`` (rosalina-mcp/src/core/cmd.c,
    LF-2B F1) stores all ones when the PM read fails and ``cmd_init`` starts at all ones (cmd.c:40), so a "not read" value, an out-of-range
    value (``anomalies``) or any title other than 0 means the idle state is not what the soak assumes (R0's pass line: the title reads 0)."""
    return ("running_title" in status.carried and "running_title" not in status.unread and "running_title" not in status.anomalies
            and status.running_title == 0)


def status_note(status: frames.Status) -> dict:
    """What a STATUS read records of byte 94: never the value itself, only its class."""
    return {"sane": status_sane(status), "unread": "running_title" in status.unread, "anomaly": "running_title" in status.anomalies,
            "carried": "running_title" in status.carried, "idle_zero": status.running_title == 0}


def reconnect(env: Env) -> link_client.LinkClient:
    """After a link restart: open a control connection, retrying for about a minute."""
    last: Exception | None = None
    for _ in range(RECONNECT_TRIES):
        try:
            lk = env.connect(frames.ROLE_CONTROL)
            lk.__enter__()
            return lk
        except link_client.LinkError as exc:
            last = exc
            env.sleep(RECONNECT_STEP_S)
    raise StopRun(f"the link did not come back after a restart: {last!r}")


def row_d(env: Env, out: dict) -> None:
    """Soak: STATUS every 10 s for 10 minutes on one held connection, then two link restarts with bit 15 checked after each.
    The reads, drops and restarts are in ``out`` as they happen, so a stop after the soak keeps the soak (S3)."""
    minutes = env.settings.get("minutes", SOAK_MINUTES)
    poll = env.settings.get("poll_s", POLL_S)
    reads: list[dict] = []
    drops: list[dict] = []
    restarts: list[dict] = []
    lk = reconnect(env)
    start_caps = bool(lk.hello and lk.hello.caps & link_client.CAP_APP_LAUNCH)
    soak = {"minutes": minutes, "poll_s": poll, "reads": 0, "insane": 0, "drops": drops, "start_bit15": start_caps}
    out.update(soak=soak, restarts=restarts, status_reads=reads)
    began = env.now()
    try:
        while env.now() - began < minutes * 60.0:
            try:
                reads.append({"t_s": round(env.now() - began, 1), **status_note(lk.status_info())})
            except link_client.LinkError as exc:
                drops.append({"t_s": round(env.now() - began, 1), "error": type(exc).__name__})
                lk.close()
                lk = reconnect(env)
            soak.update(reads=len(reads), insane=sum(not r["sane"] for r in reads))
            if len(reads) % 6 == 0:
                env.save()
            env.sleep(poll)
        for number in range(1, env.settings.get("restarts", RESTARTS) + 1):
            lk.close()
            prompt(env, f"Link restart {number}: Rosalina menu, MCP... page, turn the link OFF, then ON again (A: turn on), then close "
                        "the Rosalina menu (the link may only come back once it is closed; HOME open). Press Enter when it is on and the menu is closed.")
            lk = reconnect(env)
            caps = bool(lk.hello and lk.hello.caps & link_client.CAP_APP_LAUNCH)
            note = status_note(lk.status_info())
            restarts.append({"number": number, "bit15": caps, **note})
            env.save()
    finally:
        lk.close()
    problems = [p for p, bad in (("link dropped", bool(drops)), ("byte 94 not sane", any(not r["sane"] for r in reads)),
                                 ("bit 15 missing at start", not start_caps),
                                 ("bit 15 missing after a restart", not all(r["bit15"] for r in restarts)),
                                 ("byte 94 not sane after a restart", not all(r["sane"] for r in restarts))) if bad]
    out["pass"] = not problems
    out["pass_line"] = (f"{len(reads)} STATUS reads over {minutes:g} min, byte 94 sane in every one, no drop, bit 15 after "
                        f"{len(restarts)} restarts" if not problems else "FAIL: " + "; ".join(problems))


START_STATE = {
    "A": "Put the console on System Settings' first page (nothing moving), as in every other run.",
    "B": "Put the console on System Settings' first page: it has no clock and nothing moves. Leave it untouched, as in every other run.",
    "C": "Put the console on System Settings' first page for the screenshot half; the row asks for the test app later, for the stream half.",
    "D": "Put the console at HOME with no game and no app open (System Settings closed).",
}
ROW_FUNCS = {"A": row_a, "B": row_b, "C": row_c, "D": row_d}


# ---- judges ------------------------------------------------------------------------------------------------------------
JUDGE_ROW = {"A-judge": "A", "B-judge": "B", "C-judge": "C"}


def load_run(folder: Path, stem: str) -> dict:
    """A completed run file by stem (``sfit_a_h1b-prefit_try1``); anything else stops the judge."""
    path = folder / f"{stem}.json"
    if not path.exists():
        raise StopRun(f"no run file {path.name}")
    data = json.loads(path.read_text())
    if data.get("outcome") != "completed":
        raise StopRun(f"{path.name} did not complete ({data.get('outcome')})")
    return {**data, "_stem": stem}


def runs_of(folder: Path, row: str, label: str) -> list[dict]:
    """The completed runs of one label in this run folder, oldest first (a judge reads this folder only: S4).  A run that failed on
    its own stays in: the newest run counts, a failed one is never skipped for an older pass (NN5)."""
    found = []
    for path in sorted(folder.glob(f"sfit_{row.lower()}_*.json")):
        data = json.loads(path.read_text())
        if data.get("label") == label and data.get("outcome") == "completed":
            found.append({**data, "_stem": path.stem})
    return sorted(found, key=lambda d: d["started_utc"])


def resolve_labels(folder: Path, row: str, names: list[str]) -> list[dict]:
    """``BASE FIT`` labels -> the runs a judge needs: FIT is the newest run of its label; the base before it is the newest base run
    that finished before FIT started, the base again (rows A and C) the newest one that started after FIT finished."""
    base_label, fit_label = names
    fits = runs_of(folder, row, fit_label)
    if not fits:
        raise StopRun(f"no completed run of label {fit_label} in this run folder")
    fit = fits[-1]
    bases = runs_of(folder, row, base_label)
    before = [r for r in bases if r["finished_utc"] < fit["started_utc"]]
    if not before:
        raise StopRun(f"no completed run of label {base_label} that finished before the {fit_label} run started")
    if row == "B":
        return [before[-1], fit]
    after = [r for r in bases if r["started_utc"] > fit["finished_utc"]]
    if not after:
        raise StopRun(f"no completed run of label {base_label} after the {fit_label} run: run the base again")
    return [before[-1], fit, after[-1]]


def check_runs(row: str, runs: list[dict]) -> None:
    """S2: a judge refuses runs that cannot be compared: another row, a run that failed on its own, base and FIT on the same image,
    base runs on different images, the wrong order in time, more than 12 h apart, other settings, or too few samples."""
    for run in runs:
        if run.get("row") != row:
            raise StopRun(f"{run['_stem']} is a row {run.get('row')} run, not row {row}")
        if run.get("pass") is False:
            raise StopRun(f"{run['_stem']} failed on its own: {run.get('pass_line')}")
    base, fit = runs[0], runs[1]
    if base.get("image_sha256") == fit.get("image_sha256"):
        raise StopRun(f"{base['_stem']} and {fit['_stem']} carry the same image: the swap did not happen")
    if len(runs) == 3 and runs[2].get("image_sha256") != base.get("image_sha256"):
        raise StopRun(f"{base['_stem']} and {runs[2]['_stem']} carry different images: they are not both the base")
    if not base["finished_utc"] < fit["started_utc"]:
        raise StopRun(f"base {base['_stem']} must finish before FIT {fit['_stem']} starts")
    if len(runs) == 3 and not fit["finished_utc"] < runs[2]["started_utc"]:
        raise StopRun(f"base again {runs[2]['_stem']} must start after FIT {fit['_stem']} finished")
    first, last = min(r["started_utc"] for r in runs), max(r["finished_utc"] for r in runs)
    if datetime.fromisoformat(last) - datetime.fromisoformat(first) > RUN_SPAN:
        raise StopRun(f"the runs span more than {RUN_SPAN.total_seconds() / 3600:g} h: they are not one sitting")
    if row == "B":
        return
    if any(r.get("settings", {}) != base.get("settings", {}) for r in runs):
        raise StopRun("the runs were made with different settings")
    if row == "A":
        for run in runs:
            for key, planned in run.get("planned", {}).items():
                got = len(run["samples"].get(key, []))
                if got < MIN_PLANNED * planned or got == 0:
                    raise StopRun(f"{run['_stem']} holds {got} samples for {key}, fewer than {MIN_PLANNED:.0%} of the {planned} planned")
        if any(set(r["samples"]) != set(base["samples"]) for r in runs):
            raise StopRun("the runs hold different phases")


def pooled(run_a: dict, run_b: dict, key: str) -> list[float]:
    return list(run_a["samples"][key]) + list(run_b["samples"][key])


def judge_a(base: dict, fit: dict, base2: dict) -> dict:
    """Per phase and screen: inconclusive unless the two base runs agree within 1 % (median and p90); else FIT median <= base +1 % and
    FIT p90 <= base +2 %, the base being both base runs pooled.  The text names every failing phase and its ladder rung."""
    table, disagree, failing, mixed = {}, [], [], []
    for key in base["samples"]:
        seen = [tuple(run.get("modes", {}).get(key, ())) for run in (base, fit, base2)]
        if any(len(tags) > 1 for tags in seen) or len(set(seen)) > 1:
            mixed.append(key)
            table[key] = {"modes": [list(tags) for tags in seen]}
            continue
        one, two, fit_stats = summary(base["samples"][key]), summary(base2["samples"][key]), summary(fit["samples"][key])
        both = summary(pooled(base, base2, key))
        agree = all(abs(one[m] - two[m]) <= BASE_AGREE * max(one[m], two[m], 1e-9) for m in ("median", "p90"))
        ok = fit_stats["median"] <= both["median"] * (1 + MEDIAN_LIMIT) and fit_stats["p90"] <= both["p90"] * (1 + P90_LIMIT)
        table[key] = {"base1": one, "base2": two, "base_pooled": both, "fit": fit_stats, "base_agree": agree, "fit_ok": ok}
        if not agree:
            disagree.append(key)
        elif not ok:
            failing.append(key)
    if mixed or disagree:
        why = []
        if mixed:
            why.append("the rung (mode) or lever mask differs between the runs or inside one, in: " + ", ".join(mixed))
        if disagree:
            why.append("the two base runs disagree by more than 1 % in: " + ", ".join(disagree))
        verdict, text = "INCONCLUSIVE", "; ".join(why) + " (never a pass; rerun the base)"
    elif failing:
        phases = sorted({k.split(":")[0] for k in failing})
        verdict = "FAIL"
        text = "FIT slower in " + ", ".join(failing) + "; ladder: " + "; ".join(f"{p} -> {RUNG[p]}" for p in phases)
    else:
        verdict, text = "PASS", "every judged phase: FIT median <= base +1 % and p90 <= base +2 %"
    return {"verdict": verdict, "pass": {"PASS": True, "FAIL": False}.get(verdict), "pass_line": f"A-judge {verdict}: {text}", "phases": table}


B_FIELDS = ("pixels_sha256", "payload_sha256", "wire_bytes", "header_len")


def judge_b(base: dict, fit: dict) -> dict:
    """Byte-identical output across base and FIT.  INCONCLUSIVE when either run's screen was not still, or when the raw pixels
    differ across the two images (a changed screen, not a miscompile).  FAIL when a run's lossless pixels differ from its own
    raw pixels, or when the raw pixels are equal and the payload bytes, pixel hash or lengths differ (the blocker)."""
    def inconclusive(why: str) -> dict:
        return {"verdict": "INCONCLUSIVE", "pass": None, "pass_line": f"B-judge INCONCLUSIVE: {why} (never a pass; take another still screen)"}

    for run in (base, fit):
        if not run.get("still") or not all(v["still"] for v in run["frames"].values()):
            return inconclusive("a run's own shots differ (screen not still)")
    for run, name in ((base, "base"), (fit, "FIT")):
        if not run.get("lossless_matches_raw"):
            return {"verdict": "FAIL", "pass": False, "pass_line": f"B-judge FAIL: the {name} run's lossless pixels differ from its raw pixels"}
    moved = [n for n in SCREENS if base["raw"][n]["start"] != fit["raw"][n]["start"]]
    if moved:
        return inconclusive("the raw pixels differ across the two images on " + ", ".join(moved) + " (not the same screen)")
    wrong = [k for k in base["frames"] if any(base["frames"][k][f] != fit["frames"].get(k, {}).get(f) for f in B_FIELDS)]
    if wrong:
        return {"verdict": "FAIL", "pass": False, "mismatch": wrong,
                "pass_line": f"B-judge FAIL (blocker: LTO miscompiled the encoder; the raw screen was the same): {', '.join(wrong)}"}
    return {"verdict": "PASS", "pass": True, "pass_line": f"B-judge PASS: {len(base['frames'])} outputs byte-identical (payload SHA-256) across base and FIT"}


C_METRICS = (("round_trip_ms", "p50", "high"), ("round_trip_ms", "p95", "high"), ("stream", "fps", "low"),
             ("stream", "gap_ms_p50", "high"), ("stream", "gap_ms_p95", "high"))   # (group, metric, the bad direction)


def judge_c(base: dict, fit: dict, base2: dict) -> dict:
    """FIT inside the base-vs-base spread, with a floor: a metric fails only beyond the worse base run and beyond the base mean
    +2 % (round trip, gaps; the same on the low side for frames/s), so two near-equal base runs cannot fail FIT on jitter; better
    than the bases is a pass.  INCONCLUSIVE when a stream half was not judged (no real frames), or when the two base runs differ
    by more than 5 % in frames/s, inter-frame p50 or round-trip p50 (S5, NN4): the bases are too noisy to judge against."""
    unjudged = [name for name, run in (("base", base), ("FIT", fit), ("base again", base2)) if not run["stream"].get("judged")]
    if unjudged:
        return {"verdict": "INCONCLUSIVE", "pass": None,
                "pass_line": "C-judge INCONCLUSIVE: stream not judged: fewer than %d real frames (SAME frames only: a paused screen) in %s "
                             "(never a pass; run the stream half with the test app in front)" % (STREAM_MIN_REAL, ", ".join(unjudged))}
    rows, failing = {}, []
    for group, metric, bad in C_METRICS:
        values = (base[group][metric], base2[group][metric])
        low, high, mean = min(values), max(values), sum(values) / 2
        got = fit[group][metric]
        limit = max(high, mean * (1 + STREAM_FLOOR)) if bad == "high" else min(low, mean * (1 - STREAM_FLOOR))
        worse = got > limit if bad == "high" else got < limit
        rows[f"{group}.{metric}"] = {"base": values, "fit": got, "spread_pct": round((high - low) / mean * 100, 3) if mean else 0.0,
                                     "limit": limit, "within_spread": low <= got <= high, "worse": worse}
        if worse:
            failing.append(f"{group}.{metric}")
    wide = [k for k in ("stream.fps", "stream.gap_ms_p50", "round_trip_ms.p50") if rows[k]["spread_pct"] > STREAM_SPREAD_MAX * 100]
    if wide:
        return {"verdict": "INCONCLUSIVE", "pass": None, "metrics": rows,
                "pass_line": "C-judge INCONCLUSIVE: the two base runs differ by more than 5 %% in %s (never a pass; rerun the base)" % ", ".join(wide)}
    verdict = "FAIL" if failing else "PASS"
    text = ("beyond the base spread and the 2 % floor, worse: " + ", ".join(failing)) if failing else "every metric inside or better than the base-vs-base spread"
    return {"verdict": verdict, "pass": not failing, "pass_line": f"C-judge {verdict}: {text}", "metrics": rows}


# ---- main --------------------------------------------------------------------------------------------------------------
def make_env(args: argparse.Namespace) -> Env:
    target = link_client.default_link_target()
    if target is None:
        raise StopRun("no link key: pair the console first")
    settings = {k: v for k, v in (("shots", args.shots), ("burst_samples", args.burst_samples), ("round_trips", args.round_trips),
                                  ("stream_s", args.stream_s), ("minutes", args.minutes), ("poll_s", args.poll_s)) if v is not None}
    return Env(lambda role: link_client.LinkClient(target.host, target.port, target.key, role=role), settings=settings)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("row", choices=(*ROWS, *JUDGES))
    p.add_argument("names", nargs="*", help="the image label (rows), or the run stems (judges)")
    p.add_argument("--try", dest="try_n", type=int)
    p.add_argument("--run-dir")
    p.add_argument("--manifest-dir", type=Path, help="the sets folder: <dir>/<label>/MANIFEST-*.json names the image's sha256")
    p.add_argument("--shots", type=int, help="SHOTs per format and screen (default 32)")
    p.add_argument("--burst-samples", type=int, help="A: untorn burst entries wanted per screen (default 128)")
    p.add_argument("--round-trips", type=int, help="C: round trips (default 50)")
    p.add_argument("--stream-s", type=float, help="C: stream seconds (default 30)")
    p.add_argument("--minutes", type=float, help="D: soak minutes (default 10)")
    p.add_argument("--poll-s", type=float, help="D: seconds between STATUS reads (default 10)")
    return p


def run_judge(args: argparse.Namespace, folder: Path, say: Callable[[str], None]) -> int:
    """``A-judge``/``C-judge`` take BASE FIT labels (the runs are picked by time) or three run stems; ``B-judge`` two labels or two stems."""
    row, need = JUDGE_ROW[args.row], 2 if args.row == "B-judge" else 3
    by_label = False
    if len(args.names) == 2 and need == 3:
        runs, by_label = resolve_labels(folder, row, args.names), True
    elif len(args.names) == need and need == 2 and all(LABEL.fullmatch(n) and not n.startswith("sfit_") for n in args.names):
        runs, by_label = resolve_labels(folder, row, args.names), True
    elif len(args.names) == need:
        runs = [load_run(folder, name) for name in args.names]
    else:
        raise StopRun(f"{args.row} takes the labels BASE FIT, or {need} run stems: base, FIT{', base again' if need == 3 else ''}")
    failed = [r for r in runs if by_label and r.get("pass") is False]
    if failed:      # NN5: the newest run of a label failed on its own: the judge says FAIL and names it, never an older run or "no run"
        result = {"verdict": "FAIL", "pass": False, "pass_line": f"{args.row} FAIL: the newest run {failed[0]['_stem']} failed on its own: "
                                                                  f"{failed[0].get('pass_line')}"}
    else:
        check_runs(row, runs)
        result = judge_b(*runs) if args.row == "B-judge" else (judge_a if args.row == "A-judge" else judge_c)(*runs)
    result.update(row=args.row, inputs=[r["_stem"] for r in runs])
    stem = result_stem(folder, args.row.replace("-", "_"), "judge", args.try_n)
    runenv.write_json(folder / f"{stem}.json", {**result, "outcome": "completed"})
    say(result["pass_line"])
    return 0


def main(argv: list[str] | None = None, env: Env | None = None) -> int:
    """Run one row or judge; 0 completed, 1 stopped (stop, a refusal, a dead link, Ctrl-C, no input), 2 error.  The run file is written
    after each burst, soak read and restart, and again at the end whatever ended the row (``partial`` marks a row that did not finish)."""
    args = parser().parse_args(argv)
    say = env.say if env else print
    try:
        folder = runenv.run_dir(args.run_dir)
    except runenv.ConfigError as exc:
        say(f"sfit: {exc}")
        return 1
    if args.row in JUDGES:
        try:
            return run_judge(args, folder, say)
        except StopRun as exc:
            say(f"sfit: {exc}")
            return 1
    if len(args.names) != 1 or not LABEL.fullmatch(args.names[0]):
        say("sfit: give exactly one image label (lowercase letters, digits, dashes)")
        return 1
    label = args.names[0]
    stem = result_stem(folder, args.row, label, args.try_n)
    path = folder / f"{stem}.json"
    out: dict = {"row": args.row, "label": label, "started_utc": datetime.now(UTC).isoformat(), "pass": None, "outcome": "running"}
    code = 0
    try:
        env = env or make_env(args)
        env.save = lambda: runenv.write_json(path, out)
        out["settings"] = dict(env.settings)
        image = image_manifest(args.manifest_dir, label)
        sha = image["sha256"]
        hello, status = hello_of(env)
        build = hello.build if hello is not None else -1
        out.update(build=build, image_sha256=sha, boot_count=status.boot_count, uptime_s=status.uptime_s,
                   cap_app_launch=bool(hello and hello.caps & link_client.CAP_APP_LAUNCH))
        check_image(folder, label, image, hello, status.boot_count, lambda: answers_selftest(env))
        prompt(env, f"Image {label} (sha256 {sha[:12]}, build {build}) must be the one installed and the link up. "
                    + START_STATE[args.row] + (FALLBACK_NOTE if args.row == "B" and fallback_screen(folder) else ""))
        ROW_FUNCS[args.row](env, out)
        if args.row == "B" and out.get("fallback_screen") and out.get("still"):
            remember_fallback_screen(folder, stem)
        out["outcome"] = "completed"
    except StopRun as exc:
        out["outcome"], code = f"stopped: {exc}", 1
    except KeyboardInterrupt:
        out["outcome"], code = "stopped: interrupted", 1
    except EOFError:
        out["outcome"], code = "stopped: input closed (a prompt got no answer)", 1
    except (link_client.LinkError, OSError, ValueError, KeyError) as exc:
        out["outcome"], code = f"error: {exc!r}", 2
    except Exception as exc:  # noqa: BLE001 - the runner's top level: the run file is written whatever happened
        out["outcome"], code = f"error: {exc!r}", 2
    finally:
        out["finished_utc"] = datetime.now(UTC).isoformat()
        if out["outcome"] != "completed":
            out["partial"] = True
        runenv.write_json(path, out)
    say(f"\n{stem}: {out['outcome']}; {out.get('pass_line', '')}  ->  {path}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
