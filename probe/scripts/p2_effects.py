"""Phase 2 errata rows E5-E16 and E19 (sitting 2, next to P0.4): what ``vRun`` and ``k`` do to the tool apps, the
test app and the local-only app.  Every title ID comes from console.toml (``[tool_apps.fbi]``, ``[tool_apps.ftpd]``)
or from a local manifest in the state folder, never from a literal here.  Attended and read-only except for
``vRun`` and a guarded ``k``: ``k`` is allowed only for the test app, an app this run started with ``vRun``, or the
manifest's own process, and only by the pid ``vRun`` made; nothing present before the first ``vRun`` and no system
process is ever killed.  The probe sends buttons only through the guard
and never touches the screen.  Results (numbers and pass/fail, no addresses, no file names) go to the run folder.

Rows (``--rows``, default in this order): e5 e6 e7a e7b e8 e9 e14 e16 e11 e12 e19 e10, and the explicit group
``install`` = E13 + E7c + E15 around one throttled Yes install (needs --cia --lan-addr; --last-request-path and
--expect-build-id are optional).  e10 needs a local manifest (``--l-app NAME``) and an earlier
p2_ranged_copy in this run folder.  Every row starts from HOME with nothing but HOME's own processes running (checked before anything is sent; e19 alone
may find the test app open) and ends back there: it closes or ``k``s what it started.
"""
from __future__ import annotations

import hashlib
import json
import socket

from probe import fbipush, runenv, shot
from probe.scripts import _common as c
from probe.scripts import p08_fbi
from probe.scripts.p04_vrun import TEST_APP_TITLE_ID

DEFAULT_ROWS = ("e5", "e6", "e7a", "e7b", "e8", "e9", "e14", "e16", "e11", "e12", "e19", "e10")
SETTLE_S = 1.0
QUIET_LIMIT_S = 180.0
BANNER_WAIT_S = 3.0


# A process the probe may never `k`, whatever else is true (the hard denylist; review B3 of the project plan).
NEVER_KILL = frozenset({"fs", "pm", "sm", "am", "loader", "pxi", "nwm", "hid", "rosalina", "ns", "menu", "ptm", "gsp",
                        "ac", "ro", "dsp", "cfg", "mcu", "ps", "spi", "i2c", "ir", "cdc", "csnd", "dlp", "mic", "nim",
                        "nfc", "boss", "friends", "act", "ssl", "socket", "http", "ndm", "news", "cecd", "cam",
                        "codec", "dmnt", "gpio", "mvd", "l2b", "pdn", "qtm", "sdmmc", "y2r", "err", "home", "gpu",
                        "bcfnt", "pdn", "i2c", "init", "nwm_ext"})
QUIET_FLOOR_MS = 500
SIZE_CAP = 8 * 1024 * 1024


class Fx:
    """What every row needs: sessions, ``vRun``, a guarded ``k``, the optional screenshot macro."""

    def __init__(self, probe: c.Probe):
        self.probe, self.clock = probe, probe.deps.clock
        self.started: dict[str, tuple[int, str]] = {}      # key -> (pid, name) of what THIS run started with vRun
        everything = self.process_names()
        self.never = set(everything)                        # present before the first vRun: never killed
        self.baseline = set(everything) - {c.TEST_APP_NAME}
        self.nav: p08_fbi.Navigator | None = None
        self.last_result = None
        self._build_reason: str | None = None
        self._macro_tried = False
        self._vclient = None

    def vclient(self):
        """The one vFile connection of this run (Luma serves one client per port)."""
        if self._vclient is None:
            self._vclient = self.probe.vfile_client()
        return self._vclient

    # ---- sessions ------------------------------------------------------------------------------------------
    def session(self):
        client = self.probe.rsp()
        client.q_supported()
        client.start_no_ack()
        client.enable_extended()
        return client

    def process_table(self) -> dict[int, str]:
        client = self.session()
        try:
            return dict(client.processes())
        finally:
            self.probe.release(client)

    def process_names(self) -> list[str]:
        return sorted(self.process_table().values())

    def home_idle_now(self) -> set[str]:
        return set(self.process_names()) - {c.TEST_APP_NAME}

    def require_clean(self, row: str, *, test_app_ok: bool = False) -> None:
        """A row's precondition, checked before it sends anything: HOME's idle set and nothing else."""
        names = self.process_names()
        extra = sorted(set(names) - self.baseline - ({c.TEST_APP_NAME} if test_app_ok else set()))
        if extra or (not test_app_ok and c.TEST_APP_NAME in names):
            raise c.StopProbe(f"{row}: precondition not met: {len(extra) + (not test_app_ok and c.TEST_APP_NAME in names)} process(es) "
                              "beyond HOME's idle set are running; close them from HOME (Close) and re-run; "
                              "nothing was sent")

    def alive(self, key: str) -> bool:
        entry = self.started.get(key)
        return bool(entry) and self.process_table().get(entry[0]) == entry[1]

    def forget(self, key: str) -> None:
        self.started.pop(key, None)

    # ---- vRun / k ----------------------------------------------------------------------------------------
    def vrun(self, label: str, title_id: str, *, key: str, keep_client: bool = False) -> dict:
        """``vRun`` once (never retried).  The started process is the ONE new pid after it; zero or several new
        processes stop the probe (nothing to `k` safely)."""
        client = self.session()
        before = dict(client.processes())
        t0 = self.clock.mono()
        reply = client.v_run(title_id)
        out: dict = {"reply": reply.decode(errors="replace")[:8], "accepted": not reply.startswith(b"E"),
                     "vrun_ms": round((self.clock.mono() - t0) * 1000)}
        if out["accepted"]:
            client.cont()
            self.clock.sleep(SETTLE_S)
            new = {pid: n for pid, n in client.processes() if pid not in before}
            out["new_processes"] = len(new)
            if len(new) == 1:
                (pid, name), = new.items()
                self.started[key] = (pid, name)
                out["_name"] = name
            else:
                self.probe.note(f"vrun_{label}", {k: v for k, v in out.items() if not k.startswith("_")})
                self.probe.release(client)
                raise c.StopProbe(f"after vRun there are {len(new)} new processes, not exactly one: no `k` is "
                                  "possible; close what started from HOME and tell Guy")
        if keep_client and out["accepted"]:
            out["_client"] = client
        else:
            self.probe.release(client)
        self.probe.note(f"vrun_{label}", {k: v for k, v in out.items() if not k.startswith("_")})
        return out

    def kill(self, key: str, *, expected_name: str | None = None) -> bool:
        """The guarded ``k``: only the pid this run started, only if its name is the expected one and not on the
        never-kill lists.  A pid that is not listed is UNKNOWN (stop), never "gone"."""
        entry = self.started.get(key)
        if entry is None:
            raise c.StopProbe(f"k refused: '{key}' was not started by this probe run")
        pid, name = entry
        if expected_name is not None and expected_name != name:
            raise c.StopProbe("k refused: the started process is not the expected one")
        if name in self.never or name.lower() in NEVER_KILL:
            raise c.StopProbe("k refused: that process is in HOME's idle set or a system process")
        client = self.session()
        try:
            table = dict(client.processes())
            if pid not in table:
                raise c.StopProbe("UNKNOWN: the started process is not listed any more; no k was sent. Ask Guy "
                                  "what is on screen")
            if table[pid] != name:
                raise c.StopProbe("k refused: that pid now belongs to another process")
            stop = client.v_attach(pid)
            if not stop[:1] in (b"S", b"T"):
                raise c.StopProbe("k not sent: vAttach did not halt the process")
            client.kill()
            self.clock.sleep(SETTLE_S)
            gone = pid not in dict(client.processes())
        finally:
            self.probe.release(client)
        if gone:
            self.forget(key)
        return gone

    def ensure(self, key: str, title_id: str) -> str:
        if self.alive(key):
            return self.started[key][1]
        out = self.vrun(f"{key}_start", title_id, key=key)
        if not out["accepted"]:
            raise c.StopProbe(f"{key} did not start (vRun {out['reply']}); not retried")
        return out["_name"]

    # ---- screenshots (optional: a row works by hand when the macro is not available) ----------------------
    def shoot(self, label: str, context: str, expect: str, *, confirm: str | None = None,
              template: str | None = None, **take) -> bool | None:
        """One macro shot, but never a macro A on a context the census has not cleared: then the shot is taken only
        when ``confirm`` is given and Guy says yes right before it; otherwise the row asks by hand."""
        reason = self.macro_unavailable(context, confirm)
        if reason:
            self.probe.note("shots_unavailable", reason)
            return self.probe.yes(f"(no automatic shot: {reason}) Do you see {expect}?")
        result = self.nav.macro.take(label, **take)
        if not result.ok:
            raise c.StopProbe(f"{label}: macro {result.status}: {result.note}")
        self.last_result = result
        if template:
            self.probe.note(f"{label}_template", p08_fbi.save_local_template(self.probe, result, template))
        return self.probe.yes(f"Shot '{label}' in the run folder: does it show {expect}?")

    def macro_unavailable(self, context: str, confirm: str | None) -> str | None:
        if not self._macro_tried:
            self._macro_tried = True
            try:
                vclient = self.vclient()
                base = c.make_macro(self.probe, vclient, c.AppMemory(None, {}), combo_inert=False,
                                    closed_check=shot.human_closed_check(self.probe.question))
                if len(base.delays_ms) < shot.MIN_SAMPLES_NARROW:
                    raise c.StopProbe("no calibration in this run folder")
                c.confirm_console_combo(self.probe, base.cfg.combo)
                self.nav = p08_fbi.Navigator(self.probe, base)
            except c.StopProbe as why:
                self._build_reason = str(why)
        if self._build_reason:
            return self._build_reason
        if context not in _allowed_contexts(self.probe):
            if confirm and self.probe.yes(confirm):
                return None
            return f"the census did not clear '{context}'"
        return None

    def press(self, *names: str) -> None:
        p08_fbi.Navigator(self.probe, None).press(*names)


def _allowed_contexts(probe: c.Probe) -> set[str]:
    path = probe.run_dir / "p02b_census.json"
    return set(json.loads(path.read_text()).get("allowed_contexts", [])) if path.is_file() else set()


def tcp_banner(probe: c.Probe, port: int) -> dict:
    """Connect to ``port`` on the console and read for a moment: accepted? how many banner bytes?"""
    try:
        sock = probe.deps.connect(probe.host, port, 3.0)
    except OSError:
        return {"accepted": False, "banner_bytes": 0, "waited_s": probe.args.banner_wait}
    try:
        sock.settimeout(probe.args.banner_wait)
        try:
            data = sock.recv(64)
        except (TimeoutError, socket.timeout):
            data = b""
        return {"accepted": True, "banner_bytes": len(data), "starts_220": data.startswith(b"220"),
                "waited_s": probe.args.banner_wait}
    finally:
        sock.close()


def fbi_title(fx: Fx) -> str:
    try:
        return str(runenv.tool_app("fbi")["title_id"])
    except runenv.ConfigError as error:
        raise c.StopProbe(str(error)) from error


def ftpd_title(fx: Fx) -> str:
    try:
        return str(runenv.tool_app("ftpd")["title_id"])
    except runenv.ConfigError as error:
        raise c.StopProbe(str(error)) from error


# ---- the rows -------------------------------------------------------------------------------------------------
def _confirm_screen(fx: Fx, text: str) -> None:
    """A key is sent only after Guy says the screen is the one the row assumes."""
    if not fx.probe.yes(text):
        raise c.StopProbe("the screen is not the expected one; no key was sent")


def e5(fx: Fx) -> None:
    """vRun FBI; time to its main menu; a shot shows the cursor on item 0.  Ends with FBI closed (k)."""
    probe = fx.probe
    probe.note("e5_baseline_home_idle", len(fx.baseline))
    out = fx.vrun("e5_fbi", fbi_title(fx), key="fbi")
    if not out["accepted"]:
        raise c.StopProbe(f"vRun FBI was refused ({out['reply']}); not retried")
    t0 = fx.clock.mono()
    probe.attended("Watch the console. Press Enter the moment FBI's main menu is on screen.")
    probe.note("fbi_ready_ms", round((fx.clock.mono() - t0) * 1000))
    probe.note("fbi_ready_ms_includes_reaction", True)
    probe.note("e5_cursor_on_item_0", fx.shoot("e5-fbi-main", "fbi_main", "FBI's main menu with the cursor on item 0"))
    probe.note("e5_k_gone", fx.kill("fbi"))


def e6(fx: Fx) -> None:
    """vRun the test app while FBI runs.  Ends with both closed."""
    fx.ensure("fbi", fbi_title(fx))
    before = fx.process_names()
    out = fx.vrun("e6_test_app_while_fbi", TEST_APP_TITLE_ID, key="test_app")
    after = fx.process_names()
    fx.probe.note("e6", {"refused": not out["accepted"], "processes_unchanged": before == after,
                         "fbi_still_running": fx.alive("fbi")})
    if out["accepted"]:
        fx.kill("test_app")
    fx.kill("fbi")


def _navigate_to_receive_urls(fx: Fx) -> dict:
    fx.probe.attended("Navigate FBI by hand to Remote Install > Receive URL(s) and leave it there. Press Enter when it shows.")
    return tcp_banner(fx.probe, fx.probe.args.fbi_port)


def _k_and_return(fx: Fx, label: str, state_note: str) -> dict:
    gone = fx.kill("fbi")
    out = fx.vrun(f"{label}_again", fbi_title(fx), key="fbi")
    connect = _navigate_to_receive_urls(fx) if out["accepted"] else {}
    return {"state": state_note, "k_gone": gone, "vrun_after_accepted": out["accepted"],
            "connect_5000": connect, "no_banner": connect.get("accepted") and connect.get("banner_bytes") == 0}


def e7a(fx: Fx) -> None:
    fx.ensure("fbi", fbi_title(fx))
    fx.probe.attended("Leave FBI idle on its main menu (item 0).")
    fx.probe.note("e7a", _k_and_return(fx, "e7a", "idle main menu"))
    fx.kill("fbi")


def e7b(fx: Fx) -> None:
    fx.ensure("fbi", fbi_title(fx))
    fx.probe.attended("Put FBI in Remote Install > Receive URL(s) (port 5000 bound) and leave it. Press Enter.")
    fx.probe.note("e7b", _k_and_return(fx, "e7b", "Receive URL(s) view"))
    fx.kill("fbi")


def e8(fx: Fx) -> None:
    fx.ensure("fbi", fbi_title(fx))
    gone = fx.kill("fbi")
    shows_before = fx.probe.yes("Does HOME show now, BEFORE any press?")
    shows = shows_before
    if not shows_before:
        fx.press("HOME")
        shows = fx.probe.yes("After one HOME press (the probe pressed it): does HOME show?")
    out = fx.vrun("e8_vrun_after_home", fbi_title(fx), key="fbi")
    if out["accepted"]:
        fx.kill("fbi")
    fx.probe.note("e8", {"k_gone": gone, "home_showed_before_any_press": shows_before, "home_shows": shows,
                         "vrun_accepted": out["accepted"]})


def e9(fx: Fx) -> None:
    """The HOME-idle process set: saved under a fresh name in the state folder; compared with this run's start and,
    with --compare-home-idle, with an earlier boot's file (read before anything is written)."""
    now = sorted(fx.home_idle_now())
    result = {"count": len(now), "equal_to_run_start": set(now) == fx.baseline}
    if fx.probe.args.compare_home_idle:
        with open(fx.probe.args.compare_home_idle) as handle:
            other = json.load(handle)["processes"]
        result["equal_to_earlier_boot_set"] = sorted(other) == now
    folder = runenv.state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target, n = folder / f"home_idle-{runenv.utc_stamp()}.json", 0
    while target.exists():
        n += 1
        target = folder / f"home_idle-{runenv.utc_stamp()}-{n}.json"
    target.write_text(json.dumps({"processes": now}))
    result["saved_as"] = target.name
    fx.probe.note("e9", result)
    fx.probe.deps.say(f"\n    HOME-idle set saved: {target}  (pass it as --compare-home-idle at the next boot)")


def e14(fx: Fx) -> None:
    out = fx.vrun("e14_fbi", fbi_title(fx), key="fbi")
    if not out["accepted"]:
        raise c.StopProbe(f"vRun FBI was refused ({out['reply']}); not retried")
    fx.probe.attended("FBI's main menu should be showing. Read its version (shown on the screen).")
    version = fx.probe.question("FBI's version text:")
    _confirm_screen(fx, "FBI's main menu is on screen (a B is about to be pressed)?")
    fx.press("B")
    nothing = fx.probe.yes("After one B on the main menu: nothing happened?")
    no_prompt = fx.probe.yes("FBI showed no start-up prompt?")
    fx.probe.note("e14", {"fbi_version": version, "b_did_nothing": nothing, "no_startup_prompt": no_prompt})
    fx.kill("fbi")


def e16(fx: Fx) -> None:
    title = ftpd_title(fx)
    banners, gone = [], None
    for round_no in (1, 2):
        out = fx.vrun(f"e16_ftpd_{round_no}", title, key="ftpd")
        if not out["accepted"]:
            raise c.StopProbe(f"vRun ftpd was refused ({out['reply']}); not retried")
        fx.clock.sleep(SETTLE_S)
        banners.append(tcp_banner(fx.probe, fx.probe.args.ftp_port))
        if round_no == 1:
            gone = fx.kill("ftpd")
    fx.kill("ftpd")
    fx.probe.note("e16", {"banner_first": banners[0].get("starts_220"), "k_gone": gone,
                          "banner_again": banners[1].get("starts_220")})


def _g_frame_pair(fx: Fx, mem: c.AppMemory) -> dict:
    try:
        first = mem.g_frame()
        fx.clock.sleep(SETTLE_S)
        second = mem.g_frame()
        return {"advanced": second != first}
    except Exception as error:
        return {"advanced": None, "unreadable": repr(error)[:80]}


def _test_app_running(fx: Fx):
    out = fx.vrun("test_app", TEST_APP_TITLE_ID, key="test_app", keep_client=True)
    if not out["accepted"]:
        raise c.StopProbe(f"vRun of the test app was refused ({out['reply']}); not retried")
    return out["_client"], c.AppMemory(out["_client"], fx.probe.symbols())


def _closed_by_guy(fx: Fx, key: str) -> bool:
    """Guy closed it from HOME; if the process is still listed it is stuck and (R7) only then `k`."""
    if fx.alive(key):
        fx.probe.note(f"{key}_stuck_after_home_close", True)
        fx.kill(key)
        return False
    fx.forget(key)
    return True


def e11(fx: Fx) -> None:
    """HOME in a vRun'd test app and a vRun'd FBI: HOME shows; g_frame stops while suspended; resume; Guy closes."""
    probe = fx.probe
    client, mem = _test_app_running(fx)
    try:
        before = _g_frame_pair(fx, mem)
        fx.press("HOME")
        shows = probe.yes("After the HOME press: does HOME show?")
        suspended = _g_frame_pair(fx, mem)
        probe.attended("Resume the test app from HOME (tap it), then press Enter.")
        resumed = _g_frame_pair(fx, mem)
    finally:
        probe.release(client)
    probe.attended("Close the test app from HOME yourself (Guy), then press Enter.")
    app_gone = _closed_by_guy(fx, "test_app")
    probe.note("e11_test_app", {"before": before, "home_shows": shows, "frame_advances_while_suspended": suspended,
                                "after_resume": resumed, "closed_from_home": app_gone})
    fx.ensure("fbi", fbi_title(fx))
    fx.press("HOME")
    fbi_home = probe.yes("FBI is running: after the HOME press does HOME show?")
    probe.attended("Resume FBI from HOME, then close it from HOME yourself (Guy), then press Enter.")
    probe.note("e11_fbi", {"home_shows": fbi_home, "closed_from_home": _closed_by_guy(fx, "fbi")})


def e12(fx: Fx) -> None:
    """The Phase 2 order: menu open over FBI, k FBI, vRun the test app, g_frame twice; close the menu; twice again."""
    probe = fx.probe
    fx.ensure("fbi", fbi_title(fx))
    probe.attended("Open the Rosalina menu over FBI and leave it open. Press Enter.")
    killed = fx.kill("fbi")
    client, mem = _test_app_running(fx)
    try:
        while_open = _g_frame_pair(fx, mem)
        probe.attended("Close the Rosalina menu. Press Enter.")
        after = _g_frame_pair(fx, mem)
    finally:
        probe.release(client)
    fx.kill("test_app")
    probe.note("e12", {"k_fbi_gone": killed, "frame_while_menu_open": while_open, "frame_after_menu_closed": after})


def e19(fx: Fx) -> None:
    """The open Rosalina main level: L, R and Y each pressed once; a shot after each shows what changed."""
    probe = fx.probe
    probe.attended("Launch the test app from HOME, leave it in the foreground. Press Enter.")
    keys = {}
    for key in ("L", "R", "Y"):
        probe.attended(f"Open the Rosalina menu on its MAIN level (cursor on its first item) for key {key}. Press Enter.")
        _confirm_screen(fx, "The Rosalina menu is open on screen at its main level (the macro skips the combo)?")
        fx.shoot(f"e19-{key}", "test_app", "the Rosalina result", pre_keys=(key,), menu_open=True)
        keys[key] = probe.yes(f"Did the cursor or the screen change after {key} (compare with the shot)?")
    probe.attended("Close the test app from HOME yourself (Guy), then press Enter.")
    if c.TEST_APP_NAME in fx.process_names():
        raise c.StopProbe("the test app is still running: close it from HOME before the next row")
    inert = [k for k, changed in keys.items() if not changed]
    probe.note("menu_inert_keys", {"keys": inert, "changed": keys})


# ---- E10: the local-only app -----------------------------------------------------------------------------------
def _l_app_files(manifest: dict) -> list[str]:
    return [*manifest.get("saves", []), *manifest.get("backup", [])]


def _hash_live(vfile, files: list[str]) -> list[str]:
    return [hashlib.sha1(vfile.read_file(p)).hexdigest() if vfile.exists(p) else "-" for p in files]


def _copy_sha1s(copy: dict) -> list[str]:
    return [r.get("sha1_a", "-") if r["present"] else "-" for r in copy["files"]]


def verify_copy(fx: Fx, manifest: dict, copy: dict) -> None:
    """Right before a launch: E17's copy is this manifest's, still on disk with its SHA-1, and the live files still
    match it.  Any mismatch stops with no launch."""
    probe = fx.probe
    if copy.get("manifest") != probe.args.l_app:
        raise c.StopProbe("E17's copy belongs to another manifest; no launch")
    files = _l_app_files(manifest)
    if len(copy["files"]) != len(files):
        raise c.StopProbe("E17's copy does not match the manifest's file list; no launch")
    for row in copy["files"]:
        if row["present"]:
            path = probe.run_dir / "copies" / f"file-{row['file']:02d}.bin"
            if not path.is_file() or hashlib.sha1(path.read_bytes()).hexdigest() != row["sha1_a"]:
                raise c.StopProbe("a copy file is missing or changed since E17; no launch")
    if _hash_live(fx.vclient().vfile, files) != _copy_sha1s(copy):
        raise c.StopProbe("the live save or backup files differ from E17's copy (played or synced since?); "
                          "run E17 again; no launch")


def l_app_pass(fx: Fx, manifest: dict, copy: dict, *, close: str) -> dict:
    probe = fx.probe
    name, files = str(manifest["process_name"]), _l_app_files(manifest)
    transient = list(manifest.get("transient", []))
    quiet_ms = max(QUIET_FLOOR_MS, int(manifest.get("quiet_ms", 2000)))
    vfile = fx.vclient().vfile
    verify_copy(fx, manifest, copy)                                   # F4: before anything starts
    t0 = fx.clock.mono()
    out = fx.vrun(f"e10_l_app_{close}", str(manifest["title_id"]), key="lapp")
    if not out["accepted"]:
        raise c.StopProbe(f"vRun of the local-only app was refused ({out['reply']}); not retried")
    if out["_name"] != name:                                          # F3: the process is not the manifest's
        if out["_name"] in fx.never or out["_name"].lower() in NEVER_KILL:
            raise c.StopProbe("the started process is not the manifest's and is not killable; tell Guy")
        fx.kill("lapp")
        raise c.StopProbe("the started process does not match the manifest's process name; it was closed with k")
    probe.attended("Watch the local-only app. Press Enter the moment its first screen shows.")
    boot_ms = round((fx.clock.mono() - t0) * 1000)
    t_screen = fx.clock.mono()
    last, quiet = _hash_live(vfile, files), None
    while fx.clock.mono() - t_screen < QUIET_LIMIT_S:
        fx.clock.sleep(quiet_ms / 1000)
        now = _hash_live(vfile, files)
        busy = transient and any(vfile.exists_many(transient))
        if now == last and not busy:
            quiet = round((fx.clock.mono() - t_screen) * 1000)
            break
        last = now
    if quiet is None:
        raise c.StopProbe("NOT_QUIET: the local-only app's files never settled; close it by hand from HOME")
    if close == "k":
        gone = fx.kill("lapp")
    else:
        probe.attended("Close the local-only app from HOME > Close yourself (Guy), then press Enter.")
        gone = _closed_by_guy(fx, "lapp")
    probe.attended("HOME should be in front. Press Enter.")
    home = probe.yes("HOME shows?")
    set_back = set(fx.home_idle_now()) == fx.baseline
    transient_absent = not (transient and any(vfile.exists_many(transient)))
    client, mem = _test_app_running(fx)
    try:
        frame = _g_frame_pair(fx, mem)
    finally:
        probe.release(client)
    fx.kill("test_app")
    unchanged = _hash_live(vfile, files) == _copy_sha1s(copy)
    return {"close": close, "boot_ms": boot_ms, "quiet_ms": quiet, "closed": gone, "home_shows": home,
            "process_set_back_to_home_idle": set_back, "transient_absent_after_close": transient_absent,
            "test_app_frame": frame, "files_unchanged": unchanged}


def e10(fx: Fx) -> None:
    """The local-only app's boot, quiet point and k (and, with --l-app-home-close, the HOME > Close path)."""
    probe = fx.probe
    try:
        manifest = runenv.load_local_manifest(probe.args.l_app) if probe.args.l_app else None
    except runenv.ConfigError as error:
        probe.note("e10", f"skipped: {error}")
        return
    if manifest is None:
        probe.note("e10", "skipped: no --l-app manifest name")
        return
    copy_path = probe.run_dir / "p2_ranged_copy.json"
    copy = json.loads(copy_path.read_text()) if copy_path.is_file() else {}
    if not copy.get("all_pass"):
        probe.note("e10", "skipped: E17's ranged copy has not passed in this run folder")
        return
    if not str(manifest.get("process_name") or ""):
        probe.note("e10", "skipped: the manifest names no process")
        return
    passes = [l_app_pass(fx, manifest, copy, close="k")]
    if probe.args.l_app_home_close:
        passes.append(l_app_pass(fx, manifest, copy, close="home"))
    first = passes[0]
    probe.note("e10", {**first, "passes": passes})


# ---- the install group: E13 + E7c + E15 around one throttled Yes install ---------------------------------------------
def install_group(fx: Fx) -> None:
    probe, args = fx.probe, fx.probe.args
    if not args.cia or not args.lan_addr:
        raise c.StopProbe("--cia and --lan-addr are required for the install group (checked before any input)")
    fx.ensure("fbi", fbi_title(fx))
    probe.attended("Put FBI in Remote Install > Receive URL(s). Do not touch it afterwards.")
    _confirm_screen(fx, "Receive URL(s) is on screen (an A is about to be pressed)?")
    fx.press("A")                                                    # E13: an A in Receive URL(s) before the push
    probe.note("e13_a_before_push_changed_nothing", probe.yes("After that A: nothing changed on the screen?"))
    clock = fx.clock
    with p08_fbi.push_session(probe, throttle_s=args.throttle_s) as (served, held, _wall):
        clock.sleep(args.prompt_wait)
        fx.shoot("install-group-prompt", "fbi_install_prompt", "'Install from the received URL(s)?'")
        probe.attended("Answer YES on the console now. The probe sends no key until the install is under way.")
        pressed = {"done": False}

        def a_in_installing() -> None:
            fx.press("A")
            pressed["done"] = True

        outcome = p08_fbi.await_install(probe, served, held, on_installing=a_in_installing)
        numbers = p08_fbi.install_numbers(served, held, held.t_push)
    probe.note("e13_install", {**numbers, "a_in_installing_sent": pressed["done"],
                               "install_completed": bool(outcome["ack"]) and served.complete})
    if not outcome["ack"] or not served.complete:
        raise c.StopProbe("the install did not complete; no B was sent")
    probe.attended("FBI shows its notify after the install. Do NOT dismiss it.")
    # E7c / S4: FBI's own notify is the install proof (R6 = no code reads).  A shot of it feeds the local
    # success/failure templates; the notify is not a census context, so Guy confirms the macro's A first.
    fx.shoot("e7c-notify", "fbi_install_notify", "FBI's install notify (success or failure)",
             confirm="The install notify is not a census-cleared screen; the macro presses A on it. Send the macro?",
             template="fbi_install_notify")
    probe.note("e7c_notify_kind", probe.question("The notify reads: success / failure / other?"))
    if args.last_request_path:                                       # E15: exists on the path, no listing
        probe.note("e15_last_request_file_exists", fx.vclient().vfile.exists(args.last_request_path))
    probe.note("e7c", _k_and_return(fx, "e7c", "install notify"))
    probe.attended("FBI is in Receive URL(s). Open the Rosalina menu over it and leave it open. Press Enter.")
    _confirm_screen(fx, "The Rosalina menu is open over Receive URL(s) on screen (the macro skips the combo)?")
    fx.shoot("e13-menu-a", "fbi_receive_url", "a screenshot taken with the menu open", menu_open=True)
    probe.note("e13_menu_a_no_effect", probe.yes("The menu is closed. FBI shows no effect from that A?"))
    fx.kill("fbi")
    client, _mem = _test_app_running(fx)
    try:
        build_ok = None
        if args.expect_build_id:
            tail = fx.vclient().vfile.read_file(BOOT_PATH).decode(errors="replace")
            build_ok = args.expect_build_id in c.last_boot_block(tail)
        probe.note("e7c_test_app", {"build_id_is_the_installed_one": build_ok})
    finally:
        probe.release(client)
    fx.kill("test_app")


BOOT_PATH = "sdmc:/3ds-mcp/testapp/boot.txt"
ROWS = {"e5": e5, "e6": e6, "e7a": e7a, "e7b": e7b, "e8": e8, "e9": e9, "e10": e10, "e11": e11, "e12": e12,
        "e14": e14, "e16": e16, "e19": e19, "install": install_group}
TEST_APP_OPEN_OK = frozenset({"e19"})        # the only row that starts with the test app already open (Guy's launch)


def run(probe: c.Probe) -> None:
    wanted = [x for x in probe.args.rows.split(",") if x]
    unknown = [x for x in wanted if x not in ROWS]
    if unknown:
        raise c.StopProbe(f"unknown row {unknown}; known: {', '.join(ROWS)}")
    fx = Fx(probe)
    probe.note("rows", wanted)
    probe.note("home_idle_at_start", len(fx.baseline))
    for row in wanted:
        fx.require_clean(row, test_app_ok=row in TEST_APP_OPEN_OK)      # the precondition, before anything is sent
        probe.note(f"row_{row}_started", True)
        ROWS[row](fx)
        probe.note(f"row_{row}_done", True)


def add_args(parser) -> None:
    parser.add_argument("--rows", default=",".join(DEFAULT_ROWS))
    parser.add_argument("--fbi-port", type=int, default=fbipush.FBI_PORT)
    parser.add_argument("--ftp-port", type=int, default=c.FTP_PORT)
    parser.add_argument("--banner-wait", type=float, default=BANNER_WAIT_S)
    parser.add_argument("--compare-home-idle", help="a home_idle-*.json from an earlier boot (E9)")
    parser.add_argument("--l-app", help="name of the local-only app's manifest in the state folder (E10)")
    parser.add_argument("--l-app-home-close", action="store_true",
                        help="E10: a second pass closing the app from HOME > Close by hand")
    parser.add_argument("--cia", help="install group: the test app CIA to serve")
    parser.add_argument("--lan-addr", help="install group: this machine's LAN address to bind to")
    parser.add_argument("--throttle-s", type=p08_fbi.bounded_throttle, default=12.0,
                        help="install group: spread the CIA over this many seconds (0 to 60)")
    parser.add_argument("--prompt-wait", type=float, default=p08_fbi.PROMPT_WAIT_S)
    parser.add_argument("--last-request-path", help="install group (E15): the path lane B2's reading names")
    parser.add_argument("--expect-build-id", help="install group (E7c): the build id just installed")


def result_name(argv: list[str] | None) -> str:
    """One result file per row selection: a later run (the install group) must not overwrite an earlier one."""
    rows = argv[argv.index("--rows") + 1] if argv and "--rows" in argv else ""
    return "p2_effects-" + rows.replace(",", "_") if rows else "p2_effects"


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe(result_name(argv), run, argv, deps, __doc__.splitlines()[0], add_args)


if __name__ == "__main__":
    raise SystemExit(main())
