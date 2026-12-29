"""FTP-F3 part a, step 4: the put over FTP and the finding out, on the loopback model of ftpd, with no tool and no gate
(FTP-PLAN section 6: T11 put rows, T12 to T17, T24 to T26). One 300 KiB random file serves every row: it is longer than ftpd's
256 KiB write buffer, so ``lose_tail`` has a tail to lose."""

from __future__ import annotations

import hashlib
import random
import time

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from threeds_mcp.files import ftpput
from threeds_mcp.files.ftpconn import Done, Fault, FtpConn
from threeds_mcp.files.ftpfence import change_fence
from threeds_mcp.files.ftpput import PutEnv, find_out, ftp_put
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.server.results import Reason, ResultClass, refused

NEW = random.Random(11).randbytes(300 * 1024)
OLDB = random.Random(12).randbytes(70 * 1024)
X = "/3ds/app.3dsx"
OLD = X + ftpput.OLD_SUFFIX
TEMP = X + ftpput.TEMP_MARK + "000001"
FILES = LinkFiles(None, Policy(lambda: [], lambda: [], lambda: []))  # type: ignore[arg-type]


def open_to(fake: ModelFtpd, total_s: float = 30.0) -> FtpConn:
    opened = FtpConn.open("127.0.0.1", fake.port, login=None, total_s=total_s)
    assert isinstance(opened, Done), opened
    return opened.value


class Env:
    """A ``PutEnv`` over the model plus the record of marks and of every waited second."""

    def __init__(self, fake: ModelFtpd, *, left=None, pause=None, token=lambda: "000001", fence=None) -> None:
        self.fake = fake
        self.marks: list[str] = []
        self.pauses: list[float] = []
        self.reopened = 0
        self.fenced: list[tuple[str, str, str | None]] = []

        def reopen(total_s: float):
            self.reopened += 1
            return FtpConn.open("127.0.0.1", fake.port, login=None, total_s=total_s)

        def check(op: str, path: str, path2: str | None = None):
            self.fenced.append((op, path, path2))
            return (fence or (lambda *a: change_fence(FILES, *a)))(op, path, path2)

        def wait(seconds: float) -> None:
            self.pauses.append(seconds)
            (pause or (lambda s: time.sleep(0.02)))(seconds)

        self.put_env = PutEnv(reopen=reopen, fence=check, state_sent=lambda: self.marks.append("state_sent"),
                              effect=lambda text: self.marks.append("effect"), left=left, pause=wait, token=token)


def put(fake: ModelFtpd, env: Env | None = None, data: bytes = NEW, path: str = X, conn: FtpConn | None = None):
    env = env or Env(fake)
    conn = conn or open_to(fake)
    try:
        return ftp_put(conn, env.put_env, path, data)
    finally:
        conn.close()


def card(extra: dict[str, bytes] | None = None) -> dict[str, bytes]:
    """The card before a replace: an old file at X, and what else the row needs."""
    return {X: OLDB, **(extra or {})}


def never_ok(result) -> None:
    assert result.cls is not ResultClass.OK, result.text


def names_in(text: str, *names: str) -> None:
    for name in names:
        assert name in text, (name, text)


# ---- T12: the happy path -------------------------------------------------------------------------------------------------------
def test_t12_a_replace_runs_the_steps_in_order_and_leaves_only_the_new_bytes():
    events: list[str] = []
    with ModelFtpd(card(), on_command=lambda verb, arg: events.append(verb)) as fake:
        env = Env(fake)
        events.clear()  # (the opening of the connection is not part of the put)
        result = put(fake, env)
        assert result.cls is ResultClass.OK, result.text
        assert result.data["path"] == X and result.data["size"] == len(NEW) and result.data["replaced"] is True
        assert result.data["sha256"] == hashlib.sha256(NEW).hexdigest() and result.data["route"] == "ftp"
        assert fake.files == {X: NEW}  # no Temp, no Old
        steps = [verb for verb in events if verb not in ("USER", "FEAT", "TYPE", "OPTS", "PASV", "QUIT")]
        # FTPFIX m5: a second look at X and at Old right before step 4 (two MLST) and at Old right before step 7 (one MLST)
        assert steps == ["MLST", "MLST", "STOR", "SIZE", "RETR", "MLST", "MLST", "RNFR", "RNTO", "MLST", "RNFR", "RNTO", "MLST", "MLST", "DELE"]
        targets = [line for line in fake.commands if line.split(" ")[0] in ("STOR", "RNFR", "RNTO", "DELE")]
        assert targets == [f"STOR {TEMP}", f"RNFR {X}", f"RNTO {OLD}", f"RNFR {TEMP}", f"RNTO {X}", f"DELE {OLD}"]
        assert env.marks == ["state_sent", "effect", "effect", "effect"]


def test_t12_a_new_file_looks_again_before_the_rename_and_deletes_nothing():
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = put(fake)
        assert result.cls is ResultClass.OK and result.data["replaced"] is False, result.text
        assert fake.files == {X: NEW}
        steps = [verb for verb in fake.verbs if verb not in ("USER", "FEAT", "TYPE", "OPTS", "PASV", "QUIT")]
        assert steps == ["MLST", "MLST", "STOR", "SIZE", "RETR", "MLST", "RNFR", "RNTO", "MLST"] and "DELE" not in steps


def test_t12_the_marks_come_before_the_commands_they_cover():
    log: list[str] = []
    with ModelFtpd(card(), on_command=lambda verb, arg: log.append(f"cmd:{verb}")) as fake:
        env = Env(fake)
        env.put_env = PutEnv(**{**env.put_env.__dict__, "state_sent": lambda: log.append("state_sent"), "effect": lambda text: log.append("effect")})
        log.clear()
        assert put(fake, env).cls is ResultClass.OK
    assert log.index("state_sent") < log.index("cmd:STOR")
    effects = [i for i, entry in enumerate(log) if entry == "effect"]
    assert len(effects) == 3
    assert log[effects[0] + 1] == "cmd:RNFR" and log[effects[1] + 1] == "cmd:RNFR" and log[effects[2] + 1] == "cmd:DELE"
    assert "cmd:RNFR" not in log[: effects[0]]


# ---- T11 put rows: nothing is sent for a fenced name ---------------------------------------------------------------------------------
FENCED = ["/luma/mcp/x.bin", "/3ds-mcp/probe/x.txt", "/3ds-mcp/kit/req-1.txt", "/luma/kit/journal.txt", "/boot.3dsx", "/3ds/boot.3dsx", "/rootfile.txt",
          "/3ds/boot.txt", "/luma/readme.txt"]


@pytest.mark.parametrize("path", FENCED)
def test_t11_a_fenced_path_is_refused_with_no_path_command(path):
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = put(fake, path=path)
        assert result.cls is ResultClass.REFUSED and result.reason is Reason.PATH_POLICY, result.text
        assert fake.path_commands() == [] and "STOR" not in fake.verbs


def test_t15_outside_the_two_folders_a_put_adds_a_new_file():
    with ModelFtpd({}, {"/roms"}) as fake:
        result = put(fake, path="/roms/game.3dsx")
        assert result.cls is ResultClass.OK, result.text
        assert fake.files == {"/roms/game.3dsx": NEW}


def test_t15_outside_the_two_folders_a_put_never_replaces_a_file():
    with ModelFtpd({"/roms/game.3dsx": OLDB}, {"/roms"}) as fake:
        result = put(fake, path="/roms/game.3dsx")
        assert result.cls is ResultClass.REFUSED and 'route="link"' in result.text, result.text
        assert fake.files == {"/roms/game.3dsx": OLDB} and "STOR" not in fake.verbs and "RNFR" not in fake.verbs


def test_t11_every_name_of_a_put_goes_through_the_fence_before_any_command():
    with ModelFtpd(card()) as fake:
        env = Env(fake)
        sent_before: list[int] = []
        original = env.put_env.fence
        env.put_env = PutEnv(**{**env.put_env.__dict__, "fence": lambda *a: (sent_before.append(len(fake.path_commands())), original(*a))[1]})
        assert put(fake, env).cls is ResultClass.OK
    assert env.fenced == [("write", X, None), ("write", TEMP, None), ("rename", X, OLD), ("rename", TEMP, X), ("delete", OLD, None)]
    assert sent_before == [0] * 5


def test_t11_the_old_or_the_temporary_name_refused_stops_the_put_too():
    with ModelFtpd(card()) as fake:
        env = Env(fake, fence=lambda op, p, p2: refused(Reason.PATH_POLICY, "old name refused") if OLD in (p, p2) else None)
        result = put(fake, env)
        assert result.cls is ResultClass.REFUSED and fake.path_commands() == []


def test_a_put_over_four_mib_is_refused_before_anything_is_sent():
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = put(fake, data=b"x" * (ftpput.FTP_PUT_CAP_BYTES + 1))
        assert result.cls is ResultClass.REFUSED and fake.path_commands() == []


# ---- T13 -----------------------------------------------------------------------------------------------------------------------------
def test_t13_a_stored_file_that_ftpd_says_is_complete_but_is_short_is_caught_by_the_read_back():
    with ModelFtpd(card(), lose_tail=True) as fake:
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "was not touched" in result.text and "copy was removed" in result.text, result.text
        assert fake.files == {X: OLDB}
        assert "RNFR" not in fake.verbs


def test_t13b_a_read_back_of_the_right_length_with_one_changed_byte_is_caught_by_the_hash_alone():
    """The length check cannot see this one: the hash compare is the only guard (it must go red with the hash compare removed)."""
    box: list[ModelFtpd] = []

    def flip(verb: str, arg: str) -> None:
        if verb == "RETR" and arg.endswith(TEMP) and TEMP in box[0].files:
            stored = bytearray(box[0].files[TEMP])
            stored[1234] ^= 0x01
            box[0].files[TEMP] = bytes(stored)

    with ModelFtpd(card(), on_command=flip) as fake:
        box.append(fake)
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "was not touched" in result.text and "copy was removed" in result.text, result.text
        assert fake.files == {X: OLDB}  # X untouched, Temp gone
        assert "RNFR" not in fake.verbs


# ---- T14: ten cuts -------------------------------------------------------------------------------------------------------------------
def at(name: str):
    return lambda arg: arg.endswith(name) and (name != X or not arg.endswith(OLD))


CUTS = [
    # id, existed, cut_at, text it must carry, the card afterwards
    ("stor_data", True, ("STOR", "data", at(TEMP)), "was not touched", {X: OLDB, TEMP: NEW[:50_000]}),
    ("retr_data", True, ("RETR", "data", at(TEMP)), "was not touched", {X: OLDB, TEMP: NEW}),
    ("step4_before", True, ("RNTO", "before", at(OLD)), "is untouched", {X: OLDB}),
    ("step4_after", True, ("RNTO", "after", at(OLD)), "old file is back", {X: OLDB}),
    ("step5_before", True, ("RNTO", "before", lambda a: a.endswith(X) and not a.endswith(OLD)), "old file is back", {X: OLDB}),
    ("step5_after", True, ("RNTO", "after", lambda a: a.endswith(X) and not a.endswith(OLD)), "old copy is still at", {X: NEW, OLD: OLDB}),
    ("new_step5_before", False, ("RNTO", "before", at(X)), "nothing is at", {}),
    ("new_step5_after", False, ("RNTO", "after", at(X)), "the new file is in place", {X: NEW}),
    ("step7_before", True, ("DELE", "before", at(OLD)), "old copy is still at", {X: NEW, OLD: OLDB}),
    ("step7_after", True, ("DELE", "after", at(OLD)), "old copy is gone", {X: NEW}),
]


@pytest.mark.parametrize("name,existed,cut,text,after", CUTS, ids=[c[0] for c in CUTS])
def test_t14_a_cut_anywhere_ends_in_a_named_state_and_never_in_ok(name, existed, cut, text, after):
    with ModelFtpd(card() if existed else {}, {"/3ds"}, cut_at=cut, cut_bytes=50_000) as fake:
        env = Env(fake)
        result = put(fake, env)
        never_ok(result)
        assert result.cls is ResultClass.FAILED and text in result.text, result.text
        assert fake.files == after, sorted(fake.files)
        for left_over in (OLD, TEMP):  # a file left behind is named in the text
            if left_over in after:
                assert left_over in result.text, result.text
        assert env.reopened <= 1  # a put opens at most two connections


def test_t14_the_text_of_a_cut_in_store_and_read_back_names_the_copy():
    with ModelFtpd(card(), cut_at=("STOR", "data", at(TEMP)), cut_bytes=50_000) as fake:
        names_in(put(fake).text, TEMP)
    with ModelFtpd(card(), cut_at=("RETR", "data", at(TEMP))) as fake:
        names_in(put(fake).text, TEMP)


# ---- T15 -----------------------------------------------------------------------------------------------------------------------------
def test_t15_a_cut_after_the_first_rename_with_no_way_to_reconnect_is_unknown_and_names_all_three_names():
    with ModelFtpd(card(), cut_at=("RNTO", "after", at(OLD)), refuse_reconnect=True) as fake:
        env = Env(fake)
        result = put(fake, env)
        assert result.cls is ResultClass.UNKNOWN and result.reason is Reason.FTP_UNSETTLED, result.text
        names_in(result.text, X, TEMP, OLD)
        assert fake.files == {OLD: OLDB, TEMP: NEW}  # nothing was lost, only unproven
        assert env.pauses == []  # no look was made, so no wait


# ---- T16 -----------------------------------------------------------------------------------------------------------------------------
def test_t16_a_command_that_takes_effect_between_the_two_looks_is_unknown_and_no_rename_back_is_sent():
    delay = 3.0 + 1.2  # ftpconn.CHANGE_WAIT_S for the lost answer, then 1.2 s: after the first look, before the second
    with ModelFtpd(card(), late_command=("RNTO", delay, lambda a: a.endswith(X) and not a.endswith(OLD))) as fake:
        def wait_for_the_late_command(seconds: float) -> None:  # the second look comes only after the late rename happened
            deadline = time.monotonic() + 8
            while TEMP in fake.files and time.monotonic() < deadline:
                time.sleep(0.02)

        env = Env(fake, pause=wait_for_the_late_command)
        result = put(fake, env)
        assert result.cls is ResultClass.UNKNOWN and result.reason is Reason.FTP_UNSETTLED, result.text
        names_in(result.text, X, TEMP, OLD)
        assert fake.verbs.count("RNFR") == 2  # steps 4 and 5; no way back
        assert fake.files == {X: NEW, OLD: OLDB}


def test_the_finding_out_waits_between_two_looks_and_both_must_agree():
    with ModelFtpd({X: OLDB, TEMP: NEW}) as fake:
        env = Env(fake)
        conn = open_to(fake)
        rows = [("any", lambda looks: True)]
        found = find_out(conn, env.put_env, (X, TEMP, OLD), rows)
        assert found is not None and found.row == "any" and env.pauses == [ftpput.LOOK_GAP_S]
        looked = [line for line in fake.commands if line.startswith("MLST")]
        assert len(looked) == 6  # three names, twice
        found.conn.close()


def test_the_finding_out_with_a_row_table_that_matches_nothing_is_none_and_opens_one_connection_only():
    with ModelFtpd(card()) as fake:
        env = Env(fake)
        assert find_out(open_to(fake), env.put_env, (X,), [("never", lambda looks: False)]) is None
        assert fake.connections == 2 and env.reopened == 1


# ---- T17 -----------------------------------------------------------------------------------------------------------------------------
def test_t17_an_old_copy_with_x_there_is_refused_and_no_stor_is_sent():
    with ModelFtpd(card({OLD: b"older"})) as fake:
        result = put(fake)
        assert result.cls is ResultClass.REFUSED and "n3ds_rm" in result.text and OLD in result.text, result.text
        assert "STOR" not in fake.verbs and fake.files == card({OLD: b"older"})


def test_t17_an_old_copy_with_x_missing_is_refused_with_its_own_words():
    with ModelFtpd({OLD: OLDB}, {"/3ds"}) as fake:
        result = put(fake)
        assert result.cls is ResultClass.REFUSED and "n3ds_rename" in result.text and "stopped half way" in result.text, result.text
        assert "STOR" not in fake.verbs and fake.files == {OLD: OLDB}


def test_a_folder_at_x_is_refused():
    with ModelFtpd({}, {"/3ds", X}) as fake:
        result = put(fake)
        assert result.cls is ResultClass.REFUSED and "folder" in result.text and "STOR" not in fake.verbs


# ---- T24 -----------------------------------------------------------------------------------------------------------------------------
def test_t24_a_550_on_the_first_rename_leaves_x_untouched_and_removes_the_copy():
    with ModelFtpd(card(), fail_at=[("RNTO", 550, at(OLD))]) as fake:
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "is untouched" in result.text, result.text
        assert fake.files == {X: OLDB}


def test_t24_a_550_on_the_second_rename_puts_the_old_file_back():
    with ModelFtpd(card(), fail_at=[("RNTO", 550, lambda a: a.endswith(X) and not a.endswith(OLD))]) as fake:
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "old file is back" in result.text, result.text
        assert fake.files == {X: OLDB}


def test_t24_a_550_on_the_second_rename_and_on_the_way_back_is_unknown_with_the_rename_to_type():
    rule = ("RNTO", 550, lambda a: a.endswith(X) and not a.endswith(OLD))
    with ModelFtpd(card(), fail_at=[rule, rule]) as fake:
        result = put(fake)
        assert result.cls is ResultClass.UNKNOWN and result.reason is Reason.FTP_UNSETTLED, result.text
        assert f"the old file is at {OLD}; rename it to {X}" in result.text
        assert fake.files == {OLD: OLDB, TEMP: NEW}


# ---- T25 -----------------------------------------------------------------------------------------------------------------------------
def test_t25_a_second_put_after_a_cut_one_uses_its_own_temporary_name_and_the_old_tail_does_not_hurt():
    with ModelFtpd(card(), cut_at=("STOR", "data"), cut_bytes=50_000) as fake:
        first = put(fake, Env(fake, token=ftpput_token()))
        assert first.cls is ResultClass.FAILED and "was not touched" in first.text
        second = put(fake, Env(fake, token=ftpput_token()), data=NEW[::-1])
        assert second.cls is ResultClass.OK, second.text
        fake.release_tail()  # the old session now writes the rest of the first put's data
        assert fake.files[X] == NEW[::-1]
        stors = [line for line in fake.commands if line.startswith("STOR ")]
        assert len(stors) == 2 and stors[0] != stors[1]
        assert all(name.startswith(X + ftpput.TEMP_MARK) for name in (s.split(" ", 1)[1] for s in stors))


def ftpput_token():
    """The real source of Temp's hex characters (not the tests' fixed one)."""
    return PutEnv.__dataclass_fields__["token"].default


# ---- T26 -----------------------------------------------------------------------------------------------------------------------------
def test_t26_with_eleven_seconds_left_at_the_swap_the_put_ends_failed_deadline_and_removes_its_copy():
    with ModelFtpd(card()) as fake:
        result = put(fake, Env(fake, left=lambda: 11.0))
        assert result.cls is ResultClass.FAILED and result.reason is Reason.DEADLINE and "was not touched" in result.text, result.text
        assert fake.files == {X: OLDB} and "RNFR" not in fake.verbs


def test_t26_a_new_file_with_too_little_time_is_not_begun_either():
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = put(fake, Env(fake, left=lambda: 11.0))
        assert result.reason is Reason.DEADLINE and fake.files == {} and "RNFR" not in fake.verbs


def test_t26_twelve_seconds_left_is_enough():
    with ModelFtpd(card()) as fake:
        assert put(fake, Env(fake, left=lambda: 12.0)).cls is ResultClass.OK


def test_t26_a_stranger_at_x_after_the_first_rename_is_left_alone_and_the_old_file_and_the_copy_stay():
    stranger = b"somebody else's file"
    state = {"renamed": False, "planted": False}

    def on_command(verb: str, arg: str) -> None:
        if verb == "RNTO" and arg.endswith(OLD):
            state["renamed"] = True
        elif verb == "MLST" and state["renamed"] and not state["planted"] and arg.endswith(X):
            state["planted"] = True
            fake.files[X] = stranger  # (between the rename and the look at X)

    with ModelFtpd(card(), on_command=on_command) as fake:
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "another program made" in result.text, result.text
        names_in(result.text, OLD, TEMP)
        assert fake.files == {X: stranger, OLD: OLDB, TEMP: NEW}
        assert fake.verbs.count("RNFR") == 1  # no second rename, and nothing deleted


def test_t26_a_stranger_at_a_new_files_name_removes_the_copy_and_touches_nothing_else():
    stranger = b"somebody else's file"
    state = {"planted": False}

    def on_command(verb: str, arg: str) -> None:
        if verb == "MLST" and not state["planted"] and arg.endswith(X) and any(line.startswith("RETR") for line in fake.commands):
            state["planted"] = True
            fake.files[X] = stranger

    with ModelFtpd({}, {"/3ds"}, on_command=on_command) as fake:
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "another program made" in result.text, result.text
        assert fake.files == {X: stranger} and "RNFR" not in fake.verbs


# ---- the table of known states, the rows that no cut reaches -----------------------------------------------------------------------------
def plant_after_the_cut(fake_box: list, cut_verb: str, where) -> callable:
    """An ``on_command`` that puts a stranger's file at X on the first look at X after the cut command arrived."""
    state = {"cut": False, "planted": False}

    def on_command(verb: str, arg: str) -> None:
        if verb == cut_verb and where(arg):
            state["cut"] = True
        elif verb == "MLST" and state["cut"] and not state["planted"] and arg.endswith(X):
            state["planted"] = True
            fake_box[0].files[X] = b"somebody else's file"

    return on_command


def test_a_stranger_found_by_the_finding_out_is_left_alone_and_the_old_file_and_the_copy_stay():
    box: list = []
    with ModelFtpd(card(), cut_at=("RNTO", "after", at(OLD)), on_command=plant_after_the_cut(box, "RNTO", at(OLD))) as fake:
        box.append(fake)
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "another file appeared" in result.text, result.text
        names_in(result.text, OLD, TEMP)
        assert fake.files == {X: b"somebody else's file", OLD: OLDB, TEMP: NEW}
        assert fake.verbs.count("RNFR") == 1


def test_a_stranger_found_by_the_finding_out_for_a_new_file_costs_only_the_copy():
    box: list = []
    cut = lambda a: a.endswith(X) and not a.endswith(OLD)  # noqa: E731
    with ModelFtpd({}, {"/3ds"}, cut_at=("RNTO", "before", cut), on_command=plant_after_the_cut(box, "RNTO", cut)) as fake:
        box.append(fake)
        result = put(fake)
        assert result.cls is ResultClass.FAILED and "another file appeared" in result.text, result.text
        assert fake.files == {X: b"somebody else's file"}


def test_the_stranger_row_is_recognised_by_its_looks():
    from threeds_mcp.files.ftpconn import Entry
    from threeds_mcp.files.ftpput import BytesSource, _Put

    with ModelFtpd(card()) as fake:
        conn = open_to(fake)
        put_state = _Put(conn, Env(fake).put_env, X, BytesSource(NEW))
        put_state.existed, put_state.old_size = True, len(OLDB)
        some = Entry("x", False, 5)
        assert put_state.state({X: some, TEMP: some, OLD: some}) == "stranger"
        assert put_state.state({X: Entry("x", False, len(OLDB)), TEMP: some, OLD: None}) == "untouched"
        assert put_state.state({X: Entry("x", True), TEMP: some, OLD: None}) is None  # a folder at X is no known state
        assert put_state.state({X: Entry("x", False, len(NEW)), TEMP: some, OLD: None}) is None
        conn.close()


# ---- the runner's reopen -------------------------------------------------------------------------------------------------------
def test_the_runner_opens_one_more_connection_with_its_own_deadline():
    from threeds_mcp.server.ftprun import FtpRunner
    from threeds_mcp.server.routing import FtpLook, RouteTable

    with ModelFtpd(card()) as fake:
        table = RouteTable(lambda: None, lambda: 0.0)
        runner = FtpRunner("127.0.0.1", fake.port, FtpLook(time.monotonic), table, login=None)
        opened = runner.reopen(5.0)
        assert isinstance(opened, Done) and opened.value.remaining() <= 5.0
        opened.value.close()
    with ModelFtpd(card(), refuse_reconnect=True) as fake:
        first = FtpConn.open("127.0.0.1", fake.port, login=None)
        runner = FtpRunner("127.0.0.1", fake.port, FtpLook(time.monotonic), RouteTable(lambda: None, lambda: 0.0), login=None)
        assert isinstance(first, Done) and isinstance(runner.reopen(5.0), Fault)
        first.value.close()
