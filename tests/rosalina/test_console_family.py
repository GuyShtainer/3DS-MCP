"""MC-NOW lane 2: the `old` set and the `o` ids only go to each other, and no `o` id takes an update over the link. Folder
cards, a scripted console on loopback, made-up keys; no console."""

from __future__ import annotations

import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from tests.link.scripted import ScriptedConsole, status_payload
from tests.link.test_remove_text import CAPS_TRIAL
from tests.link.waitclock import WaitClock
from tests.rosalina.test_cxi import CAP, make_file
from tests.rosalina.test_install import card, module, pinned_cap  # noqa: F401  (fixtures; pinned_cap is autouse)
from tests.rosalina.test_update import KEY, Staging
from threeds_mcp import cli, config
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.rosalina import cxi, install, updatecmds
from threeds_mcp.rosalina.remove import run_remove
from threeds_mcp.rosalina.update import run_update

FROZEN = "ab" * 32
CARD_KEY = b"K" * 32


def make_build(directory, set_name, number=266):
    """A module pair of the named set, as build.sh leaves it."""
    data = bytearray(make_file())
    data[0x800] = number & 0xFF
    data = bytes(data)
    directory.mkdir(parents=True, exist_ok=True)
    cxi_name, manifest_name = install.set_files(set_name)
    (directory / cxi_name).write_bytes(data)
    manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": CAP, "build_number": number,
                "frozen_key": FROZEN, "frozen_missing": []}
    manifest["debug_set"] = set_name.removesuffix("-pack")
    if set_name.endswith("-pack"):
        manifest["pack"] = {"saved": 1}
    (directory / manifest_name).write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


def run_install(card_root, build_dir, set_name, console_id, *, new_key=False, ask=None):
    args = SimpleNamespace(sd=str(card_root), ftp=None, keep=[], drill=False, key_over_ftp=False, set_name=set_name,
                           build_dir=build_dir, console=console_id, new_key=new_key, replace=False)
    out, err = io.StringIO(), io.StringIO()
    code = install.run_install(args, out, err, ask=ask or no_question, is_tty=True)
    return code, out.getvalue(), err.getvalue()


def no_question(prompt):
    pytest.fail(f"asked before refusing: {prompt}")


def no_mac_key():
    return not any(config.rosalina_key_path(i).exists() for i in ("n1", "n2", "o1"))


# ---------------------------------------------------------------------------------------------- install
@pytest.mark.parametrize("set_name,console_id,word", [
    ("release", "o1", "set release"),
    ("launch", "o1", "set launch"),
    ("release-pack", "o4", "set release-pack"),
    ("old", "n1", "--console o1"),
    ("old", None, "--console o1"),  # no --console is n1
    ("old", "n2", "--console o1"),
    ("old-pack", "n2", "--console o1"),
])
def test_the_wrong_set_is_refused_and_the_card_is_unchanged(card, tmp_path, set_name, console_id, word):
    build = make_build(tmp_path / "build", set_name)
    module(card).parent.mkdir(parents=True)
    module(card).write_bytes(b"what was there")
    (card / "luma" / "mcp").mkdir()
    (card / "luma" / "mcp" / "key.bin.new").write_bytes(b"left by a cut run")  # the re-key step would delete it
    before = snapshot(card)
    for new_key in (False, True) if console_id else (False,):
        code, _, err = run_install(card, build, set_name, console_id, new_key=new_key)
        assert code == 1 and word in err and "nothing was changed" in err, err
        assert snapshot(card) == before and no_mac_key()


def test_a_build_of_unrecorded_set_is_refused_on_an_o_id(card, tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    data = make_file()
    (build / "rosalina.cxi").write_bytes(data)
    manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": CAP}
    (build / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (card / "luma").mkdir()
    code, _, err = run_install(card, build, None, "o1")
    assert code == 1 and "set unknown" in err and list((card / "luma").iterdir()) == [] and no_mac_key()


@pytest.mark.parametrize("set_name,console_id", [("old", "o1"), ("old-pack", "o2"), ("release", "n2")])
def test_the_right_set_is_installed_with_the_ids_own_key(card, tmp_path, set_name, console_id):
    build = make_build(tmp_path / "build", set_name)
    (card / "luma").mkdir()
    code, _, err = run_install(card, build, set_name, console_id)
    assert (code, err) == (0, "")
    assert module(card).read_bytes() == (build / install.set_files(set_name)[0]).read_bytes()
    assert config.read_rosalina_key(console_id) == (card / "luma" / "mcp" / "key.bin").read_bytes()


@pytest.mark.parametrize("console_id", ["n1", "o1"])
def test_a_drill_file_goes_to_any_id(card, tmp_path, console_id):
    stock = tmp_path / "stock.cxi"
    stock.write_bytes(make_file())
    build = tmp_path / "d"
    build.mkdir()
    cxi.make_drill(stock, CAP + 0x2000, build / "rosalina-drill.cxi")
    out = io.StringIO()
    install.install(install.FolderTarget(card), build, (), True, out, console_id=console_id)
    assert module(card).exists() and no_mac_key()


# ---------------------------------------------------------------------------------------------- update over the link
@pytest.fixture(autouse=True)
def the_update_run_never_starts(monkeypatch):
    """A refused `--apply` must not reach the run that sends (which would refuse some test builds for reasons of its own)."""
    monkeypatch.setattr(updatecmds.autoupdate, "run_flow", lambda *a, **k: pytest.fail("the update run was started"))


class Watched:
    """A scripted console that counts everything it is sent."""

    def __init__(self):
        self.staging = Staging()
        self.console = ScriptedConsole(KEY, self.staging.scenario)

    def target(self):
        return link.LinkTarget("127.0.0.1", KEY, self.console.port)

    def received_nothing(self):
        return self.staging.status_calls == 0 and self.staging.types == []


@pytest.fixture
def watched():
    made = Watched()
    yield made
    made.console.stop()


def quick_link(target):
    return link.Link(target, clock=WaitClock(200.0), io_timeout=5.0)


def plain_update(watched, build_dir, set_name, console_id):
    out, err = io.StringIO(), io.StringIO()
    code = run_update(out, err, target=watched.target(), build_dir=build_dir, set_name=set_name, console_id=console_id,
                      link_factory=quick_link)
    return code, err.getvalue()


def applied_update(watched, build_dir, set_name, console_id):
    out, err = io.StringIO(), io.StringIO()
    code = updatecmds.run_apply(out, err, target=watched.target(), set_name=set_name, build_dir=build_dir,
                                console_id=console_id, ask=no_question, is_tty=True, link_factory=quick_link)
    return code, err.getvalue()


@pytest.mark.parametrize("send", [plain_update, applied_update])
@pytest.mark.parametrize("set_name", ["old", "release"])
def test_no_update_over_the_link_to_an_o_id(watched, tmp_path, send, set_name):
    code, err = send(watched, make_build(tmp_path / "build", set_name), set_name, "o1")
    assert code == 2 and "use a card" in err, err
    assert watched.received_nothing()


@pytest.mark.parametrize("send", [plain_update, applied_update])
@pytest.mark.parametrize("console_id", [None, "n2"])
def test_the_old_set_is_not_sent_to_a_new_console(watched, tmp_path, send, console_id):
    code, err = send(watched, make_build(tmp_path / "build", "old"), "old", console_id)
    assert code == 2 and "set old" in err and "--console o1" in err, err
    assert watched.received_nothing()


def test_the_command_line_update_to_o1_sends_nothing(watched, tmp_path, capsys):
    config.write_console_config(config.ConsoleConfig("127.0.0.1"), path=config.console_toml_path("o1"))
    config.store_rosalina_key(KEY, "o1")
    build = make_build(tmp_path / "build", "old")
    for extra in ([], ["--apply"]):
        assert cli.main(["rosalina", "update", "--console", "o1", "--set", "old", "--build-dir", str(build), *extra]) == 2
        assert "use a card" in capsys.readouterr().err
    assert watched.received_nothing()


# ---------------------------------------------------------------------------------------------- record-running
def record(watched, build_dir, set_name, console_id):
    out, err = io.StringIO(), io.StringIO()
    data = (build_dir / install.set_files(set_name)[0]).read_bytes()
    code = updatecmds.run_record_running(out, err, target=watched.target(), set_name=set_name, build_dir=build_dir,
                                         console_id=console_id, ask=lambda _p: hashlib.sha256(data).hexdigest()[:8], is_tty=True,
                                         link_factory=quick_link)
    return code, err.getvalue()


@pytest.mark.parametrize("set_name,console_id", [("release", "o1"), ("auto", "o1"), ("old", "n1"), ("old", "n2")])
def test_record_running_refuses_a_set_that_does_not_fit_the_id(watched, tmp_path, set_name, console_id):
    code, err = record(watched, make_build(tmp_path / "build", set_name), set_name, console_id)
    assert code == 2 and "Nothing was changed" in err and f"set {set_name}" in err, err
    assert watched.received_nothing()


def test_record_running_accepts_the_old_set_on_an_o_id(tmp_path):
    build = make_build(tmp_path / "build", "old")
    sha4 = hashlib.sha256((build / install.set_files("old")[0]).read_bytes()).digest()[:4]
    payload = bytearray(status_payload(trial={"trial_state": 0, "running_sha4": sha4}))
    payload[0:2] = (266).to_bytes(2, "little")
    console = ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: lambda conn, _f: conn.ok(bytes(payload))}), caps=3 | 1 << 16)
    try:
        code, err = record(SimpleNamespace(target=lambda: link.LinkTarget("127.0.0.1", KEY, console.port)), build, "old", "o1")
    finally:
        console.stop()
    assert (code, err) == (0, "")


# ---------------------------------------------------------------------------------------------- remove
def test_remove_still_works_on_an_o_id(tmp_path):
    types = []

    def seen(reply):
        def handler(c, f):
            types.append(f.type)
            c.ok(reply)
        return handler

    console = ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: seen(status_payload(trial={"trial_state": 0})), frames.T_SELF_REMOVE: seen(b"")}),
                              caps=CAPS_TRIAL)
    try:
        out, err = io.StringIO(), io.StringIO()
        code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, console.port), assume_yes=True,
                          link_factory=quick_link, latch_dir=config.console_state_dir("o1"), console_id="o1")
    finally:
        console.stop()
    assert code == 0 and frames.T_SELF_REMOVE in types, err.getvalue()
