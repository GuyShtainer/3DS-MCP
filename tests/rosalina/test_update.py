"""M6d: `3ds-mcp rosalina update` against a scripted console that stages a file the way the real one does (the same checks as
cmd_fs.c upd_verify), and what `rosalina check` reports for a swap cut at each step. Throwaway key, loopback only."""

import hashlib
import io
import re
from pathlib import Path

import pytest

from tests.link.waitclock import WaitClock
from tests.link.scripted import ScriptedConsole, status_payload
from tests.rosalina.test_cxi import CAP, make_file
from tests.rosalina.test_install import module, pinned_cap, write_build  # noqa: F401 - pinned_cap is an autouse fixture
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.rosalina import check, cxi, install
from threeds_mcp.rosalina.update import run_update
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE

KEY = bytes(range(90, 122))
ROOT = Path(__file__).resolve().parents[2]


def staged_build(size=0x6000, number=266):
    """A module file. The build number is not inside it (the real CXI is compressed): `write_build(..., build_number=)` carries it."""
    data = bytearray(make_file(size))
    data[0x800] = number & 0xFF  # differs per number, so two builds hash differently
    return bytes(data)


class Staging:
    """The console's side of SELF_UPDATE: it keeps what it was sent, then runs the read-back checks of the console core."""

    def __init__(self, *, drop_at_data=False, lose_end_reply=False, op_state=None, corrupt=False, running=0, after="match",
                 err_code=None, err_detail=0):
        self.size = self.sha = self.build = None
        self.begin_len = 0
        self.data = bytearray()
        self.types: list[int] = []
        self.drop_at_data, self.lose_end_reply, self.op_state, self.corrupt = drop_at_data, lose_end_reply, op_state, corrupt
        self.staged: bytes | None = None
        self.deleted = False
        self.err_detail = err_detail
        self.running, self.after, self.err_code = running, after, err_code  # after: match | none | other | fail
        self.status_calls = 0

    def scenario(self, conn):
        def status(c, f):
            self.status_calls += 1
            if self.staged is None:  # before the stage: what the console shows now
                c.ok(status_payload(boot=5, tail={"running_title": self.running}))
            elif self.after == "fail":
                raise ConnectionError
            elif self.after == "none":
                c.ok(status_payload(boot=5, tail={"staged_update": 0}))
            else:
                sha4 = self.staged_sha[:4] if self.after == "match" else b"\xde\xad\xbe\xef"
                c.ok(status_payload(boot=5, tail={"staged_update": 1, "staged_sha4": sha4}))

        def begin(c, f):
            self.types.append(f.type)
            if self.err_code is not None:
                c.err(self.err_code, self.err_detail)
                return
            self.size = int.from_bytes(f.payload[16:24], "little")
            self.sha = f.payload[24:56]
            self.begin_len = len(f.payload)
            self.build = int.from_bytes(f.payload[56:60], "little")
            c.ok(bytes(8) + bytes(32))

        def data(c, f):
            self.types.append(f.type)
            self.data += f.payload
            if self.drop_at_data:
                self.deleted = True  # the console deletes a half stage when the connection ends
                raise ConnectionError

        def end(c, f):
            self.types.append(f.type)
            got = bytes(self.data[:-1] + b"\x7f") if self.corrupt else bytes(self.data)
            bad = (hashlib.sha256(got).digest() != self.sha or len(got) != self.size or cxi.problems_bytes(got, CAP))
            if bad:
                self.deleted = True
                c.err(frames.ErrorCode.BAD_MODULE, 8)
            elif self.lose_end_reply:
                self.staged = got
                self.staged_sha = hashlib.sha256(got).digest()
                raise ConnectionError
            else:
                self.staged = got
                self.staged_sha = hashlib.sha256(got).digest()
                c.ok(b"\x01")

        def query(c, f):
            c.ok(bytes([int(self.op_state)]))

        conn.serve({frames.T_STATUS: status, frames.T_SELF_UPDATE: begin, frames.T_DATA: data,
                    frames.T_FS_WRITE_END: end, frames.T_OP_QUERY: query})


def run(console, build_dir, key=KEY):
    out, err = io.StringIO(), io.StringIO()
    target = link.LinkTarget("127.0.0.1", key, console.port) if key else None
    code = run_update(out, err, target=target, build_dir=build_dir,
                      link_factory=lambda t: link.Link(t, clock=WaitClock(200.0), io_timeout=5.0))
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def stage():
    made = []

    def build(**kw):
        model = Staging(**kw)
        console = ScriptedConsole(KEY, model.scenario)
        made.append(console)
        return model, console

    yield build
    for console in made:
        console.stop()


def test_good_build_is_staged_and_prints_the_eight_digits(tmp_path, stage):
    data = staged_build()
    model, console = stage()
    code, out, err = run(console, write_build(tmp_path / "b", data, build_number=266))
    sha = hashlib.sha256(data).hexdigest()
    assert code == 0, err
    assert model.begin_len == 60 and model.build == 266  # S3: the begin frame carries the manifest's number
    assert f"sha {sha[:8]}" in out and "mcp-266" in out and "press A" in out and "nothing is renamed" in out
    assert model.staged == data and model.types[0] == frames.T_SELF_UPDATE and model.types[-1] == frames.T_FS_WRITE_END
    assert frames.T_FS_RENAME not in model.types and frames.T_FS_DELETE not in model.types
    assert not (tmp_path / "st" / PENDING_LATCH_FILE).exists() and KEY.hex() not in out + err


FAKE_TITLE = 0x0004000000F00000  # listed in tools/r14_fake_ids.txt; never a real title id


def test_an_app_running_gets_a_warning_and_the_stage_still_goes_through(tmp_path, stage):
    model, console = stage(running=FAKE_TITLE)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build(), build_number=266))
    assert code == 0 and model.staged is not None, err
    assert "An app is running" in err and "closing System Settings restarts the console" in err and "boot 5" in err
    for text in (out, err):
        assert f"{FAKE_TITLE:X}" not in text.upper() and str(FAKE_TITLE) not in text


def test_no_app_running_prints_no_warning(tmp_path, stage):
    model, console = stage(running=0)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 0 and "An app is running" not in err and "boot 5" in err


def test_ok_text_says_the_stage_lasts_only_until_the_next_restart(tmp_path, stage):
    model, console = stage()
    code, out, err = run(console, write_build(tmp_path / "b", staged_build(), build_number=266))
    sha = hashlib.sha256(staged_build()).hexdigest()[:8]
    assert code == 0 and f'"Update ready: ... sha {sha}"' in out, err
    assert "before the console restarts" in out and "closing System Settings" in out and "Shut the Rosalina menu before staging" in out
    assert model.status_calls >= 2  # at least one before and one after the stage (the link may add its own)


@pytest.mark.parametrize("after", ["none", "other"])
def test_ok_but_the_console_does_not_offer_the_file_now_is_exit_1(tmp_path, stage, after):
    model, console = stage(after=after)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "does not offer the file now (STATUS 113/114)" in err, (out, err)
    assert "Update ready" not in out and not (tmp_path / "st" / PENDING_LATCH_FILE).exists()


def test_ok_and_the_status_after_fails_stays_exit_0_and_says_not_rechecked(tmp_path, stage, isolated_env):
    from threeds_mcp.config import state_dir

    model, console = stage(after="fail")
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 0 and "not re-checked" in err and "Update ready" in out, (out, err)
    assert not (state_dir() / PENDING_LATCH_FILE).exists() and "UNKNOWN" not in err


def test_low_memory_gets_the_close_the_menu_hint_and_other_failures_do_not(tmp_path, stage):
    model, console = stage(err_code=frames.ErrorCode.LOW_MEMORY)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "shut the Rosalina menu" in err and "no arena is taken while it is open" in err, (out, err)
    model, console = stage(err_code=frames.ErrorCode.BUSY)
    code, out, err = run(console, write_build(tmp_path / "c", staged_build()))
    assert code == 1 and "shut the Rosalina menu" not in err


def test_a_trial_in_progress_refuses_the_stage_and_nothing_is_deleted(tmp_path, stage):
    """AU4a a7: ERR TRIAL at SELF_UPDATE: the console kept its module and any earlier stage, so no text may say "deleted"."""
    model, console = stage(err_code=frames.ErrorCode.TRIAL, err_detail=1)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "still being tried on the console" in err and "nothing was replaced" in err, (out, err)
    assert "A keeps this module, X goes back" in err and "deleted" not in err and "UNKNOWN" not in err
    assert not (tmp_path / "st" / PENDING_LATCH_FILE).exists()  # FAILED never latches


def test_a_busy_console_says_try_again_and_an_earlier_stage_is_unchanged(tmp_path, stage):
    model, console = stage(err_code=frames.ErrorCode.BUSY)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "busy with another job" in err and "staged earlier is unchanged" in err and "try again" in err, (out, err)
    assert "deleted" not in err


def test_any_other_console_error_does_not_claim_the_stage_was_deleted(tmp_path, stage):
    model, console = stage(err_code=frames.ErrorCode.NO_SPACE)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "did not stage it (no_space)" in err and "deleted" not in err, (out, err)


def test_the_number_sent_is_the_manifests_and_zero_without_one(tmp_path, stage):
    model, console = stage()
    code, out, err = run(console, write_build(tmp_path / "a", staged_build(), build_number=4242))
    assert code == 0 and model.build == 4242 and "mcp-4242" in out, err
    model, console = stage()
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 0 and model.build == 0 and "this build" in out, err


@pytest.mark.parametrize("name", ["cut", "padded", "mis-titled", "wrong magic", "over cap", "tiny"])
def test_a_bad_file_is_never_sent(tmp_path, stage, name):
    good = make_file()
    data = {
        "cut": make_file(content_units=len(good) // cxi.MEDIA_UNIT + 3),  # the header says more than the file holds
        "padded": make_file(content_units=len(good) // cxi.MEDIA_UNIT - 1),  # the file holds more than the header says
        "mis-titled": make_file(title=b"notrosal"),
        "wrong magic": make_file(magic=b"NCCX"),
        "over cap": make_file(size=CAP + cxi.MEDIA_UNIT),
        "tiny": make_file(size=cxi.TINY_LIMIT),
    }[name]
    model, console = stage()
    code, out, err = run(console, write_build(tmp_path / "b", data))
    assert code == 2 and "nothing was sent" in err, err
    assert console.connections == [] and model.types == []


def test_a_mis_hashed_file_is_never_sent(tmp_path, stage):
    data = staged_build()
    model, console = stage()
    other = staged_build(number=1)
    code, _, err = run(console, write_build(tmp_path / "b", data, manifest_from=other))
    assert code == 2 and "nothing was sent" in err and console.connections == []


def test_the_console_refuses_a_file_that_failed_its_read_back(tmp_path, stage):
    model, console = stage(corrupt=True)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "did not stage it (bad_module)" in err and "deleted" in err, err
    assert model.staged is None and model.deleted and "staged:" not in out
    assert not (tmp_path / "st" / PENDING_LATCH_FILE).exists()  # FAILED never latches


def test_a_connection_that_drops_mid_stage_is_failed_and_the_file_is_gone(tmp_path, stage):
    model, console = stage(drop_at_data=True, op_state=frames.OpState.CANCELLED)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "staged:" not in out, (out, err)
    assert model.staged is None and model.deleted and frames.T_FS_WRITE_END not in model.types
    assert "did not stage it" in err and "UNKNOWN" not in err
    assert "staged file is deleted" in err  # a cut upload: the console removed the half file


def test_a_lost_end_reply_that_the_console_cannot_vouch_for_latches(tmp_path, stage, isolated_env):
    from threeds_mcp.config import state_dir

    model, console = stage(lose_end_reply=True, op_state=frames.OpState.STARTED)
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 1 and "UNKNOWN" in err and "Update ready" in err, (out, err)
    assert (state_dir() / PENDING_LATCH_FILE).exists() and KEY.hex() not in err


def test_no_key_sends_nothing(tmp_path, stage):
    model, console = stage()
    code, _, err = run(console, write_build(tmp_path / "b", staged_build()), key=None)
    assert code == 2 and "pair" in err and console.connections == []


def test_update_is_a_command_line_verb_only():
    """Never an agent tool: no server, tool or route module names the frame or the verb."""
    for folder in ("server", "files"):
        for path in (ROOT / "threeds_mcp" / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "T_SELF_UPDATE" not in text and "self_update" not in text and "rosalina.update" not in text, path


def test_the_console_default_cap_is_the_pinned_cap():
    header = (ROOT / "rosalina-mcp" / "src" / "core" / "cmd_fs.h").read_text(encoding="utf-8")
    default = int(re.search(r"#define MCP_SIZE_CAP (\d+)u", header).group(1))
    assert default == int(cxi.read_pin_values(ROOT / "rosalina-mcp" / "pins.env")["SIZE_CAP"], 0)


# ---- what `rosalina check` reports for a swap stopped at each step (the console's order: delete .bak, rename, rename) ----
def card_after(tmp_path, step):
    card = tmp_path / f"card{step}"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    old, new = make_file(), staged_build()
    if step == 0:  # the swap line is written; nothing moved
        module(card).write_bytes(old)
        module(card, ".new").write_bytes(new)
        module(card, ".bak").write_bytes(b"older")
    elif step == 1:  # the older .bak is gone
        module(card).write_bytes(old)
        module(card, ".new").write_bytes(new)
    elif step == 2:  # the module is the .bak and there is no module (the cut window)
        module(card, ".bak").write_bytes(old)
        module(card, ".new").write_bytes(new)
    else:  # done
        module(card).write_bytes(new)
        module(card, ".bak").write_bytes(old)
    return card


@pytest.mark.parametrize(("step", "cut"), [(0, False), (1, False), (2, True), (3, False)])
def test_check_reports_a_swap_cut_between_the_renames_and_only_then(tmp_path, step, cut):
    out = io.StringIO()
    ok = check.card_report(install.FolderTarget(card_after(tmp_path, step)), out, tmp_path / "nobuild")
    text = out.getvalue()
    assert ("a swap was cut; run the install again" in text) is cut and ok is (not cut)
    if cut:
        assert ok is False and "rosalina.cxi: absent" in text and "rosalina.cxi.new:" in text and "rosalina.cxi.bak:" in text


# ---- SITFIX M3: a set latch or a console held elsewhere stops the plain staging before anything is sent ------------------------
@pytest.mark.parametrize("kind", ["pending", "guard", "unreadable"])
def test_a_set_latch_stops_the_staging_with_no_connection_and_leaves_the_latch_as_it_was(tmp_path, stage, isolated_env, kind):
    from tests.rosalina.test_consolehold import lock_is_free, plant
    from threeds_mcp.config import state_dir

    model, console = stage()
    path = plant(state_dir(), kind)
    before = path.read_bytes()
    code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
    assert code == 2 and "locked after an unclear answer" in err and "Nothing was sent." in err, (out, err)
    assert "rosalina update --settle" in err and "works while it is locked" in err
    assert console.connections == [] and path.read_bytes() == before and "staged:" not in out
    assert sorted(p.name for p in state_dir().glob("latch*.json")) == [path.name] and lock_is_free(state_dir())


def test_a_console_held_elsewhere_stops_the_staging_and_the_holder_keeps_it(tmp_path, stage, isolated_env):
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.machinelock import MachineLock

    model, console = stage()
    other = MachineLock(state_dir())
    assert other.acquire() is None
    try:
        code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
        assert code == 2 and "another session holds the console" in err and console.connections == [], (out, err)
        assert other.held and MachineLock(state_dir()).acquire() is not None
    finally:
        other.release()


@pytest.mark.parametrize("mode", ["staged", "unknown", "ctrl_c"])
def test_the_lock_is_free_after_a_normal_an_unknown_and_an_interrupted_run(tmp_path, stage, isolated_env, mode):
    from tests.rosalina.test_consolehold import lock_is_free
    from threeds_mcp.config import state_dir

    if mode == "ctrl_c":
        class Cut:
            def __enter__(self):
                raise KeyboardInterrupt

            def __exit__(self, *a):
                return False

        model, console = stage()
        code = run_update(io.StringIO(), io.StringIO(), target=link.LinkTarget("127.0.0.1", KEY, console.port),
                          build_dir=write_build(tmp_path / "b", staged_build()), link_factory=lambda t: Cut())
        assert code == 1
    else:
        kw = {"lose_end_reply": True, "op_state": frames.OpState.STARTED} if mode == "unknown" else {}
        model, console = stage(**kw)
        code, out, err = run(console, write_build(tmp_path / "b", staged_build()))
        assert code == (1 if mode == "unknown" else 0), (out, err)
    assert lock_is_free(state_dir())


def test_a_lock_the_caller_holds_is_passed_in_and_the_staging_goes_through(tmp_path, stage, isolated_env):
    """The joined update run holds the console lock when it calls the staging code: that lock is passed in, never taken twice."""
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.machinelock import MachineLock

    model, console = stage()
    mine = MachineLock(state_dir())
    assert mine.acquire() is None
    out, err = io.StringIO(), io.StringIO()
    code = run_update(out, err, target=link.LinkTarget("127.0.0.1", KEY, console.port), build_dir=write_build(tmp_path / "b", staged_build()),
                      link_factory=lambda t: link.Link(t, clock=link.Clock(200.0), io_timeout=5.0), held_lock=mine)
    assert code == 0, err.getvalue()
    assert mine.held and model.staged is not None  # still the caller's
    mine.release()
