"""The unattended policy file (brief UN-U0a; UNATTENDED-PLAN 6.1 rows P1 to P7 and P9).

Each test names the change that must turn it red. Every id, path and address here is made up; addresses are built at
run time so no address-shaped text is in the file.
"""

from datetime import date, timedelta

import pytest

from threeds_mcp.unattended import policy as pol

TODAY = date(2027, 1, 15)
TITLE_ID = "000400000F3DE7E0"
FIXTURE = """\
enabled = true
expires = 2027-03-01
consoles = "every-paired"            # or a list: ["n1", "o3"]
projects = ["/tmp/fake-project"]
notify_command = []                  # or ["/abs/program", "arg"]
[titles."fake-app"]
title_ids = ["000400000F3DE7E0"]
save_folder = "sdmc:/3ds/fake-app"   # "" for none
scan_ok = ["service cfg:s", "service ptm:sysm"]   # what the safety scan may find in this app; [] = nothing
[tools]                              # ten switches, all bool
input = true
screens = true
files_own = true
install_own = true
sound = true
stereo = true
debugger_own = false
wireless_off = false
room_mic = false
stimuli = false
[quiet_hours]
start = "23:00"
end = "08:00"
[network]
private_only = true
gateway_salt = ""                    # filled by record_gateway: 32 hex
gateway_hash = ""                    # 64 hex
[latch]
mode = "recover"                     # or "human"
max_recoveries_per_day = 6
reboot_open_app = false
[proofs]
consoles = ["n1"]                    # may be empty
[proofs.rows]                        # may be empty; row id = the date it passed and the module build it passed on
"W-H1" = { date = 2027-01-10, build = 5004 }
"""
WIRELESS_ROWS = ("W-H1", "W-H2", "W-H6", "W-H6b")


def edit(old: str, new: str, text: str = FIXTURE) -> str:
    """``text`` with one piece replaced; fails when the piece is not there once."""
    assert text.count(old) == 1, old
    return text.replace(old, new)


def parse(text: str = FIXTURE, today: date = TODAY) -> pol.Policy:
    return pol.parse_policy(text, today=today, draft=True)


def refused(call, *args, **kwargs) -> pol.PolicyError:
    with pytest.raises(pol.PolicyError) as caught:
        call(*args, **kwargs)
    return caught.value


def with_wireless(rows=WIRELESS_ROWS, switch: str = "true") -> str:
    """The fixture with ``wireless_off`` set and these rows, all passed on build 5004."""
    lines = "".join(f'"{row}" = {{ date = 2027-01-10, build = 5004 }}\n' for row in rows)
    text = edit('"W-H1" = { date = 2027-01-10, build = 5004 }\n', lines)
    return edit("wireless_off = false", f"wireless_off = {switch}", text)


# --- P2: strict keys
@pytest.mark.parametrize(("text", "code"), [
    (edit('projects = ["/tmp/fake-project"]\n', ""), "missing_key"),
    (edit("stimuli = false\n", "stimuli = false\nextra = false\n"), "unknown_key"),
    (edit("enabled = true", 'enabled = "yes"'), "bad_value"),
], ids=["missing", "unknown", "wrong-type"])
def test_p2_strict_keys(text, code):
    """Red when a missing key defaults."""
    assert refused(parse, text).code == code


def test_the_fixture_loads_and_ids_are_stored_upper_case():
    """No red proof: the plain load."""
    policy = parse(edit(TITLE_ID, TITLE_ID.lower()))
    assert policy.titles["fake-app"].title_ids == (TITLE_ID,)
    assert refused(pol.parse_policy, FIXTURE, today=TODAY).code == "bad_value"  # empty router lines need draft
    assert refused(parse, edit("enabled = true", "enabled = false")).code == "disabled"


# --- P6 and the build row
def test_p6_a_switch_without_every_row_is_refused_by_name():
    """Red when the table of required rows is skipped."""
    error = refused(parse, with_wireless(WIRELESS_ROWS[:3]))
    assert error.code == "proof_missing" and "W-H6b" in str(error)


def test_p6_the_rows_count_only_for_the_listed_consoles():
    """Red when the table of required rows is skipped."""
    policy = parse(with_wireless())
    assert pol.allows(policy, "n1", "wireless_off") and not pol.allows(policy, "o3", "wireless_off")
    assert pol.allows(policy, "o3", "input") and not pol.allows(policy, "n1", "debugger_own")


@pytest.mark.parametrize("text", [
    edit('"W-H1" =', '"W-H9" ='),
    edit("build = 5004", "build = 0"),
], ids=["unknown-row", "build-zero"])
def test_p6_bad_rows(text):
    """Red when the build is not read."""
    assert refused(parse, text).code == "bad_value"


def test_build_an_older_proof_informs_and_never_refuses():
    """Red when ``allows`` compares the build, or rows of a switched-off switch are listed."""
    policy = parse(with_wireless())
    for running, listed in ((5004, []), (5010, list(WIRELESS_ROWS))):
        assert pol.allows(policy, "n1", "wireless_off")
        assert pol.proofs_on_other_build(policy, running) == listed
    assert pol.proofs_on_other_build(parse(with_wireless(switch="false")), 5010) == []


# --- P9: scan finds
@pytest.mark.parametrize(("finds", "code"), [
    (None, None),
    ("[]", None),
    ('["nand x"]', "bad_value"),
    ('["secure_value x"]', "bad_value"),
], ids=["fixture", "empty", "nand", "secure_value"])
def test_p9_only_service_and_system_call_finds_can_be_allowed(finds, code):
    """Red when the form check of ``scan_ok`` goes."""
    text = FIXTURE if finds is None else edit('["service cfg:s", "service ptm:sysm"]', finds)
    if code is None:
        parse(text)
    else:
        assert refused(parse, text).code == code


# --- latch mode
def test_latch_recover_loads_now(monkeypatch):
    """Red when the constant starts False."""
    assert parse().latch.mode == "recover"
    assert refused(parse, edit('mode = "recover"', 'mode = "auto"')).code == "bad_value"
    monkeypatch.setattr(pol, "RECOVER_ALLOWED", False)
    assert refused(parse).code == "recover_not_signed"


# --- P7: consoles
def test_p7_every_paired_covers_a_console_added_later():
    """Red when the ids are stored at load."""
    policy = parse()
    assert pol.covers(policy, "n1", ("n1",)) and not pol.covers(policy, "o3", ("n1",))
    assert pol.covers(policy, "o3", ("n1", "o3"))
    listed = parse(edit('consoles = "every-paired"', 'consoles = ["n1"]'))
    assert pol.covers(listed, "n1", ("n1", "o3")) and not pol.covers(listed, "o3", ("n1", "o3"))
    assert not pol.covers(listed, "n1", ("o3",)) and not pol.covers(policy, "x9", ("n1", "o3"))
