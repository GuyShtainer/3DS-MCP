"""Signing the unattended rules without a terminal (GUI-SITTING-PLAN 1.2, 1.3 and 4).

``check`` judges a draft once and keeps the bytes in memory; the draft is never read again. ``install`` hands exactly those
bytes and their SHA-256 to a constant root script behind macOS's own password window: ``osascript`` asks for the password,
so it is never seen here. No name, path or text of the draft becomes part of a command: the bytes travel as base64.

The root step also makes the **off file** beside the rules: empty, writable by everybody, with the append-only flag that
only root removes. ``off`` adds one line to it, with no password. When the flag does not hold on this Mac, ``off`` asks for
the password instead.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import tempfile
import threading
import tomllib
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, time, timedelta
from pathlib import Path

from threeds_mcp.manifests.registry import ManifestRegistry
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended import policycmd

OSASCRIPT = "/usr/bin/osascript"
OFF_OWNER = 0  # the uid and the flag the off file must have (tests: their own uid and the user's flag)
OFF_FLAG = stat.SF_APPEND
# GUI-SITTING-PLAN 1.1: the three tests are made on n1 and count for n2. o1 is here by the owner's word (2026-12-29: "just have
# full control on it"), with no test made on it: it runs another module build, which the daily message and the doctor say.
PROOF_CONSOLES = ("n1", "n2", "o1")
FULL_RECOVERIES = 6
_HIDDEN = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")

PASSWORD_HINT = "Type the password only right after your own click here. The window is called osascript."
NOTHING_CHANGED = "Nothing changed: the password window was closed."
BAD_PASSWORD = "Nothing changed: the password was not accepted."
ROOT_FAILED = "The install step failed. The card below says what is installed now."
MISMATCH = "What is installed is not what the card showed. Do not rely on it."
OFF_WILL_ASK = "Turning full control off will ask for your password."
INSTALLED = "The rules are installed."
OFF_DONE = "Full control is off."
OFF_ALREADY = "Full control was already off."

# The root scripts hold no double quote and no backslash, so each is an AppleScript text as it stands. Their arguments are
# $1 the file in base64, $2 its SHA-256 and $3 the ticket of the click
# (a file that Off and Quit remove: a password typed after that installs nothing); the folder is written in by ``apple_script``.
_INSTALL = (
    "set -uf; IFS=; tmp=; "  # no splitting: the folder's name holds a space
    "no() { /bin/rm -f $tmp; echo 'not installed'; exit 1; }; "
    "/usr/bin/install -d -o root -g wheel -m 0755 @DIR@ || no; "
    "tmp=$(/usr/bin/mktemp @DIR@/.unattended.XXXXXX) || no; "
    "printf %s $1 | /usr/bin/base64 -D > $tmp || no; "
    "sum=$(/usr/bin/shasum -a 256 $tmp) || no; [ ${sum%% *}x = $2x ] || no; "
    "/usr/sbin/chown root:wheel $tmp || no; /bin/chmod 644 $tmp || no; "
    "[ -f $3 ] || no; "
    # the old off file goes first: whatever fails from here on leaves no off file, so full control is off
    "if [ -e @OFF@ ]; then /usr/bin/chflags nosappnd @OFF@ || no; /bin/rm -f @OFF@ || no; fi; "
    "/bin/mv -f $tmp @DIR@/@POLICY@ || no; "
    "new=$(/usr/bin/mktemp @DIR@/.off.XXXXXX) && /usr/sbin/chown root:wheel $new && /bin/chmod 666 $new "
    "&& /bin/mv -f $new @OFF@ && /usr/bin/chflags sappnd @OFF@; "
    "[ -f $3 ] || echo off >> @OFF@; "  # the ticket went while this ran: off again
    "echo installed"
)
_OFF = (
    "set -u; "
    "if [ -e @OFF@ ]; then /usr/bin/chflags nosappnd @OFF@ || exit 1; fi; "
    "echo off >> @OFF@ && /usr/sbin/chown root:wheel @OFF@ && /bin/chmod 644 @OFF@ && echo off"
)


@dataclass(frozen=True)
class Checked:
    """A judged draft. ``lines`` is what the card shows; only when ``ok`` are ``data`` and ``sha256`` set."""

    ok: bool
    lines: tuple[str, ...]
    data: bytes = b""
    sha256: str = ""


@dataclass(frozen=True)
class Outcome:
    """How a step behind the card ended: ``code`` is a fixed word, ``text`` is for the card."""

    ok: bool
    code: str
    text: str


class PasswordWindow:
    """Runs one ``osascript`` at a time and can end it, so closing the app leaves no window behind."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._closed = False
        self.ticket: Path | None = None

    @property
    def open(self) -> bool:
        with self._lock:
            return self._process is not None

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        with self._lock:
            if self._closed:
                return 1, "", "(-128)"
            self._process = process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                       stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
        try:
            out, err = process.communicate()
        finally:
            with self._lock:
                if self._process is process:  # an Off may have opened its own window meanwhile
                    self._process = None
        return process.returncode, out, err

    def arm(self) -> None:
        """A click on On or Renew: a new ticket, which the root script wants to see before it installs."""
        with self._lock:
            self._withdraw()
            self.ticket = _new_ticket()

    def end(self) -> None:
        """Off: end the running ``osascript`` and withdraw the ticket, so its password installs nothing."""
        with self._lock:
            self._withdraw()
            if self._process is not None:
                self._process.kill()

    def close(self) -> None:
        """``end``, and start no other."""
        with self._lock:
            self._closed = True
        self.end()

    def _withdraw(self) -> None:
        if self.ticket is not None:
            self.ticket.unlink(missing_ok=True)


def _new_ticket() -> Path:
    fd, name = tempfile.mkstemp(prefix="guardapp-sign-")
    os.close(fd)
    return Path(name)


# --------------------------------------------------------------------------------------------------------- the script
def apple_script(body: str, folder: Path, *, admin: bool = True) -> str:
    """The constant AppleScript that runs ``body`` for the rules in ``folder`` with the two arguments of ``osascript``."""
    quoted = shlex.quote(str(folder))
    if any(mark in quoted for mark in '"\\'):
        raise ValueError("the rules folder cannot be quoted")
    shell = (body.replace("@OFF@", f"{quoted}/{pol.OFF_PATH.name}").replace("@DIR@", quoted)
             .replace("@POLICY@", pol.POLICY_PATH.name))  # fmt: skip
    rights = " with administrator privileges" if admin else ""
    return ("on run argv\n"
            f'do shell script "set -- " & quoted form of (item 1 of argv) & " " & quoted form of (item 2 of argv) '
            f'& " " & quoted form of (item 3 of argv) & "; " & '
            f'"{shell}"{rights}\n'
            "end run")


def _run_script(run: Callable[[list[str]], tuple[int, str, str]], body: str, first: str, second: str,
                ticket: str, done: str) -> Outcome | None:
    """None when the root step said ``done``; else how it ended."""
    try:
        code, out, err = run([OSASCRIPT, "-e", apple_script(body, pol.POLICY_PATH.parent), first, second, ticket])
    except OSError:
        return Outcome(False, "root_failed", ROOT_FAILED)
    if code == 0 and out.strip() == done:
        return None
    if "(-128)" in err:
        return Outcome(False, "cancelled", NOTHING_CHANGED)
    if "(-60005)" in err or "(-60007)" in err:  # what macOS says after wrong passwords; not tried on this Mac
        return Outcome(False, "password", BAD_PASSWORD)
    return Outcome(False, "root_failed", ROOT_FAILED)


# -------------------------------------------------------------------------------------------------------------- check
def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _hidden(text: str) -> bool:
    return any(c not in "\n\t" and unicodedata.category(c) in _HIDDEN for c in text)


def _refused(reason: str, lines: tuple[str, ...] = ()) -> Checked:
    return Checked(False, (f"refused: {reason}", *lines))


def _judge_draft(text: str) -> str:
    """Why the app will not sign this draft, before the usual check; "" when it may go on."""
    if _hidden(text):
        return "the draft holds a control or text-direction character"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return ""  # the usual check says so
    if any(_hidden(item.replace("\n", " ").replace("\t", " ")) for item in _strings(data)):
        return "a text in the draft holds a control or text-direction character"
    if "full_control" in data:
        return "the draft holds full_control; only the app writes it"
    proofs = data.get("proofs")
    if isinstance(proofs, dict) and proofs.get("rows"):
        return "the draft holds a proof row; only the app writes them"
    return ""


def _card_lines(found: policycmd.Review) -> tuple[str, ...]:
    return (*found.lines, "", "The whole file:", *found.data.decode("utf-8").split("\n"), f"SHA-256: {found.digest}")


def check(path: Path, *, today: date | None = None, reader: Callable[[str], str] = pol.read_gateway_record,
          registry: ManifestRegistry | None = None, git: Callable | None = None) -> Checked:
    """Judge the draft at ``path``. ``ok`` only when the card may have a Sign button."""
    today = today or date.today()
    try:
        text = policycmd.read_draft(path)
    except pol.PolicyError as exc:
        return _refused(str(exc))
    reason = _judge_draft(text)
    if reason:
        return _refused(reason)
    found = policycmd.review(text, today=today, reader=reader, registry=registry, git=git)
    if not found.ok:
        return Checked(False, found.lines)
    if not any(title.never_keys for title in found.policy.titles.values()):
        return _refused("no key combination is forbidden (never_keys) for any app", _card_lines(found))
    if not found.accepted:
        return _refused("no listed app has an accepted manifest", _card_lines(found))
    return Checked(True, _card_lines(found), found.data, found.digest)


# ------------------------------------------------------------------------------------------------------- full control
def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, list):
        return f"[{', '.join(map(_toml_value, value))}]"
    raise ValueError("the file holds a value that cannot be written again")


def _toml(table: Mapping[str, object], above: tuple[str, ...] = ()) -> list[str]:
    def key(name: str) -> str:
        return name if _BARE_KEY.fullmatch(name) else json.dumps(name, ensure_ascii=False)

    plain = [f"{key(k)} = {_toml_value(v)}" for k, v in table.items() if not isinstance(v, Mapping)]
    lines = [f"[{'.'.join(map(key, above))}]", *plain] if above else plain
    for name, value in table.items():
        if isinstance(value, Mapping):
            lines += ["", *_toml(value, (*above, name))]
    return lines


def full(checked: Checked, rows: Mapping[str, Mapping[str, object]], days: int, *, today: date | None = None,
         consoles: tuple[str, ...] = PROOF_CONSOLES) -> Checked:
    """``checked`` with the lines of full control, which only the app writes. ``rows`` is ``{row id: {"date": day,
    "build": number}}`` of the tests that passed; a restart with an app open only when the row SN-B9 is among them.

    The rules are written as wide as the guard app's switches can be moved (TOGGLES-PLAN 2): every tool switch on (one that
    needs test rows only with them), uncommitted builds allowed for every app, save writes for one with a save folder. What a
    chat may really do is then set by the switches."""
    today = today or date.today()
    if not checked.ok:
        return _refused("the draft was not accepted", checked.lines)
    if not 0 < days <= pol.MAX_TERM_DAYS:
        return _refused(f"full control runs 1 to {pol.MAX_TERM_DAYS} days")
    draft = tomllib.loads(checked.data.decode("utf-8"))
    wanted = {
        "full_control": True,
        **draft,
        "expires": today + timedelta(days=days),
        "tools": {key: all(row in rows for row in pol.REQUIRED_ROWS.get(key, ())) for key in draft["tools"]},
        "titles": {name: {**title, "install_uncommitted": True, **({"chats_may_save": True} if title["save_folder"] else {})}
                   for name, title in draft["titles"].items()},
        "latch": {"mode": "recover", "max_recoveries_per_day": FULL_RECOVERIES, "reboot_open_app": "SN-B9" in rows},
        "proofs": {"consoles": list(consoles),
                   "rows": {name: {"date": row["date"], "build": row["build"]} for name, row in rows.items()}},
    }
    try:
        text = "\n".join(_toml(wanted)) + "\n"
        if tomllib.loads(text) != wanted or _hidden(text):
            return _refused("the full-control file does not read back as the draft")
        pol.parse_policy(text, today=today)
    except pol.PolicyError as exc:
        return _refused(f"({exc.code}) {exc}")
    except (ValueError, tomllib.TOMLDecodeError):
        return _refused("the full-control file cannot be written")
    data = text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    return Checked(True, ("The whole file:", *text.split("\n"), f"SHA-256: {digest}"), data, digest)


# ----------------------------------------------------------------------------------------------------------- install
def off_path() -> Path:
    """The off file beside the rules: the loader's own name for it (``policy.OFF_PATH``), never one of this module's."""
    return pol.OFF_PATH


def flag_holds(path: Path) -> bool:
    """True when ``path`` can be added to and in no other way: the flag, the owner and both kinds of opening. Writes nothing."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != OFF_OWNER or not info.st_flags & OFF_FLAG:
        return False
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_NOFOLLOW))  # no truncation, nothing written
    except PermissionError:
        pass
    except OSError:
        return False
    else:
        return False  # it opened for plain writing, so it could be emptied
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW))
    except OSError:
        return False
    return True


def install(checked: Checked, *, run: Callable[[list[str]], tuple[int, str, str]] | None = None,
            fs: object = pol.REAL_FS, today: date | None = None) -> Outcome:
    """Install exactly ``checked.data`` behind the password window, then read it back."""
    if not checked.ok or hashlib.sha256(checked.data).hexdigest() != checked.sha256:
        return Outcome(False, "refused", "Nothing was installed: the rules were not accepted.")
    payload = base64.b64encode(checked.data).decode("ascii")
    held = getattr(run, "ticket", None)  # the window's, made at the click
    ticket = held or _new_ticket()
    try:
        if not ticket.exists():
            return Outcome(False, "cancelled", NOTHING_CHANGED)
        ended = _run_script(run or PasswordWindow(), _INSTALL, payload, checked.sha256, str(ticket), "installed")
    finally:
        if held is None:
            ticket.unlink(missing_ok=True)
    if ended is not None:
        return ended
    try:
        if fs.read_bytes(pol.POLICY_PATH) != checked.data:
            return Outcome(False, "mismatch", MISMATCH)
        pol.load_installed(today=today or date.today(), fs=fs)
    except OSError:
        return Outcome(False, "mismatch", MISMATCH)
    except pol.PolicyError as exc:
        return Outcome(False, "refused", f"Installed, but refused ({exc.code}): {exc}")
    return Outcome(True, "installed", INSTALLED if flag_holds(off_path()) else f"{INSTALLED} {OFF_WILL_ASK}")


def off(*, run: Callable[[list[str]], tuple[int, str, str]] | None = None) -> Outcome:
    """Turn full control off. No password when the flag holds; no other program can turn it on again."""
    path = off_path()
    try:
        if os.lstat(path).st_size:
            return Outcome(True, "already_off", OFF_ALREADY)
    except FileNotFoundError:
        return Outcome(True, "already_off", OFF_ALREADY)
    except OSError:
        pass
    if flag_holds(path):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            try:
                os.write(fd, b"off\n")
            finally:
                os.close(fd)
            if os.lstat(path).st_size:
                return Outcome(True, "off", OFF_DONE)
        except OSError:
            pass  # ask for the password
    ended = _run_script(run or PasswordWindow(), _OFF, "", "", "", "off")
    return ended or Outcome(True, "off", OFF_DONE)
