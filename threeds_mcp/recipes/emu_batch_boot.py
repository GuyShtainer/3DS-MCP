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
Network fixture (B5): ``--net-plan PLAN.json --net-address REL`` runs the toolkit's stub (``stub.py`` and ``netlog.py``, uploaded beside the
plan) on 127.0.0.1, port 0, on its own thread and loop, started before the boot. Its address file (a fresh nonce and one ``name=host:port``
line per service) goes to ``<SD folder>/REL`` after the boot, so after a state's SD copy too. The job's folder gets ``net.jsonl`` (one line
per request) and ``net_counts.json`` (the stub's final counters).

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


NET_START_S = 30.0
NET_STOP_S = 10.0
NET_HOST = "127.0.0.1"  # the guest's sockets are this PC's sockets, so loopback reaches the stub and nothing else can


class NetStub:
    """The toolkit's network stub beside the emulator: its own thread, its own loop."""

    def __init__(self, plan_path, log_path, counts_path):
        import asyncio
        import threading

        folder = os.path.dirname(os.path.abspath(plan_path))
        if folder not in sys.path:
            sys.path.insert(0, folder)
        import netlog  # the job's upload, beside the plan
        import stub
        with open(plan_path, encoding="utf-8") as handle:
            plan = json.load(handle)
        for service in plan["services"]:
            service["port"] = 0
        self._asyncio, self._netlog, self._counts_path = asyncio, netlog, counts_path
        self._log_path, self._log_file, self._logged = log_path, None, 0
        self._stub = stub.Stub(plan, bind_host=NET_HOST, peer=NET_HOST, log=self._log)
        self._loop = asyncio.SelectorEventLoop()  # the stub's UDP server needs add_reader, which Windows' default loop has not
        self._thread = threading.Thread(target=self._loop.run_forever, name="net-stub", daemon=True)
        self._ports = {}
        self._began = time.monotonic()

    def _log(self, entry):
        """One line per request, as the server's host writes it: the stub reports no headers and no body, so no line claims any."""
        fault = entry["fault"]
        reply = " ".join(filter(None, (str(entry["status"] or ""), "fault %s" % fault if fault else "")))
        record = self._netlog.build_entry(
            t_ms=int((time.monotonic() - self._began) * 1000), service=entry["service"], peer="emulator", method=entry["method"],
            path=entry["path"], headers=(), body=b"", matched=entry["route"], reply=reply, unexpected=entry["route"] is None)
        for key in ("header_names", "body_len", "body_sha256", "body_head"):
            del record[key]
        line = self._netlog.encode_line(record)  # not netlog's LogWriter: it needs os.fchmod, which this PC's Python has not
        if self._logged + len(line) > self._netlog.LOG_CAP_BYTES:
            self._stub.note_log_capped()
        elif self._log_file.write(line) != len(line):  # unbuffered: a short write leaves a torn line, which the reader reports
            raise OSError("the request log could not be written")
        else:
            self._logged += len(line)

    def _call(self, coro, timeout):
        return self._asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def start(self):
        self._log_file = open(self._log_path, "wb", buffering=0)  # the log exists even when the app never asks for anything
        self._thread.start()
        self._ports = self._call(self._stub.start(), NET_START_S)

    def write_address(self, sd_folder, rel):
        path = os.path.join(sd_folder, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lines = ["nonce=" + os.urandom(16).hex()] + ["%s=%s:%d" % (name, NET_HOST, port) for name, port in self._ports.items()]
        with open(path, "w", encoding="ascii", newline="\n") as handle:
            handle.write("".join(line + "\n" for line in lines))
        return path

    def stop(self):
        """The final counters into their file, then the stub and its thread end."""
        try:
            with open(self._counts_path, "w", encoding="utf-8") as handle:
                json.dump(self._stub.counters(), handle)
            self._call(self._stub.stop(), NET_STOP_S)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(NET_STOP_S)
            self._log_file.close()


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
    ap.add_argument("--net-plan")
    ap.add_argument("--net-address")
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
        if bool(a.net_plan) != bool(a.net_address):
            raise ValueError("--net-plan and --net-address come together")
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
    net = None
    code = 0
    out["any_app_env_removed"] = os.environ.pop("LAZ_STATE_ANY_APP", None) is not None  # S3: a state of another app is never loaded
    try:
        if a.net_plan:
            try:
                net = NetStub(a.net_plan, "net.jsonl", "net_counts.json")
                net.start()
            except Exception as exc:  # noqa: BLE001 - without its stub the job is not the run that was asked for
                raise LibAzaharError("the network stub did not start: %s: %s" % (type(exc).__name__, str(exc)[:100]))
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
        if net is not None:
            net.write_address(str(emu.sd), a.net_address)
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
        try:
            if net is not None:
                net.stop()
        except Exception as exc:  # noqa: BLE001 - the pulled files are then missing or torn, and the checks are not judged
            print("emu_batch_boot.py: the network stub did not stop cleanly: %s" % exc, file=sys.stderr)
        out["wall_s"] = out["wall_s"] or round(time.time() - started, 3)
    print(json.dumps(out))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
