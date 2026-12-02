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
The SD seed is not this script's business: the caller put the files into ``DIR/sys/Azahar/sdmc`` before the job.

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


def run_timeline(lib, emu, doc, wall, reads):
    """Run the batch on ``emu`` and return the result dict (without ``error``)."""
    extra = {"audio": True} if doc.get("audio") else {}  # only an audio timeline passes the keyword
    result = emu.run(doc["frames"], inputs=build_inputs(lib, doc.get("inputs", [])), shots=list(doc.get("shots", [])), wall_limit=wall, **extra)
    out = {"stopped_by": result.stopped_by, "frames": result.frames, "frame_total": result.frame_total, "vblanks": result.vblanks,
           "wall_s": round(result.wall_s, 3), "reads": None, "read_errors": None, "shots": {}}
    for frame, shot in result.shots.items():
        with open(shot.top, "rb") as top, open(shot.bottom, "rb") as bottom:
            out["shots"][str(frame)] = {"top": base64.b64encode(top.read()).decode(), "bottom": base64.b64encode(bottom.read()).decode()}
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
    try:
        a = ap.parse_args(argv)
        doc = load_timeline(a.options)
        reads = [parse_range(s) for s in a.read]
        if doc["frames"] > a.cap:
            raise ValueError("timeline: %d frames is over --cap %d" % (doc["frames"], a.cap))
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
        from libazahar.errors import LibAzaharError
    except ImportError as exc:
        out["error"] = "ImportError: %s" % exc
        print(json.dumps(out))
        return 3
    emu = None
    code = 0
    try:
        emu = libazahar.Emulator(a.app, a.workdir, boot_timeout=a.boot_timeout, timeout=a.timeout)
        out.update(run_timeline(libazahar, emu, doc, a.wall, reads))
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
