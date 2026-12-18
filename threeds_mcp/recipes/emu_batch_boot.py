"""The boot script of the batch emulator runner (KIT-K13-FOLLOW F1). It runs on the PC as a pyjob (``tools/pc/lazpy-py --pyjob``,
owner ``3dsmcp``), and imports nothing of ``threeds_mcp`` (the PC has only libazahar-py).

    emu_batch_boot.py --app APP --workdir DIR --options TIMELINE.json [--wall S] [--cap N] [--boot-timeout T] [--read ADDR:N]...

``--options`` is not the emulator's options file here: it is the timeline the recording pass made, as JSON::

    {"v": 1, "frames": N, "inputs": [[frame, "b", ["ZL", "ZR"]], [frame, "t", x, y], [frame, "u"]], "shots": [frame, ...]}

With ``"audio": true`` the batch keeps its audio out and writes it as ``audio.wav`` (stereo 16-bit, in the job's folder; the caller pulls
it); ``audio_rate`` and ``audio_frames`` join the result line (0 and 0 when nothing was captured).

``b`` sets the held pad buttons (the whole mask: an empty list releases), ``t`` touches, ``u`` lifts the stylus. One batch runs
the whole timeline, the shots are taken at their frames, and the ``--read`` ranges are read once after the last frame. ONE JSON
line comes out on stdout: ``{stopped_by, frames, frame_total, vblanks, wall_s, error, reads, read_errors, shots}``. ``shots`` maps a
frame number to ``{"top": base64 PNG, "bottom": base64 PNG}``; ``reads`` is a list of hex strings (null where a read failed, the
reason in ``read_errors`` at the same index). Exit 0 = it ran, 3 = a library error (``error`` has it), 2 = bad arguments.
B2 explore (default off, so every other run is unchanged): ``--stop-on-fault`` passes ``stop_on_fault=True`` to the run (the batch ends at the
end of the frame of the first unmapped load or store: ``stopped_by`` ``fault``, and the line gains ``fault`` ``{pc, address, frame}``; the pc
is approximate), and then a ``guest_error`` stop also puts the library's ``message`` on the line. ``--exact-inputs`` passes ``exact_inputs=True``
(every guest read of the pad sees the input of its own frame). Both need our core lazpy.3 or later; an older core ends exit 3 with the library's error.
Without a state the SD seed is not this script's business: the caller put the files into ``DIR/sys/Azahar/sdmc`` before the job.

States (EMU-STATES B1): ``--state PATH`` boots from a saved state (libazahar-py's ``Emulator(state=)``); a state boot clears the SD
folder and copies ``PATH.sd/`` in, so the seed goes through ``--sd-seed DIR`` (copied after the load). ``--mkdir REL`` (repeatable,
needs ``--state``) makes ``PATH.sd/REL`` before the boot (a pyjob input carries files only, so empty folders are lost on the way), and
``PATH.sd/`` itself is always made. ``--save-state PATH`` saves after the timeline's last frame and prints ``saved`` ``{k, frame_total}``,
``core_version`` and ``files`` / ``dirs`` (relative to PATH's folder); with ``--shots-after-save`` it then runs 1 frame and writes
``top.png`` and ``bottom.png`` beside PATH. ``LAZ_STATE_ANY_APP`` is removed from the environment before the boot (``any_app_env_removed``
says it was set). Exit 4 = the state was refused (a ``StateError`` at the boot, or the "state core version" line in ``host.log``); the
line then holds ``state_refused``. A ``StateError`` anywhere else is exit 3 like every library error.

As a pyjob it runs under the PC's base Python (3.10, so keep it 3.10-safe) with the deployed libazahar-py on ``sys.path`` (``$LAZ_ROOT/python``).
No STAMP mirror or boot-script sha is involved: the wrapper uploads this file with the job and the PC runs that copy.
"""
import argparse
import base64
import json
import os
import sys
import time

TIMELINE_VERSION = 1
EXIT_STATE_REFUSED = 4
CORE_VERSION_LINE = "state core version"


def parse_range(spec):
    a, sep, n = spec.partition(":")
    if not sep:
        raise ValueError("want ADDR:N, got %r" % spec)
    return int(a, 0), int(n, 0)


def load_timeline(path):
    with open(path, encoding="utf-8") as handle:
        doc = json.load(handle)
    if not isinstance(doc, dict) or doc.get("v") != TIMELINE_VERSION:
        raise ValueError("timeline: version %r is not %d" % (doc.get("v") if isinstance(doc, dict) else None, TIMELINE_VERSION))
    frames = doc["frames"]
    if not isinstance(frames, int) or frames < 1:
        raise ValueError("timeline: frames must be a positive integer")
    return doc


def build_inputs(lib, rows):
    """The timeline's input rows as libazahar ``(frame, item)`` pairs."""
    out = []
    for row in rows:
        frame, kind = int(row[0]), row[1]
        if kind == "b":
            mask = lib.Buttons(0)
            for name in row[2]:
                mask |= lib.Buttons[name]
            out.append((frame, mask))
        elif kind == "t":
            out.append((frame, lib.Touch(int(row[2]), int(row[3]))))
        elif kind == "u":
            out.append((frame, lib.Touch.up))
        else:
            raise ValueError("timeline: unknown input kind %r" % (kind,))
    return out


def clean_mkdir(rel):
    """``--mkdir`` argument checked: a plain relative POSIX path."""
    parts = rel.split("/")
    if not rel or rel.startswith(("/", "-")) or ":" in rel or "\\" in rel or "\0" in rel or any(p in ("", ".", "..") for p in parts):
        raise ValueError("--mkdir %r is not a plain relative path" % rel)
    return rel


def make_state_folders(state, mkdirs):
    """``STATE.sd/`` (always: a state with no folder is refused) and each ``--mkdir`` folder under it."""
    sd = state + ".sd"
    os.makedirs(sd, exist_ok=True)
    for rel in mkdirs:
        os.makedirs(os.path.join(sd, *rel.split("/")), exist_ok=True)


def log_has_core_line(workdir):
    try:
        with open(os.path.join(workdir, "host.log"), encoding="utf-8", errors="replace") as handle:
            return any(CORE_VERSION_LINE in line for line in handle)
    except OSError:
        return False


def meta_core_version(state):
    try:
        with open(state + ".meta", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("core_version="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def save_state(emu, path, shots):
    """Save the state at ``path``; with ``shots`` run 1 refresh frame and write ``top.png`` and ``bottom.png`` beside it. Returns the
    result fields: ``saved``, ``core_version``, ``files`` and ``dirs`` (relative to ``path``'s folder, sorted)."""
    info = emu.save_state(path)
    folder = os.path.dirname(os.path.abspath(path))
    if shots:
        emu.run(1)
        top, bottom = emu.shot(os.path.join(folder, "shot"))
        os.replace(str(top), os.path.join(folder, "top.png"))
        os.replace(str(bottom), os.path.join(folder, "bottom.png"))
    files, dirs = [], []
    for here, subdirs, names in os.walk(folder):
        rel = os.path.relpath(here, folder).replace(os.sep, "/")
        dirs += [("" if rel == "." else rel + "/") + d for d in subdirs]
        files += [("" if rel == "." else rel + "/") + n for n in names]
    return {"saved": {"k": int(info.k), "frame_total": int(info.frame_total)}, "core_version": meta_core_version(path),
            "files": sorted(files), "dirs": sorted(dirs)}


def write_audio(result, path="audio.wav"):
    """The run's audio (stereo int16) as ``path`` (a pyjob's ``pull`` brings it back); returns ``(rate, stereo frames)``, ``(0, 0)`` and
    no file when nothing was captured (after a guest exit the audio may be empty)."""
    import array
    import wave
    data, rate = result.audio, int(result.audio_rate or 0)
    if data is None or len(data) == 0 or rate <= 0:
        return 0, 0
    raw = bytes(data.tobytes()) if hasattr(data, "tobytes") else array.array("h", data).tobytes()
    with wave.open(path, "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(raw)
    return rate, len(raw) // 4


def fault_line(result):
    """The result's first memory fault as ``{pc, address, frame}``, or None (also for a library result that has no ``fault``)."""
    fault = getattr(result, "fault", None)
    if fault is None:
        return None
    return {"pc": int(fault.pc), "address": int(fault.addr), "frame": int(fault.frame)}


def run_timeline(lib, emu, doc, wall, reads, stop_on_fault=False, exact_inputs=False):
    """Run the batch on ``emu`` and return the result dict (without ``error``)."""
    extra = {"audio": True} if doc.get("audio") else {}  # only an audio timeline passes the keyword
    flags = {}
    if stop_on_fault:
        flags["stop_on_fault"] = True
    if exact_inputs:
        flags["exact_inputs"] = True
    result = emu.run(doc["frames"], inputs=build_inputs(lib, doc.get("inputs", [])), shots=list(doc.get("shots", [])), wall_limit=wall, **extra, **flags)
    out = {"stopped_by": result.stopped_by, "frames": result.frames, "frame_total": result.frame_total, "vblanks": result.vblanks,
           "wall_s": round(result.wall_s, 3), "reads": None, "read_errors": None, "shots": {}}
    for frame, shot in result.shots.items():
        with open(shot.top, "rb") as top, open(shot.bottom, "rb") as bottom:
            out["shots"][str(frame)] = {"top": base64.b64encode(top.read()).decode(), "bottom": base64.b64encode(bottom.read()).decode()}
    if stop_on_fault:
        fault = fault_line(result)
        if fault is not None:
            out["fault"] = fault
        if result.stopped_by == "guest_error":
            out["message"] = str(getattr(result, "message", ""))[:300]
    if extra:
        out["audio_rate"], out["audio_frames"] = write_audio(result)
    if reads:
        out["reads"], out["read_errors"] = [], []
        for addr, count in reads:
            try:
                out["reads"].append(bytes(emu.memory.read(addr, count)).hex())
                out["read_errors"].append(None)
            except Exception as exc:  # after a guest exit the Emulator is closed: that read is null, with its reason
                out["reads"].append(None)
                out["read_errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:100]))
    return out


def main(argv):
    ap = argparse.ArgumentParser(prog="emu_batch_boot.py")
    ap.add_argument("--app", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--options", required=True)
    ap.add_argument("--wall", type=float, default=180.0)
    ap.add_argument("--cap", type=int, default=100000)
    ap.add_argument("--read", action="append", default=[])
    ap.add_argument("--watch", action="append", default=[])
    ap.add_argument("--boot-timeout", type=float, default=600.0)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--state")
    ap.add_argument("--sd-seed")
    ap.add_argument("--mkdir", action="append", default=[])
    ap.add_argument("--save-state")
    ap.add_argument("--shots-after-save", action="store_true")
    ap.add_argument("--stop-on-fault", action="store_true")
    ap.add_argument("--exact-inputs", action="store_true")
    try:
        a = ap.parse_args(argv)
        doc = load_timeline(a.options)
        reads = [parse_range(s) for s in a.read]
        if doc["frames"] > a.cap:
            raise ValueError("timeline: %d frames is over --cap %d" % (doc["frames"], a.cap))
        mkdirs = [clean_mkdir(r) for r in a.mkdir]
        if mkdirs and not a.state:
            raise ValueError("--mkdir needs --state")
        if a.shots_after_save and not a.save_state:
            raise ValueError("--shots-after-save needs --save-state")
    except (ValueError, OSError, KeyError, SystemExit) as exc:
        print("emu_batch_boot.py: bad arguments: %s" % exc, file=sys.stderr)
        return 2
    root = os.environ.get("LAZ_ROOT")
    if root:
        sys.path.insert(0, os.path.join(root, "python"))
    out = {"stopped_by": None, "frames": 0, "frame_total": 0, "vblanks": 0, "wall_s": 0.0, "error": None, "reads": None,
           "read_errors": None, "shots": {}}
    started = time.time()
    try:
        import libazahar
        from libazahar.errors import LibAzaharError, StateError
    except ImportError as exc:
        out["error"] = "ImportError: %s" % exc
        print(json.dumps(out))
        return 3
    emu = None
    code = 0
    out["any_app_env_removed"] = os.environ.pop("LAZ_STATE_ANY_APP", None) is not None  # S3: a state of another app is never loaded
    try:
        if a.state:
            make_state_folders(a.state, mkdirs)
            try:
                emu = libazahar.Emulator(a.app, a.workdir, state=a.state, sd_seed=a.sd_seed, boot_timeout=a.boot_timeout, timeout=a.timeout)
            except StateError as exc:  # S1: only the boot's StateError is a refusal; the caller may walk instead
                out["state_refused"] = str(exc)[:300]
                out["stopped_by"] = "state_refused"
                print(json.dumps(out))
                return EXIT_STATE_REFUSED
            if log_has_core_line(a.workdir):  # S4: a state fits one core
                out["state_refused"] = "core version"
                out["stopped_by"] = "state_refused"
                print(json.dumps(out))  # the ``finally`` closes the emulator
                return EXIT_STATE_REFUSED
        else:
            emu = libazahar.Emulator(a.app, a.workdir, sd_seed=a.sd_seed, boot_timeout=a.boot_timeout, timeout=a.timeout)
        out.update(run_timeline(libazahar, emu, doc, a.wall, reads, a.stop_on_fault, a.exact_inputs))
        if a.save_state:
            if out["stopped_by"] != "frames":
                raise LibAzaharError("not saved: the run stopped by %s" % out["stopped_by"])
            out.update(save_state(emu, a.save_state, a.shots_after_save))
    except LibAzaharError as exc:
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
        out["stopped_by"] = out["stopped_by"] or "error"
        code = 3
    finally:
        try:
            if emu is not None:
                emu.close()
        except Exception:  # noqa: BLE001 - closing a dead instance is not an error of the run
            pass
        out["wall_s"] = out["wall_s"] or round(time.time() - started, 3)
    print(json.dumps(out))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
