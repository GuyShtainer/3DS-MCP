"""The words of the card that turns full control on (GUI-SITTING-PLAN 1.2 and 1.5): pure text from the judged rules.

The order is the plan's: what the chats may do, what the owner gives up, the consoles by name and id, the end date, the apps,
the key combinations never sent, the dates of the tests, then the whole file and its hash. A sentence stands on the card only
when it is true for these rules.
"""

from __future__ import annotations

from datetime import date

from threeds_mcp.guardapp import pages, sign
from threeds_mcp.unattended import policy as pol

COPIES = "the save is copied to this Mac. The last 7 are kept, and the oldest good one."
NOT_SAVING = f"Off: chats cannot change the save files. They can still press Save inside the game. Before a chat first opens a game on a day, {COPIES}"
NOT_SAVING_SOME = "Off: chats cannot change the save folders the guard knows. They can still press Save inside a game."
TEST_NAMES = {"STOP-FRONT": "an app is in front", "STOP-KILL": "the keeper was stopped on purpose",
              "STOP-WIFI": "Wi-Fi off for 20 seconds", "SN-B9": "restart with testapp open"}  # fmt: skip
TEST_APP = "testapp"
SWITCHES_DECIDE = ("These rules are the widest limit: the switches in this app decide what a chat may really do, and some "
                   "start at Ask me or Off.")


def _and(names: list[str]) -> str:
    return " and ".join(names) if len(names) < 3 else f"{', '.join(names[:-1])} and {names[-1]}"


def _given_up(policy: pol.Policy) -> list[str]:
    games = [name for name in policy.titles if name != TEST_APP]
    lines = [f"Nobody looks before an app is installed or its permissions are accepted. Only {_and(list(policy.titles))}, "
             "only with a build record and a clean scan for saves and NAND.",
             "Builds do not have to be committed. A build that is lost cannot always be made again."]  # fmt: skip
    if policy.latch.reboot_open_app:
        lines.append("If a console gets stuck while a game is open, the guard restarts it. What was not saved is lost. At most "
                     f"{policy.latch.max_recoveries_per_day} times a day for each console.")  # fmt: skip
    else:
        lines.append("A console that locks while an app is open waits for you.")
    for name in games:
        copy = f" Before a chat first opens {name} on a day, {COPIES}" if policy.titles[name].save_folder else ""
        lines.append(f"The chats can press Save inside {name}. Your save there can be overwritten.{copy}")
    lines.append("This goes on when you are away or asleep, until you turn it off or the date passes.")
    return lines


def _saves(policy: pol.Policy) -> list[str]:
    lines = [f"The guard does not know where {name} keeps its save, so it makes no copy of it." for name, title in policy.titles.items()
             if name != TEST_APP and not title.save_folder]  # fmt: skip
    saving = [name for name, title in policy.titles.items() if title.chats_may_save]
    if saving:
        lines.append(f"On: a chat may write the save files of {_and(saving)}.")
    else:
        lines.append(NOT_SAVING_SOME if lines else NOT_SAVING)
    return lines


def _may_do(checked: sign.Checked, policy: pol.Policy, today: date) -> list[str]:
    """What the chats may do: the lines of the rules that get installed, then what the draft's review says of each app. The
    review's own lines about the rules are left out: they speak of the draft, which ends earlier and has no full control."""
    lines = checked.lines[: checked.lines.index("The whole file:")]
    ends = next(at for at, line in enumerate(lines) if line.startswith("Ends: "))
    return [*pol.describe(policy), f"Ends: {policy.expires} ({pol.days_left(policy, today)} days left)", *lines[ends + 1 :]]


def on_lines(checked: sign.Checked, full: sign.Checked, *, today: date) -> tuple[str, ...]:
    """``checked`` is the judged draft, ``full`` what ``sign.full`` made of it; ``full`` must be ok."""
    policy = pol.parse_policy(full.data.decode("utf-8"), today=today)
    said = _may_do(checked, policy, today)
    never = [f"Never sent while {name} is in front: {', '.join(sorted(title.never_keys))}."
             for name, title in policy.titles.items() if title.never_keys]  # fmt: skip
    consoles = ", ".join(f"{pages.name_of(ident)} ({ident})" for ident in policy.proofs.consoles)
    tests = [f"Test passed {row.passed_on:%d %b}: {TEST_NAMES.get(name, name)}." for name, row in sorted(policy.proofs.rows.items())]
    return (*said, SWITCHES_DECIDE, *_given_up(policy), *_saves(policy), f"Consoles: {consoles}. Any other console keeps the plain rules.",
            f"Runs until the end of {policy.expires:%d %b %Y}.", f"Apps: {_and(list(policy.titles))}.",
            *(never or ["Never sent: nothing."]), *tests, "", *full.lines)  # fmt: skip
