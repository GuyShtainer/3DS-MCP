"""The example policy of docs/user (brief UN-FC3, step 6): a person copies it, so it must stay a policy the parser takes,
and a copy nobody edited must open nothing.

Each test names the change that must turn it red. The router address and the salt are made up.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from threeds_mcp.unattended.policy import REQUIRED_ROWS, Policy, PolicyError, check_draft, parse_policy, record_gateway

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs" / "user" / "unattended-policy.example.toml"
TEXT = EXAMPLE.read_text(encoding="utf-8")


def its_end_date() -> date:
    return date.fromisoformat(re.search(r"^expires = (\d{4}-\d{2}-\d{2})", TEXT, re.MULTILINE).group(1))


def parsed() -> Policy:
    return check_draft(TEXT, today=its_end_date())


def test_the_example_is_a_policy():
    """E1. Red when: a key is added to the parser or renamed."""
    assert parsed().enabled


def test_a_copy_nobody_edited_is_refused():
    """E2. Red when: the end date is moved ahead."""
    with pytest.raises(PolicyError) as refused:
        check_draft(TEXT, today=its_end_date() + timedelta(days=1))
    assert refused.value.code == "expired"
    # The line above follows the file's own date, so it cannot see the date moved ahead: the shipped day is pinned too.
    assert its_end_date() == date(2026, 12, 1)


def test_the_example_holds_nothing_real_and_nothing_risky():
    """E3. Red when: a real title id, a phone command, a router line or a risky switch is set."""
    policy = parsed()
    fake_ids = {line.split()[1] for line in (ROOT / "tools" / "r14_fake_ids.txt").read_text(encoding="utf-8").splitlines()
                if line.startswith("fake ")}
    title_ids = [title_id for title in policy.titles.values() for title_id in title.title_ids]
    assert title_ids and set(title_ids) <= fake_ids
    assert policy.notify_command == ()
    assert (policy.network.gateway_salt, policy.network.gateway_hash) == ("", "")
    assert policy.tools["install_own"] is False
    assert policy.latch.mode == "human"
    for switch in REQUIRED_ROWS:
        on = {"reboot_open_app": policy.latch.reboot_open_app, "full_control": policy.full_control}.get(switch)
        assert (policy.tools[switch] if on is None else on) is False, switch


def test_policy_check_can_fill_the_router_lines():
    """E4. Red when: a comment or the spacing breaks the pattern of one of the two empty lines."""
    router = ":".join(["02"] * 6)  # made up, and built here so no hardware address stands in a tracked file
    filled = record_gateway(TEXT, router, "0" * 32)
    network = parse_policy(filled, today=its_end_date()).network
    assert network.gateway_salt == "0" * 32 and len(network.gateway_hash) == 64
