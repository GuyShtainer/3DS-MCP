"""B5 N2, netlog.py: T9 (stdlib-only, 3.10-safe), T11 (scrubbed log entry, secret-name pin), T12 (after-stop reader).

No socket and no console: entries are built from crafted requests; every address is built at run time.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from threeds_mcp.netfix import netlog
from threeds_mcp.run import redact

NETLOG = Path(netlog.__file__)
ALLOWED_IMPORTS = {"__future__", "dataclasses", "hashlib", "json", "os", "re", "threading", "typing", "collections"}
FIXTURE_HOST = ".".join(["10", "20", "30", "40"])  # built at run time: no literal address in a tracked file
CONSOLE_HOST = ".".join(["10", "20", "30", "50"])
EMAIL = "someone" + "@" + "example.org"
BODY = ("note to " + EMAIL + " via " + FIXTURE_HOST).encode()


def _entry(**over):
    args = dict(
        t_ms=12, service="api", peer=CONSOLE_HOST, method="POST", path="/data?token=abc123&page=2",
        headers=[("Host", FIXTURE_HOST + ":8080"), ("Authorization", "Bearer s3cret-value"), ("Cookie", "sid=zzz")],
        body=BODY, matched="* /data", reply="200", unexpected=False, bind_host=FIXTURE_HOST, console_host=CONSOLE_HOST,
    )
    args.update(over)
    return netlog.build_entry(**args)


# T9 (netlog half) -------------------------------------------------------------------------------------------------

def test_netlog_imports_only_the_stdlib_allowlist_and_compiles_for_3_10():
    source = NETLOG.read_text()
    tree = ast.parse(source, feature_version=(3, 10))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= ALLOWED_IMPORTS, roots - ALLOWED_IMPORTS
    assert "tomllib" not in roots and "threeds_mcp" not in roots


# T11 --------------------------------------------------------------------------------------------------------------

def test_the_entry_has_the_planned_keys_and_the_raw_body_hash():
    entry = _entry()
    assert list(entry) == ["t_ms", "service", "peer", "method", "path", "header_names", "body_len", "body_sha256",
                           "body_head", "matched", "reply", "unexpected"]
    assert entry["body_len"] == len(BODY)
    assert entry["body_sha256"] == hashlib.sha256(BODY).hexdigest()  # of the raw body, not the scrubbed head
    assert entry["header_names"] == ["Host", "Authorization", "Cookie"]


def test_planted_strings_are_absent_and_placeholders_present():
    line = json.dumps(_entry())
    for planted in (FIXTURE_HOST, CONSOLE_HOST, EMAIL, "abc123", "s3cret-value", "sid=zzz"):
        assert planted not in line
    entry = _entry()
    assert "[fixture address]" in entry["body_head"] and "[console address]" in entry["peer"]
    assert "token=[redacted]" in entry["path"] and "page=2" in entry["path"]
    assert netlog.scrub_header("Host", FIXTURE_HOST + ":8080", FIXTURE_HOST, CONSOLE_HOST) == "[fixture address]"
    assert netlog.scrub_header("Authorization", "Bearer s3cret-value", FIXTURE_HOST, CONSOLE_HOST) == "[redacted]"
    assert netlog.scrub_header("Cookie", "sid=zzz", FIXTURE_HOST, CONSOLE_HOST) == "[redacted]"
    assert netlog.scrub_header("X-Seen", "from " + CONSOLE_HOST, FIXTURE_HOST, CONSOLE_HOST) == "from [console address]"


def test_a_binary_body_has_no_head_and_a_text_head_is_cut_at_128_bytes():
    assert _entry(body=b"\x00\x01\x02binary")["body_head"] == ""
    assert len(_entry(body=b"a" * 400)["body_head"].encode()) == 128


def test_netlog_is_secret_key_agrees_with_redact_on_every_token():
    assert netlog.SECRET_TOKENS == redact.SECRET_TOKENS
    assert netlog.SECRET_PAIRS == redact.SECRET_PAIRS
    assert netlog.SECRET_WHOLE == redact.SECRET_WHOLE
    names = list(redact.SECRET_TOKENS | redact.SECRET_WHOLE)
    names += ["-".join(pair) for pair in redact.SECRET_PAIRS] + ["x_" + t + "_y" for t in redact.SECRET_TOKENS]
    names += ["X-Api-Key", "sessionId", "AuthToken", "Content-Type", "Host", "exit_code", "page", "user-agent", ""]
    for name in names:
        assert netlog.is_secret_key(name) == redact.is_secret_key(name), name


# the writer -------------------------------------------------------------------------------------------------------

def test_the_writer_appends_private_lines_and_stops_at_the_cap(tmp_path):
    path = netlog.log_path(tmp_path / "run")
    assert path.endswith(os.path.join("net", "requests.jsonl"))
    lock, seen = threading.Lock(), []
    writer = netlog.LogWriter(path, lock, cap=700)
    results = [writer.append(_entry(t_ms=i), update=seen.append) for i in range(6)]
    writer.close()
    assert results[0] == "ok" and results[-1] == "capped" and writer.log_capped == results.count("capped") > 0
    assert seen == results  # the update hook ran for each outcome, under the lock
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
    assert os.path.getsize(path) <= 700
    assert netlog.read_log(path).lines == results.count("ok")


def test_the_writer_refuses_a_link_in_place_of_the_log(tmp_path):
    path = Path(netlog.log_path(tmp_path / "run"))
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(netlog.LogRefused):
        netlog.LogWriter(str(path), threading.Lock()).append(_entry())


def test_the_log_folder_inside_a_git_tree_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(netlog.LogRefused):
        netlog.log_path(tmp_path / "run")


# T12 --------------------------------------------------------------------------------------------------------------

def _good(i: int) -> bytes:
    return netlog.encode_line(_entry(t_ms=i))


def test_the_reader_counts_lines_of_a_clean_log(tmp_path):
    path = tmp_path / "ok.jsonl"
    path.write_bytes(_good(1) + _good(2))
    result = netlog.read_log(str(path))
    assert (result.lines, result.torn, result.unreadable_line) == (2, False, None) and len(result.entries) == 2


def test_the_reader_reports_a_torn_last_line_with_its_number(tmp_path):
    path = tmp_path / "torn.jsonl"
    path.write_bytes(_good(1) + _good(2) + _good(3)[:40])
    result = netlog.read_log(str(path))
    assert (result.lines, result.torn, result.unreadable_line) == (2, True, 3)


def test_the_reader_reports_an_unparsable_line_mid_file_with_its_number(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_bytes(_good(1) + b"{not json}\n" + _good(3))
    result = netlog.read_log(str(path))
    assert result.unreadable_line == 2 and result.torn is False and len(result.entries) == 1


def test_the_reader_reports_a_missing_log_without_raising(tmp_path):
    result = netlog.read_log(str(tmp_path / "none.jsonl"))
    assert result.missing and result.lines == 0
