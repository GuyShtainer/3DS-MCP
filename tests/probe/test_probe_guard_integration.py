"""I10: the macro's scripts against the guard's real socket server and validation."""
from __future__ import annotations

import threading
import time

import pytest
from test_probe_shot import build

from probe import _b_api
from threeds_mcp.guard import GuardEngine, GuardServer, make_udp_sender


class Live:
    def __init__(self, receiver, path):
        send, self.udp = make_udp_sender("127.0.0.1", receiver.port)
        self.engine = GuardEngine(send, host="127.0.0.1")
        self.server = GuardServer(self.engine, path)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        deadline = time.monotonic()
        while not self.stop.is_set():
            self.engine.tick()
            deadline += 1 / 60
            time.sleep(max(0.0, deadline - time.monotonic()))

    def __enter__(self):
        self.server.start()
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(2)
        self.server.close()
        self.udp.close()


def test_macro_scripts_play_on_the_real_guard(rig, tmp_path, udp_receiver, isolated_env):
    macro = build(rig, tmp_path)
    assert macro.take("one").ok
    plays = [p for p in rig.guard.plays if p]
    assert len(plays) >= 2
    with Live(udp_receiver, isolated_env / "st" / "g.sock") as live:
        live.engine.grant(5)
        status = _b_api.guard.status()
        assert status["reachable"] and status["ok"] and "lease_s" in status
        for index, script in enumerate(plays):
            result = _b_api.guard.play(script)                      # dict steps -> Step -> socket -> engine
            assert result.ok, (index, result.error)
            assert len(result.sent_ms) == len(script) and result.anchor_wall > 0
            assert result.sent_ms == sorted(result.sent_ms)
            wall = result.anchor_wall + result.sent_ms[-1] / 1000.0 - result.anchor_mono
            assert abs(wall - time.time()) < 5.0                     # the macro's conversion lands near now
            assert abs(result.sent_ms[0] - result.anchor_mono * 1000.0) <= 40.0     # first step within ~2 ticks
            if index == 0:
                got = udp_receiver.drain(0.3, settle=0.3)
                first = _b_api.to_steps(script)[0]
                assert got[0] == _b_api.ir.build_packet(list(first.buttons))   # the combo reached the wire
                break                                                # the 2.4 s close script is checked below
        closing = plays[1]
        assert sum(step["ms"] for step in closing) <= 2400 + 100
        assert _b_api.to_steps(closing)
    assert udp_receiver.drain(0.2)


def test_dict_steps_are_refused_whole_when_invalid():
    result = _b_api.guard.play([{"buttons": ["A"], "ms": 5}])
    assert not result.ok and "invalid script" in result.error


def test_p01b_child_really_holds_r_through_the_real_guard(udp_receiver, isolated_env, monkeypatch):
    from probe.scripts import p01b_drill
    monkeypatch.setattr(p01b_drill, "R_HOLD_SCRIPT", [{"buttons": ["R"], "ms": 200}] * 2)
    with Live(udp_receiver, isolated_env / "st" / "g.sock") as live:
        live.engine.grant(5)
        assert p01b_drill.child_main() == 0
        packets = udp_receiver.drain(0.3, settle=0.3)        # inside: the ticker sends the neutral tail
    assert packets and packets[0] == _b_api.ir.build_packet(["R"])
    assert packets[-1] == _b_api.ir.neutral_packet()


def test_p01b_child_is_spawned_from_the_project_root():
    import inspect

    from probe.scripts import p01b_drill
    assert "cwd=" in inspect.getsource(p01b_drill.spawn_child)
