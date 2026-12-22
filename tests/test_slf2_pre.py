"""The S-LF2 preflight (HF-S, plan 3.7): each failing line names its one fix, nothing private is printed, and only
HELLO, AUTH, STATUS and the guard's ``status`` op are ever sent."""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from probe.scripts import slf2_pre
from threeds_mcp.config import ConfigError
from threeds_mcp.link.client import CAP_APP_LAUNCH, LinkInert, LinkNotPaired, LinkUnreachable
from threeds_mcp.server.machinelock import LockHolder

FAKE_TITLE = 0x000400000F3DE7E0   # from tools/r14_fake_ids.txt
FAKE_HOST = "192.0.2.77"          # a documentation address, never a real console


class FakeClient:
    """A link client that records every call; ``sent`` is what would go on the wire."""

    def __init__(self, *, connect_error=None, caps=CAP_APP_LAUNCH, build=5001, state_flags=1, **status_fields):
        self.sent: list[str] = []
        self.connect_error = connect_error
        self.hello = SimpleNamespace(build=build, caps=caps, state_flags=state_flags)
        fields = {"running_title": 0, "input_arm": 0, "debugger_arm": 0}
        fields.update(status_fields)
        self.status = SimpleNamespace(**fields)

    def connect(self):
        self.sent.append("HELLO+AUTH")
        if self.connect_error is not None:
            raise self.connect_error
        return self.hello

    def status_info(self):
        self.sent.append("STATUS")
        return self.status

    def close(self) -> None:
        self.sent.append("close")


def guard_ok(**over):
    reply = {"ok": True, "reachable": True, "bound": True, "latched": False, "lease_s": 1800.0}
    reply.update(over)
    return reply


def run(mode, client=None, guard=None, holder=None):
    """Run the preflight on fakes; return (exit code, printed text, client, guard calls)."""
    client = client or FakeClient()
    said: list[str] = []
    guard_calls: list[str] = []

    def guard_status():
        guard_calls.append("status")
        return guard_ok(**guard) if guard is not None else guard_ok()

    deps = slf2_pre.Deps(client_factory=lambda: client, guard_status=guard_status, lock_holder=lambda: holder, say=said.append)
    code = slf2_pre.main([mode], deps)
    return code, "\n".join(said), client, guard_calls


def test_start_passes_at_home_with_everything_off():
    code, text, client, _ = run("start")
    assert code == 0, text
    assert "FAIL" not in text


def test_8b_passes_with_the_app_in_front_and_input_on():
    client = FakeClient(running_title=FAKE_TITLE, input_arm=2, debugger_arm=1)
    code, text, _, _ = run("8b", client)
    assert code == 0, text


def test_start_fails_on_the_state_8b_passes():
    state = {"running_title": FAKE_TITLE, "input_arm": 2, "debugger_arm": 1}
    assert run("8b", FakeClient(**state))[0] == 0
    code, text, _, _ = run("start", FakeClient(**state))
    assert code == 1
    assert "an app is open" in text


def test_8b_fails_at_home():
    code, text, _, _ = run("8b", FakeClient(running_title=0, input_arm=2, debugger_arm=1))
    assert code == 1
    assert "none" in text


@pytest.mark.parametrize(("what", "kwargs", "guard", "fix_words"), [
    ("unreachable", {"connect_error": LinkUnreachable("cannot connect")}, None, "MCP..."),
    ("not paired", {"connect_error": LinkNotPaired("no key")}, None, "pair"),
    ("inert", {"connect_error": LinkInert("inert")}, None, "image"),
    ("no capability 15", {"caps": 0}, None, "launch image"),
    ("input armed on start", {"input_arm": 2}, None, "InputRedirection"),
    ("guard down", {}, {"ok": False, "reachable": False}, "guard window"),
    ("no lease", {}, {"lease_s": 0.0}, "then Enter"),
    ("latched", {}, {"latched": True, "latch_reason": "x"}, "`c`"),
])
def test_each_failing_line_names_its_fix(what, kwargs, guard, fix_words):
    code, text, _, _ = run("start", FakeClient(**kwargs), guard)
    assert code == 1, what
    failing = [line for line in text.splitlines() if line.startswith("FAIL")]
    assert failing, text
    assert any(fix_words in line for line in failing), (what, failing)
    assert all("->" in line for line in failing), failing


def test_a_connect_failure_stops_before_status_and_still_reads_the_guard():
    code, _, client, guard_calls = run("start", FakeClient(connect_error=LinkUnreachable("x")))
    assert code == 1
    assert client.sent == ["HELLO+AUTH", "close"]
    assert guard_calls == ["status"]


def test_a_missing_status_field_is_a_fail_not_a_pass():
    code, text, _, _ = run("8b", FakeClient(running_title=None, input_arm=None, debugger_arm=None))
    assert code == 1
    assert "FAIL" in text


def test_the_title_id_and_the_host_never_appear():
    client = FakeClient(running_title=FAKE_TITLE, input_arm=2, debugger_arm=1)
    for mode in ("start", "8b"):
        _, text, _, _ = run(mode, client)
        assert f"{FAKE_TITLE:X}".lower() not in text.lower()
        assert str(FAKE_TITLE) not in text
        assert FAKE_HOST not in text
    assert "an app is open" in text


def test_only_hello_auth_status_and_the_guard_status_are_sent():
    code, _, client, guard_calls = run("start")
    assert code == 0
    assert client.sent == ["HELLO+AUTH", "STATUS", "close"]
    assert guard_calls == ["status"]


def test_the_client_is_only_used_through_connect_status_info_and_close():
    tree = ast.parse(Path(slf2_pre.__file__).read_text())
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "client":
            used.add(node.attr)
    assert used <= {"connect", "status_info", "close"}, used


def test_another_live_lock_holder_means_nothing_is_sent():
    holder = LockHolder(4242, "somewhere", 0.0, False)
    code, text, client, guard_calls = run("start", holder=holder)
    assert code == 2
    assert client.sent == []
    assert guard_calls == []
    assert "holds the console" in text
    assert "run PRE when the Mac is idle" in text


def test_our_own_lock_is_not_a_holder_to_refuse():
    holder = LockHolder(1, "here", 0.0, True)
    assert run("start", holder=holder)[0] == 0


def test_the_lock_is_read_without_taking_it():
    source = Path(slf2_pre.__file__).read_text()
    assert "acquire(" not in source
    assert "flock" not in source


def test_a_bad_mode_is_a_usage_error():
    with pytest.raises(SystemExit) as exc:
        slf2_pre.main(["9z"], slf2_pre.Deps(say=lambda _t: None))
    assert exc.value.code == 2


def test_slf2_sh_pre_dry_run_names_the_module_and_mode():
    root = Path(slf2_pre.__file__).resolve().parents[2]
    out = subprocess.run(["sh", str(root / "probe/scripts/slf2.sh"), "--dry-run", "PRE", "8b"],
                         capture_output=True, text=True, check=False, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "probe.scripts.slf2_pre 8b" in out.stdout


def test_slf2_sh_pre_refuses_a_bad_mode():
    root = Path(slf2_pre.__file__).resolve().parents[2]
    out = subprocess.run(["sh", str(root / "probe/scripts/slf2.sh"), "PRE", "x"], capture_output=True, text=True, check=False, timeout=30)
    assert out.returncode == 2


def test_an_unbound_caller_gives_no_fail_from_the_bind_line():
    """The guard answers bound only for the caller's own pid; this process never says hello, so it is never bound."""
    code, text, _, _ = run("start", guard={"bound": False})
    assert code == 0, text
    assert "FAIL" not in text
    assert "INFO guard bound" in text
    assert "`b`" in text and "`y`" in text


def test_a_missing_console_toml_is_one_fail_line_not_a_traceback(monkeypatch):
    def raise_config():
        raise ConfigError("console.toml missing")

    monkeypatch.setattr(slf2_pre, "default_link_target", raise_config)
    said: list[str] = []
    deps = slf2_pre.Deps(guard_status=lambda: guard_ok(), lock_holder=lambda: None, say=said.append)
    assert slf2_pre.main(["start"], deps) == 1
    assert any(line.startswith("FAIL link: console.toml") for line in said), said


def test_no_fix_line_names_a_key_the_guard_does_not_have():
    """m2: the guard has g, b, c, l, e, n, q; there is no `h`, and `g` ends with Enter (it binds and grants in one step)."""
    from probe.scripts import slf2_pre

    fixes = {name: value for name, value in vars(slf2_pre).items() if name.startswith("FIX_")}
    assert fixes and not [name for name, value in fixes.items() if "`h`" in value], fixes
    assert "then Enter" in fixes["FIX_BOUND"] and "then Enter" in fixes["FIX_LEASE"]
    for mode in ("start", "8b"):
        for guard in (None, {"lease_s": 0.0}, {"latched": True, "latch_reason": "x"}):
            _code, text, _, _ = run(mode, FakeClient(), guard)
            assert "`h`" not in text, text
