"""MC-2: guard protocol 3 (MULTI-CONSOLE 2.6): one engine per console, the host digest, ops that name an id, the clear under latch.lock."""

import json
import multiprocessing
import socket
from pathlib import Path
import threading
import time

import pytest

from threeds_mcp import config
from threeds_mcp.guard import STALL_S, TICK_S, GuardEngine, GuardServer, KeyHandler, Ticker, reasons_text
from threeds_mcp.hostdigest import host_digest
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import press
from threeds_mcp.server import latchfiles
from threeds_mcp.server.latchfiles import clear_entries, read_entries, write_pending
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.facade import GuardStatus
from tests.fakes.guard import FakeGuard
from tests.server_helpers import build
from tests.test_guard_engine import FakeClock, type_keys

HOSTS = {"n1": "192.0.2.1", "n2": "192.0.2.2"}


class Pair:
    """Two consoles on one guard, each with its own recorded sender and its own latch folder; phase 0 so no binding is needed."""

    def __init__(self, tmp_path):
        self.clock = FakeClock()
        self.sent = {"n1": [], "n2": []}
        self.engine = GuardEngine(self.sent["n1"].append, self.clock, lambda: 5000.0, host=HOSTS["n1"], state=tmp_path / "n1",
                                  phase0=True, pid_alive=lambda pid: True, console_id="n1", sleep=lambda s: None)  # fmt: skip
        self.n2 = self.engine.add_console("n2", self.sent["n2"].append, HOSTS["n2"], tmp_path / "n2")
        self.engine.grant(5)

    def digest(self, console_id):
        return host_digest(console_id, HOSTS[console_id])

    def play(self, console_id, digest="ok", steps=None):
        return self.engine.play_for(1, None, steps or press("A"), console_id, self.digest(console_id) if digest == "ok" else digest)

    def tick(self, count=1):
        for _ in range(count):
            self.clock.advance()
            self.engine.tick()


@pytest.fixture
def pair(tmp_path):
    return Pair(tmp_path)


def test_a_play_whose_digest_differs_is_refused_and_nothing_is_sent(pair):
    play, error = pair.play("n2", digest=host_digest("n2", "192.0.2.99"))
    assert play is None and "GUARD_HOST_MISMATCH" in error and "192.0.2" not in error
    pair.tick(5)
    assert pair.sent == {"n1": [], "n2": []}
    play, error = pair.play("n2", digest=None)  # two consoles: a play with no digest is no play either
    assert play is None and "GUARD_HOST_MISMATCH" in error


def test_a_digest_of_another_id_does_not_pass(pair):
    play, error = pair.play("n2", digest=host_digest("n1", HOSTS["n2"]))  # the id is inside the digest
    assert play is None and "GUARD_HOST_MISMATCH" in error


def test_a_play_with_two_consoles_must_name_one_this_guard_serves(pair):
    assert pair.engine.play_for(1, None, press("A"), None, None)[0] is None
    assert pair.engine.play_for(1, None, press("A"), "n3", pair.digest("n1"))[0] is None


def test_plays_on_different_ids_run_at_once_one_each(pair):
    first, _ = pair.play("n1")
    second, _ = pair.play("n2", steps=press("B"))
    assert first is not None and second is not None
    assert pair.play("n1")[0] is None  # one play per id
    pair.tick(2)
    assert pair.sent["n1"][0] == build_packet(["A"]) and pair.sent["n2"][0] == build_packet(["B"])


def test_the_lease_and_binding_are_one_for_every_console(pair):
    pair.engine.end_lease()
    assert pair.play("n2")[0] is None  # n2's engine has no lease of its own: it reads the shared one
    pair.engine.grant(5)
    assert pair.play("n2")[0] is not None


def test_abort_with_an_id_stops_that_console_only_and_no_id_stops_all(pair):
    first, _ = pair.play("n1")
    second, _ = pair.play("n2")
    pair.tick()
    assert pair.engine.abort("stop n2", "n2") is True
    assert second.status == "aborted" and first.status is None
    assert pair.sent["n2"][-1] == NEUTRAL_PACKET and NEUTRAL_PACKET not in pair.sent["n1"]
    assert pair.engine.abort("fan-out") is True
    assert first.status == "aborted" and pair.sent["n1"][-1] == NEUTRAL_PACKET
    assert pair.engine.abort("x", "n9") is False  # an id not served: nothing aborted


def test_one_stall_aborts_every_play_with_neutral_to_each(pair):
    first, _ = pair.play("n1")
    second, _ = pair.play("n2")
    ticker = Ticker(pair.engine, pair.clock)
    pair.clock.advance(STALL_S * 3)
    assert ticker.step(pair.clock()) is True
    assert first.status == "aborted" and second.status == "aborted"
    assert NEUTRAL_PACKET in pair.sent["n1"] and NEUTRAL_PACKET in pair.sent["n2"]


def test_the_status_has_no_host_and_the_digests_do_not_print(pair):
    status = pair.engine.status()
    text = json.dumps(status)
    assert "host" not in status and all("192.0.2" not in text for _ in [0])
    assert set(status["ids"]) == {"n1", "n2"} and status["ids"]["n2"]["digest"] == pair.digest("n2")
    seen = GuardStatus(reachable=True, digests={"n2": pair.digest("n2")})
    assert pair.digest("n2") not in repr(seen)  # R2-N4: repr=False


def test_the_window_shows_ids_and_no_host(pair):
    from threeds_mcp.guard import compose_frame

    frame, _ = compose_frame(pair.engine, KeyHandler(pair.engine))
    assert "n1, n2" in frame and "192.0.2" not in frame


# ---- latches: R2-S1, S3, R2-S2 -------------------------------------------------------


def test_a_latch_on_n2_latches_n2_and_not_n1(pair):
    pair.n2.set_latch("n2 unknown")
    assert pair.n2.latch_state() == (True, "n2 unknown") and pair.engine.latch_state() == (False, "")
    assert (config.Path if False else pair.n2.state / "latch.json").exists() and not (pair.engine.state / "latch.json").exists()
    play, error = pair.play("n2")
    assert play is None and "latched" in error
    assert pair.play("n1")[0] is not None  # n1 plays on
    assert pair.engine.status()["latches"] == {"n2": "n2 unknown"}


def _two_consoles_over_a_socket(tmp_path, pair):
    import tempfile

    short = Path(tempfile.mkdtemp(prefix="g2"))  # an AF_UNIX path must be short
    server = GuardServer(pair.engine, short / "g.sock")
    server.start()
    return server


def _ask(path, payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(str(path))
        sock.sendall(json.dumps(payload).encode() + b"\n")
        return json.loads(sock.recv(65536))


def test_the_latch_and_abort_ops_name_a_console(pair, tmp_path):
    server = _two_consoles_over_a_socket(tmp_path, pair)
    try:
        refused = _ask(server.path, {"op": "latch", "reason": "r"})  # no id: a malformed request, nothing latched
        assert refused["ok"] is False and pair.engine.latch_state()[0] is False and pair.n2.latch_state()[0] is False
        assert _ask(server.path, {"op": "latch", "id": "n9", "reason": "r"})["ok"] is False
        assert _ask(server.path, {"op": "latch", "id": "n2", "reason": "r"}) == {"ok": True, "persisted": True}
        assert pair.n2.latch_state()[0] and not pair.engine.latch_state()[0]
        play, _ = pair.play("n1")
        assert _ask(server.path, {"op": "abort", "id": "n2"})["ok"] is True and play.status is None  # n1's play untouched
        assert _ask(server.path, {"op": "abort", "id": "n9"})["ok"] is False
        assert _ask(server.path, {"op": "abort"})["ok"] is True and play.status == "aborted"
    finally:
        server.close()


def test_a_play_over_the_socket_with_a_wrong_digest_is_refused(pair, tmp_path):
    server = _two_consoles_over_a_socket(tmp_path, pair)
    try:
        reply = _ask(server.path, {"op": "play", "id": "n2", "digest": host_digest("n2", "198.51.100.7"),
                                   "script": [{"buttons": ["A"], "ms": 50}]})  # fmt: skip
        assert reply["ok"] is False and "GUARD_HOST_MISMATCH" in reply["error"]
        assert pair.sent["n2"] == []
    finally:
        server.close()


def test_the_hello_names_a_disagreeing_id_without_a_digest(pair, tmp_path):
    server = _two_consoles_over_a_socket(tmp_path, pair)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(server.path))
            import os

            hello = {"op": "hello", "pid": os.getpid(), "name": "t", "code": "ABCD",
                     "digests": {"n1": pair.digest("n1"), "n2": host_digest("n2", "198.51.100.7")}}  # fmt: skip
            sock.sendall(json.dumps(hello).encode() + b"\n")
            reply = json.loads(sock.recv(65536))
        assert reply["ok"] and reply["mismatch"] == ["n2"] and reply["protocol"] == 3
        assert any("n2" in a and "differs" in a for a in pair.engine.actions) and "198.51.100.7" not in str(pair.engine.actions)
    finally:
        server.close()


def test_c_clears_one_id_and_only_the_reasons_shown(pair):
    pair.n2.set_latch("first")
    latchfiles.write_pending("second", pair.n2.state, console_id="n2")
    pair.engine.set_latch("n1 reason")
    handler = KeyHandler(pair.engine)
    handler.handle("c")
    assert handler.mode == "clear_id" and "n1" in handler.message and "n2" in handler.message
    type_keys(handler, "2\r")
    assert handler.mode == "clear" and "first" in handler.message and "second" in handler.message
    latchfiles.write_pending("third", pair.n2.state, console_id="n2")  # arrives after the list was drawn
    handler._key_ask.drawn_at = handler._clock() - 1.0
    handler.handle("y")
    assert handler.prompting and "third" in handler.message and pair.n2.latch_state()[0]  # re-asked, nothing cleared yet
    handler._key_ask.drawn_at = handler._clock() - 1.0
    handler.handle("y")
    assert pair.n2.latch_state() == (False, "") and pair.engine.latch_state() == (True, "n1 reason")  # n1 untouched: no clear-all


def test_a_reason_added_between_the_list_and_the_clear_survives(pair):
    pair.n2.set_latch("one")
    shown = pair.n2.latch_snapshot()
    latchfiles.write_pending("late", pair.n2.state, console_id="n2")
    assert pair.n2.clear_latch(shown) is False  # cleared what was shown; the late reason keeps it latched
    assert pair.n2.latch_state()[0] is True and "late" in reasons_text(pair.n2.latch_snapshot())
    assert latchfiles.read_latch(pair.n2.state) == "late"  # the guard's own record of "one" went; the late reason is what latches now


def test_the_clear_holds_latch_lock(pair, monkeypatch):
    held = []
    real = latchfiles.latch_lock

    import threeds_mcp.guard as guard

    def spy(directory, **kw):
        held.append(directory)
        return real(directory, **kw)

    monkeypatch.setattr(guard, "latch_lock", spy)
    pair.n2.set_latch("x")
    pair.n2.clear_latch()
    assert held == [pair.n2.state]


def test_a_clear_and_an_append_in_two_threads_never_lose_a_reason(pair):
    """The guard's clear and the server's append share latch.lock: 100 rounds, a barrier each, no reason lost."""
    for round_no in range(100):
        pair.n2.set_latch(f"g{round_no}")
        shown = pair.n2.latch_snapshot()
        barrier = threading.Barrier(2)

        def appender():
            barrier.wait()
            latchfiles.write_pending(f"late{round_no}", pair.n2.state, console_id="n2")

        thread = threading.Thread(target=appender)
        thread.start()
        barrier.wait()
        pair.n2.clear_latch(shown)
        thread.join()
        entries = latchfiles.read_entries(pair.n2.state / "latch-pending.json") or []
        assert [e.text for e in entries] == [f"late{round_no}"], round_no  # the late one is never lost, the shown one never comes back
        pair.n2.clear_latch()


def test_l_lists_the_consoles(pair):
    pair.n2.set_latch("x")
    handler = KeyHandler(pair.engine)
    handler.handle("l")
    assert "n1 enabled clear" in handler.message and "n2 enabled LATCHED" in handler.message


def test_e_and_n_reach_every_console(pair):
    first, _ = pair.play("n1")
    second, _ = pair.play("n2")
    KeyHandler(pair.engine).handle("n")
    assert first.status == "aborted" and second.status == "aborted"


# ---- R2-S2 across two real processes ----------------------------------------------------

PROCESS_ROUNDS = 50
BARRIER_WAIT_S = 30.0


def _clearing_process(directory, start, go, done, rounds):
    """The guard's side: read what the human is shown, wait for the other side, then clear exactly that."""
    for _ in range(rounds):
        start.wait(BARRIER_WAIT_S)
        shown = read_entries(Path(directory) / "latch-pending.json") or []
        go.wait(BARRIER_WAIT_S)
        clear_entries(Path(directory), shown)
        done.wait(BARRIER_WAIT_S)


def _appending_process(directory, start, go, done, rounds):
    """The server's side: a play that latches appends its reason at the same instant."""
    for round_no in range(rounds):
        start.wait(BARRIER_WAIT_S)
        go.wait(BARRIER_WAIT_S)
        write_pending(f"late{round_no}", Path(directory), console_id="n2")
        done.wait(BARRIER_WAIT_S)


def test_a_clear_and_an_append_in_two_processes_never_lose_a_reason(tmp_path):
    """R2-S2 across processes (50 rounds, spawn context, a barrier each): the clear and the append share ``latch.lock``, so the
    reason added while the list was shown is never lost and the reason shown never comes back."""
    ctx = multiprocessing.get_context("spawn")
    start, done = ctx.Barrier(3), ctx.Barrier(3)
    go = ctx.Barrier(2)
    args = (str(tmp_path), start, go, done, PROCESS_ROUNDS)
    workers = [ctx.Process(target=_clearing_process, args=args), ctx.Process(target=_appending_process, args=args)]
    for worker in workers:
        worker.start()
    try:
        for round_no in range(PROCESS_ROUNDS):
            (tmp_path / "latch-pending.json").unlink(missing_ok=True)
            write_pending(f"g{round_no}", tmp_path, console_id="n2")
            start.wait(BARRIER_WAIT_S)
            done.wait(BARRIER_WAIT_S)
            entries = read_entries(tmp_path / "latch-pending.json") or []
            assert [e.text for e in entries] == [f"late{round_no}"], round_no
    finally:
        for worker in workers:
            worker.join(BARRIER_WAIT_S)
            if worker.is_alive():
                worker.terminate()
    assert all(worker.exitcode == 0 for worker in workers)


CLEAR_PROCESS_ROUNDS = 200


def _guard_clearing_process(directory, start, go, done, rounds):
    """The guard's side, for real: a fresh engine latches a reason, shows it, waits, then runs ``GuardEngine.clear_latch(shown)``."""
    for round_no in range(rounds):
        engine = GuardEngine(lambda packet: None, host="192.0.2.2", state=Path(directory), phase0=True, console_id="n2")
        start.wait(BARRIER_WAIT_S)
        engine.set_latch(f"g{round_no}")
        shown = engine.latch_snapshot()
        go.wait(BARRIER_WAIT_S)
        engine.clear_latch(shown)
        done.wait(BARRIER_WAIT_S)


def test_the_guards_own_clear_and_a_server_append_in_two_processes_never_lose_a_reason(tmp_path):
    """m2-1: the same race as above, but the child runs the real ``GuardEngine.clear_latch`` (its ``latch.json`` removal and its
    pending rewrite), 200 rounds, spawn, a barrier each. The late reason is kept, the shown one is gone, the guard record is gone."""
    ctx = multiprocessing.get_context("spawn")
    start, done = ctx.Barrier(3), ctx.Barrier(3)
    go = ctx.Barrier(2)
    args = (str(tmp_path), start, go, done, CLEAR_PROCESS_ROUNDS)
    workers = [ctx.Process(target=_guard_clearing_process, args=args), ctx.Process(target=_appending_process, args=args)]
    for worker in workers:
        worker.start()
    try:
        for round_no in range(CLEAR_PROCESS_ROUNDS):
            for name in ("latch.json", "latch-pending.json"):
                (tmp_path / name).unlink(missing_ok=True)
            start.wait(BARRIER_WAIT_S)
            done.wait(BARRIER_WAIT_S)
            entries = read_entries(tmp_path / "latch-pending.json") or []
            assert [e.text for e in entries] == [f"late{round_no}"], round_no
            record = tmp_path / "latch.json"  # the guard's reload copies the late reason into its own record: the shown one is gone
            assert not record.exists() or json.loads(record.read_text())["reason"] == f"late{round_no}", round_no
    finally:
        for worker in workers:
            worker.join(BARRIER_WAIT_S)
            if worker.is_alive():
                worker.terminate()
    assert all(worker.exitcode == 0 for worker in workers)


# ---- M2-1: a second UNKNOWN on a latched console is kept, never dropped -------------------------


def test_a_second_reason_on_a_latched_console_is_kept_beside_the_first(pair):
    assert pair.n2.set_latch("A") is True
    assert pair.n2.set_latch("B") is True  # persisted: the reason reached the disk
    record, entries = pair.n2.latch_snapshot()
    assert record == "A" and [(e.text, e.id) for e in entries] == [("B", "n2")]
    assert "A" in reasons_text(pair.n2.latch_snapshot()) and "B" in reasons_text(pair.n2.latch_snapshot())
    assert pair.n2.set_latch("B") is True and pair.n2.set_latch("A") is True  # the same reasons again add nothing
    assert [e.text for e in pair.n2.latch_snapshot()[1]] == ["B"]
    assert pair.engine.latch_state()[0] is False  # no other console is touched


def test_the_clear_after_a_second_reason_shows_both_and_keeps_the_console_latched_for_the_late_one(pair):
    pair.n2.set_latch("A")
    shown = pair.n2.latch_snapshot()  # the list the human saw: A alone
    pair.n2.set_latch("B")  # a second UNKNOWN arrives through the guard's latch op before the y
    assert pair.n2.clear_latch(shown) is False  # A goes, B is shown to nobody yet, so the console stays latched
    assert pair.n2.latch_state()[0] is True and "B" in reasons_text(pair.n2.latch_snapshot())


def test_c_lists_both_reasons_and_y_re_asks_when_a_second_one_landed_after_the_list(pair):
    pair.n2.set_latch("A")
    handler = KeyHandler(pair.engine)
    handler.handle("c")
    type_keys(handler, "1\r")
    assert handler.mode == "clear" and "A" in handler.message and "B" not in handler.message
    pair.n2.set_latch("B")  # the guard's latch op, after the list was drawn
    handler._key_ask.drawn_at = handler._clock() - 1.0
    handler.handle("y")
    assert handler.prompting and "B" in handler.message and pair.n2.latch_state()[0]  # re-asked, nothing cleared
    handler._key_ask.drawn_at = handler._clock() - 1.0
    handler.handle("y")
    assert pair.n2.latch_state() == (False, "")  # both were shown, both cleared


def test_a_latch_op_for_a_latched_console_keeps_its_reason(tmp_path):
    """The socket op: ``persisted: true`` now also means the second reason is on the disk."""
    pair = Pair(tmp_path)
    server = _two_consoles_over_a_socket(tmp_path, pair)
    try:
        assert _ask(server.path, {"op": "latch", "id": "n2", "reason": "A"}) == {"ok": True, "persisted": True}
        assert _ask(server.path, {"op": "latch", "id": "n2", "reason": "B"}) == {"ok": True, "persisted": True}
    finally:
        server.close()
    assert [e.text for e in pair.n2.latch_snapshot()[1]] == ["B"] and pair.n2.latch_snapshot()[0] == "A"


# ---- m2-3: the re-read at y holds latch.lock ---------------------------------------------------


def test_the_re_read_at_y_happens_while_latch_lock_is_held(pair):
    pair.n2.set_latch("A")
    handler = KeyHandler(pair.engine)
    handler.handle("c")
    type_keys(handler, "1\r")
    seen = []
    real = pair.n2.latch_snapshot

    def spy():
        try:
            with latchfiles.latch_lock(pair.n2.state, wait_s=0.05):
                seen.append("free")
        except OSError:
            seen.append("held")
        return real()

    pair.n2.latch_snapshot = spy  # type: ignore[method-assign]
    handler._key_ask.drawn_at = handler._clock() - 1.0
    handler.handle("y")
    assert seen and set(seen) == {"held"}  # every re-read at y saw the lock taken
    assert pair.n2.latch_state() == (False, "")



# ---- the client side: B1, the protocol-2 rule ----------------------------------------


def test_protocol_2_serves_only_n1_alone():
    guard = AsyncGuard()
    guard.expected_ids = ("n1",)
    assert guard.needs_protocol_3 is False
    guard.expected_ids = ("n1", "n2")
    assert guard.needs_protocol_3 is True
    guard.expected_ids = ("n2",)  # one enabled console that is not n1: protocol 2 knows only n1
    assert guard.needs_protocol_3 is True


class _Protocol2Guard(FakeGuard):
    """The fake guard with the real client rule: protocol 2 serves one enabled console, ``n1`` alone (B1)."""

    expected_ids: tuple[str, ...] = ("n1",)
    needs_protocol_3 = AsyncGuard.needs_protocol_3


@pytest.mark.anyio
async def test_the_gate_refuses_a_protocol_2_guard_with_two_enabled_consoles_and_takes_it_with_n1_alone(isolated_env):
    h = build()
    h.rig.guard.__class__ = _Protocol2Guard
    h.rig.guard.protocol = 2
    h.rig.guard.expected_ids = ("n1", "n2")
    result = await h.call("n3ds_t_press")
    text = result.content[0].text
    assert result.is_error and "REFUSED guard_too_old" in text and "guard protocol 2, need 3" in text
    assert h.rig.guard.plays == []  # nothing was sent
    h.rig.guard.expected_ids = ("n1",)
    result = await h.call("n3ds_t_press")
    assert not result.is_error and result.content[0].text.startswith("OK") and len(h.rig.guard.plays) == 1


@pytest.mark.anyio
async def test_the_server_refuses_a_guard_whose_digest_differs(monkeypatch):
    guard = AsyncGuard()
    guard.hosts = dict(HOSTS)

    async def fake_exchange(self, request, timeout):
        return {"ok": True, "protocol": 3, "bound": True, "lease_s": 5.0, "latched": False,
                "ids": {"n1": {"digest": host_digest("n1", HOSTS["n1"]), "latched": False},
                        "n2": {"digest": host_digest("n2", "198.51.100.7"), "latched": False}}}  # fmt: skip

    monkeypatch.setattr(AsyncGuard, "_exchange", fake_exchange)
    status = await guard.status()
    assert guard.host_mismatch("n1") is None
    assert "differs" in (guard.host_mismatch("n2") or "") and "198.51.100" not in guard.host_mismatch("n2")
    assert status.latches == {} and status.digests is not None


@pytest.mark.anyio
async def test_a_status_latched_for_one_id_reads_for_that_id_only(monkeypatch):
    guard = AsyncGuard()

    async def fake_exchange(self, request, timeout):
        return {"ok": True, "protocol": 3, "latched": True, "latch_reason": "r",
                "ids": {"n1": {"digest": "d", "latched": False}, "n2": {"digest": "d", "latched": True, "latch_reason": "r"}}}  # fmt: skip

    monkeypatch.setattr(AsyncGuard, "_exchange", fake_exchange)
    status = await guard.status()
    assert dict(status.latches) == {"n2": "r"}


def test_run_guard_refuses_two_ids_on_one_host(tmp_path):
    from threeds_mcp.guard import run_guard

    class Tty:
        def isatty(self):
            return True

    code = run_guard("192.0.2.1", 4950, tmp_path / "g.sock", Tty(),
                     consoles=[("n1", "192.0.2.1", 4950, None), ("n2", "192.0.2.1", 4950, tmp_path)])  # fmt: skip
    assert code == 2 and not (tmp_path / "g.sock").exists()


def test_stop_with_console_aborts_that_id_alone(monkeypatch):
    """S9: ``stop --console n2`` asks the guard for n2's abort, never a bare one that would end n1's play too."""
    from threeds_mcp import cli, guardclient

    asked = []
    monkeypatch.setattr(guardclient, "abort", lambda path=None, console_id=None: asked.append(console_id) or {"ok": True})
    monkeypatch.setattr(cli, "resolve_host", lambda host, console_id=None: "127.0.0.1")
    monkeypatch.setattr(cli, "send_neutral", lambda host, port, repeats=3: 3)
    assert cli._neutral_one("n2", with_stop=True) == 0 and asked == ["n2"]


@pytest.mark.anyio
async def test_a_status_below_protocol_3_resets_the_listed_ids_and_digests(monkeypatch):
    """n2-1: a guard restarted as an older build must not keep per-id routing."""
    guard = AsyncGuard()
    replies = [
        {"ok": True, "protocol": 3, "ids": {"n1": {"digest": "d", "latched": False}, "n2": {"digest": "e", "latched": False}}},
        {"ok": True, "protocol": 2, "latched": False},
    ]

    async def fake_exchange(self, request, timeout):
        return replies.pop(0)

    monkeypatch.setattr(AsyncGuard, "_exchange", fake_exchange)
    first = await guard.status()
    assert guard.listed_ids == frozenset({"n1", "n2"}) and first.digests == {"n1": "d", "n2": "e"}
    second = await guard.status()
    assert guard.listed_ids is None and second.digests is None and guard.lists_console("n2") is False


def test_run_guard_refuses_two_spellings_of_one_host(tmp_path):
    """n2-4: a trailing dot, upper case or spaces do not make a second host."""
    from threeds_mcp.guard import run_guard

    class Tty:
        def isatty(self):
            return True

    code = run_guard("host-a.example", 4950, tmp_path / "g.sock", Tty(),
                     consoles=[("n1", "host-a.example", 4950, None), ("n2", " Host-A.example. ", 4950, tmp_path)])  # fmt: skip
    assert code == 2 and not (tmp_path / "g.sock").exists()  # exit 2, not 3: the duplicate was seen before the socket was tried
