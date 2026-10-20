"""``setup --claude-code``: the printed block, the merge, the y prompt, the version check."""

import io
import json

from threeds_mcp.cli import main
from threeds_mcp.fence import setup

PY = "/opt/py/bin/python3"


def go(home, *, answer="y", tty=True, version=(2, 1, 300)):
    out = io.StringIO()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return answer

    code = setup.run_setup(home=home, out=out, is_tty=tty, ask=ask, version=lambda: version, python=PY)
    return code, out.getvalue(), asked


def settings(home):
    return home / ".claude" / "settings.json"


def test_block_shape():
    handler = setup.hook_block(PY)["hooks"]["PreToolUse"][0]
    assert handler["matcher"] == "mcp__.*__n3ds_.*"
    assert handler["hooks"] == [{"type": "command", "command": f"{PY} -P -m threeds_mcp hook pretooluse",
                                 "timeout": 10, "onFailure": "block"}]


def test_command_quotes_a_path_with_spaces():
    assert setup.hook_command("/a b/python").startswith("'/a b/python' -P -m")


def test_writes_only_after_y_and_keeps_bak_and_other_hooks(tmp_path):
    other = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "keep"}]}],
                                     "Stop": [{"hooks": [{"type": "command", "command": "s"}]}]}}
    settings(tmp_path).parent.mkdir()
    settings(tmp_path).write_text(json.dumps(other))
    code, out, _ = go(tmp_path)
    assert code == 0 and "wrote" in out
    new = json.loads(settings(tmp_path).read_text())
    assert new["model"] == "x" and new["hooks"]["Stop"] == other["hooks"]["Stop"]
    assert new["hooks"]["PreToolUse"][0] == other["hooks"]["PreToolUse"][0]
    assert new["hooks"]["PreToolUse"][1]["matcher"] == "mcp__.*__n3ds_.*"
    assert json.loads(settings(tmp_path).with_name("settings.json.bak").read_text()) == other


def test_nothing_written_without_y(tmp_path):
    for answer in ("", "n", "yes please", "Y x"):
        code, out, asked = go(tmp_path, answer=answer)
        assert code == 0 and asked and not settings(tmp_path).exists() and "nothing written" in out


def test_nothing_written_without_a_tty(tmp_path):
    code, out, asked = go(tmp_path, tty=False)
    assert code == 0 and not asked and not settings(tmp_path).exists() and '"onFailure": "block"' in out


def test_rerun_replaces_our_entry_not_duplicates(tmp_path):
    go(tmp_path)
    go(tmp_path)
    groups = json.loads(settings(tmp_path).read_text())["hooks"]["PreToolUse"]
    assert len(groups) == 1


def test_bad_existing_json_refused_untouched(tmp_path):
    settings(tmp_path).parent.mkdir()
    settings(tmp_path).write_text("{oops")
    code, out, asked = go(tmp_path)
    assert code == 2 and not asked and settings(tmp_path).read_text() == "{oops"


def test_old_claude_refused_but_prints_nothing_written(tmp_path):
    code, out, asked = go(tmp_path, version=(2, 1, 294))
    assert code == 1 and "older than 2.1.295" in out and not asked and not settings(tmp_path).exists()


def test_exact_minimum_ok_and_unreadable_version_prints_but_writes_nothing(tmp_path):
    # Decision H14: an unreadable version prints the block and writes nothing.
    assert go(tmp_path, version=(2, 1, 295), answer="n")[0] == 0
    code, out, asked = go(tmp_path, version=None, answer="y")
    assert code == 1 and "could not be read" in out and "PreToolUse" in out
    assert not asked and not settings(tmp_path).exists()
    assert "checked claude binary" in out and "VS Code extension" in out


def test_claude_version_parses_and_uses_devnull(monkeypatch):
    calls = {}

    def fake_run(cmd, **kw):
        calls.update(kw)
        return type("R", (), {"stdout": "2.1.301 (Claude Code)\n"})()

    monkeypatch.setattr(setup.shutil, "which", lambda name: "/bin/claude")
    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    assert setup.claude_version() == (2, 1, 301)
    assert calls["stdin"] == setup.subprocess.DEVNULL and calls["stdout"] == setup.subprocess.PIPE and calls["timeout"]
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup.claude_version() is None


def test_cli_setup_claude_code_non_tty_touches_nothing(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(setup, "claude_version", lambda: (2, 1, 300))
    assert main(["setup", "--claude-code"]) == 0  # stdin under pytest is not a TTY
    assert "PreToolUse" in capsys.readouterr().out
    assert not (tmp_path / ".claude").exists()


def test_cli_setup_needs_a_mode(capsys):
    assert main(["setup"]) == 2
