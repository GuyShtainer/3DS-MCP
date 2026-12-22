"""One FTP connection to the console's ftpd (FTP-PLAN sections 2, 3.4, 4.4). Blocking; the async layer runs it in a thread.

ftpd has no fences and its ``226`` proves nothing, so this module only moves bytes and names; the Mac's checks, the put's
temporary name and the read-back belong to the callers. What it promises:

- **Typed results.** Every operation returns :class:`Done` (with a ``value``), :class:`Absent` (``stat`` only: ftpd said "No such
  file or directory" to ``MLST``) or :class:`Fault`. No exception leaves the module; ``UnicodeDecodeError`` (a name on the card),
  ``ValueError`` (ftplib's answer to a line break in a path) and ``ConfigError`` (an unreadable ``[ftp]`` login) become faults.
- **No secrets in any text.** A fault's text is ours, never ftpd's words and never an exception's text; the password is read,
  sent and forgotten, and no attribute, ``repr`` or text carries it.
- **One deadline.** ``open`` fixes the end time; every socket wait is the smaller of ``WAIT_S`` and what is left, and a changing
  command waits at most ``CHANGE_WAIT_S``. A transfer checks the deadline between its reads and writes.
- **A fixed set of verbs** (:data:`VERBS`): no ``SITE`` (it changes ftpd's own login), no ``ABOR``, no ``NLST``.
- **One look.** It sends nothing before the whole banner ``220 Hello!``; a listener that stays silent is :data:`SILENT`.

A fault of a changing command whose answer never came has ``effect_unknown`` true: the command was sent and may have been done.
After any fault the connection is dead (``alive`` is false); a caller that wants to find out opens another one.
"""

from __future__ import annotations

import ftplib
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from threeds_mcp.config import ConfigError, read_ftp_login

FTPD_PORT = 5000
BANNER = "220 Hello!"
CONNECT_S = 1.5
BANNER_S = 1.5
WAIT_S = 5.0
CHANGE_WAIT_S = 3.0
DEFAULT_TOTAL_S = 30.0
MAX_ENTRIES = 500
CHUNK = 64 * 1024
VERBS = frozenset({
    "USER", "PASS", "FEAT", "TYPE", "OPTS", "PASV", "MLST", "MLSD", "SIZE", "RETR", "STOR", "MKD", "RMD", "DELE", "RNFR",
    "RNTO", "QUIT",
})  # fmt: skip
CHANGING = frozenset({"MKD", "RMD", "DELE", "RNFR", "RNTO"})
CHANGES_NAMES = frozenset({"MKD", "RMD", "DELE", "RNTO"})  # a sent one may have been done; RNFR only names the source
ABSENT_TEXT = "No such file or directory"

# Fault kinds. ``unreachable``: no connection; ``silent``: connected, no banner (FBI's Receive screen); ``not_ftpd``: another
# greeting or no MLST; ``login``: 430 or 530; ``lost``: the connection ended or an answer never came; ``error``: ftpd answered
# with an error number; ``deadline``: no time left; ``data_port``: the data connection could not be made; ``unsafe``: a path
# ftp cannot carry; ``too_big``: a read over its limit; ``short``: a read whose length is not the one ftpd announced;
# ``config``: the login settings cannot be read.
SILENT = "silent"

T = TypeVar("T")


@dataclass(frozen=True)
class Entry:
    """One name from ``MLST`` or ``MLSD``. ``name`` is raw (never cleaned); ``size`` is None for a folder."""

    name: str
    is_dir: bool
    size: int | None = None


@dataclass(frozen=True)
class Listing:
    """``MLSD`` result: at most ``MAX_ENTRIES`` entries; ``truncated`` when more existed (the connection is then closed)."""

    entries: tuple[Entry, ...]
    truncated: bool = False


@dataclass(frozen=True)
class Done(Generic[T]):
    """The operation finished; ``value`` is its answer."""

    value: T


@dataclass(frozen=True)
class Absent:
    """``MLST`` answered "No such file or directory": the name is not there."""


@dataclass(frozen=True)
class Fault:
    """The operation did not finish. ``code`` is ftpd's number when it answered one; ``text`` is ours and holds no secret."""

    kind: str
    text: str
    code: int | None = None
    effect_unknown: bool = False
    size: int | None = field(default=None, compare=False)


Result = Done[T] | Fault


def _code(exc: BaseException) -> int | None:
    head = str(exc.args[0])[:3] if exc.args else ""
    return int(head) if head.isdigit() else None


def _tail(exc: BaseException) -> str:
    return str(exc.args[0]).strip() if exc.args else ""


class FtpConn:
    """A logged-in connection. Build it with :meth:`open`; never share it between threads."""

    def __init__(self, ftp: ftplib.FTP, deadline: float, clock: Callable[[], float]) -> None:
        self._ftp = ftp
        self._deadline = deadline
        self._clock = clock
        self._data: socket.socket | None = None
        self.alive = True

    def __repr__(self) -> str:
        return f"<FtpConn alive={self.alive} left={self.remaining():.1f}s>"

    # --- opening -----------------------------------------------------------------------------------------------------
    @classmethod
    def open(
        cls,
        host: str,
        port: int = FTPD_PORT,
        *,
        total_s: float = DEFAULT_TOTAL_S,
        login: tuple[str, str] | None | str = "config",
        console_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Result[FtpConn]:
        """Look at the port, log in and prepare the session (``FEAT``, ``TYPE I``, ``OPTS MLST``).

        ``login="config"`` reads ``[ftp]`` of ``console.toml`` (or the two environment variables); a tuple is used as given;
        None logs in anonymously.
        """
        deadline = clock() + total_s
        if login == "config":
            try:
                login = read_ftp_login(console_id=console_id)
            except ConfigError:
                return Fault("config", "the ftpd login in console.toml cannot be read; check its [ftp] table")
        ftp = ftplib.FTP(encoding="utf-8")
        conn = cls(ftp, deadline, clock)
        try:
            return conn._look(host, port, login)  # type: ignore[arg-type]
        finally:
            if not conn.alive:
                conn._kill()

    def _look(self, host: str, port: int, login: tuple[str, str] | None) -> Result[FtpConn]:
        ftp = self._ftp
        left = self._left(CONNECT_S)
        if left <= 0:
            return self._die(Fault("deadline", "no time left to connect to ftpd"))
        try:
            ftp.sock = socket.create_connection((host, port), timeout=left)
        except (TimeoutError, OSError):
            return self._die(Fault("unreachable", "nothing answered on the FTP port"))
        ftp.af = ftp.sock.family
        ftp.host, ftp.port = host, port
        ftp.sock.settimeout(max(0.05, min(BANNER_S, self._left(BANNER_S))))
        ftp.file = ftp.sock.makefile("r", encoding=ftp.encoding)
        try:
            banner = ftp.getresp()
        except TimeoutError:
            return self._die(Fault(SILENT, "something on the FTP port did not greet like ftpd"))
        except (OSError, EOFError, ftplib.Error, UnicodeDecodeError):
            return self._die(Fault("not_ftpd", "the FTP port did not greet like ftpd"))
        if banner.strip() != BANNER:
            return self._die(Fault("not_ftpd", "the FTP port did not greet like ftpd"))
        fault = self._login(login)
        if fault is not None:
            return self._die(fault)
        for verb, arg in (("FEAT", ""), ("TYPE", "I"), ("OPTS", "MLST type;size;")):
            answer = self._command(verb, arg)
            if isinstance(answer, Fault):
                return self._die(answer)
            if verb == "FEAT" and "MLST" not in answer.value.upper():
                return self._die(Fault("not_ftpd", "the FTP port greeted like ftpd but has no MLST"))
        return Done(self)

    def _login(self, login: tuple[str, str] | None) -> Fault | None:
        user, password = login if login is not None else ("anonymous", "anonymous@")
        try:
            self._arm(WAIT_S)
            reply = self._ftp.sendcmd("USER " + user)
            if reply.startswith("3"):
                self._arm(WAIT_S)
                self._ftp.sendcmd("PASS " + password)
        except (ftplib.error_perm, ftplib.error_temp) as exc:
            code = _code(exc)
            if code in (430, 530):
                return Fault("login", "ftpd refused the login; fill [ftp] user and password in console.toml", code)
            return Fault("error", "ftpd refused the login step", code)
        except (ValueError, UnicodeError):
            return Fault("unsafe", "the login cannot be sent over FTP")
        except (TimeoutError, OSError, EOFError, ftplib.Error):
            return Fault("lost", "the connection to ftpd ended during the login")
        return None

    # --- time --------------------------------------------------------------------------------------------------------
    def remaining(self) -> float:
        """Seconds left of the connection's one deadline."""
        return self._deadline - self._clock()

    def _left(self, cap: float) -> float:
        return min(cap, self.remaining())

    def _arm(self, cap: float) -> None:
        if self._ftp.sock is not None:
            self._ftp.sock.settimeout(max(0.05, self._left(cap)))
        self._ftp.timeout = max(0.05, self._left(cap))

    # --- fault handling ----------------------------------------------------------------------------------------------
    def _die(self, fault: Fault) -> Fault:
        self.alive = False
        self._kill()
        return fault

    def _kill(self) -> None:
        self.alive = False
        for sock in (self._data, self._ftp.sock):
            if sock is not None:
                self._reset(sock)
        self._data = None
        self._ftp.sock = None  # type: ignore[assignment]
        self._ftp.file = None  # type: ignore[assignment]

    @staticmethod
    def _reset(sock: socket.socket) -> None:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def hard_close(self) -> None:
        """Reset the control and the data socket (``SO_LINGER`` 0): a command still in the send queue is thrown away."""
        self.alive = False
        self._kill()

    def close(self) -> None:
        """Say QUIT politely (best effort) and close."""
        if self.alive and self._ftp.sock is not None:
            try:
                self._arm(1.0)
                self._ftp.sendcmd("QUIT")
            except (OSError, EOFError, ftplib.Error, ValueError, UnicodeError):
                pass
        self.alive = False
        self._kill()

    def _failure(self, verb: str, exc: BaseException, *, sent_change: bool = False) -> Fault:
        """Map any exception of one command to a fault; the connection is dead afterwards.

        ``sent_change``: the command line of a changing verb (``CHANGES_NAMES``) was sent. Then only a clean refusal, an answer that
        starts with ``4`` or ``5`` and three digits, proves "not done"; every other fault is ``effect_unknown``.
        """
        refusal = isinstance(exc, (ftplib.error_perm, ftplib.error_temp)) and _code(exc) is not None
        unknown = sent_change and not refusal
        if isinstance(exc, (ftplib.error_perm, ftplib.error_temp)):
            return self._die(Fault("error", f"ftpd answered {_code(exc) or 'an error'} to {verb}", _code(exc), effect_unknown=unknown))
        if isinstance(exc, UnicodeError):
            return self._die(Fault("error", "ftpd sent a name that is not valid text", effect_unknown=unknown))
        if isinstance(exc, ValueError):
            return self._die(Fault("unsafe", "that path cannot be sent over FTP (a line break or a bad character)"))
        if self.remaining() <= 0:
            return self._die(Fault("deadline", f"the call ran out of time during {verb}", effect_unknown=unknown))
        if isinstance(exc, ftplib.Error):
            return self._die(Fault("error", f"ftpd answered {verb} with something not understood", effect_unknown=unknown))
        return self._die(Fault("lost", f"the connection to ftpd ended during {verb}", effect_unknown=unknown))

    # --- one command -------------------------------------------------------------------------------------------------
    def _check(self) -> Fault | None:
        if not self.alive:
            return Fault("lost", "the connection to ftpd is closed")
        if self.remaining() <= 0:
            return self._die(Fault("deadline", "no time left"))
        return None

    def _command(self, verb: str, arg: str = "") -> Result[str]:
        """Send one verb of the fixed set and return the whole reply text."""
        assert verb in VERBS, verb
        if (fault := self._check()) is not None:
            return fault
        self._arm(CHANGE_WAIT_S if verb in CHANGING else WAIT_S)
        try:
            return Done(self._ftp.sendcmd(f"{verb} {arg}" if arg else verb))
        except (ftplib.Error, OSError, EOFError, ValueError, UnicodeError) as exc:
            sent = verb in CHANGES_NAMES and (isinstance(exc, UnicodeDecodeError) or not isinstance(exc, ValueError))
            return self._failure(verb, exc, sent_change=sent)

    # --- looking -----------------------------------------------------------------------------------------------------
    def stat(self, path: str) -> Result[Entry] | Absent:
        """``MLST``: the entry at ``path``, or :class:`Absent` only for ftpd's "No such file or directory" to this command."""
        if (fault := self._check()) is not None:
            return fault
        self._arm(WAIT_S)
        try:
            text = self._ftp.sendcmd(f"MLST {path}")
        except ftplib.error_perm as exc:
            if _code(exc) == 550 and _tail(exc).endswith(ABSENT_TEXT):
                return Absent()
            return self._failure("MLST", exc)
        except (ftplib.Error, OSError, EOFError, ValueError, UnicodeError) as exc:
            return self._failure("MLST", exc)
        for line in text.splitlines():
            if line.startswith(" "):
                entry = _parse_facts(line.strip(), with_name=False)
                if entry is not None:
                    return Done(Entry(path.rstrip("/").rsplit("/", 1)[-1], entry.is_dir, entry.size))
        return self._die(Fault("error", "ftpd answered MLST with a line that is not understood"))

    def size(self, path: str) -> Result[int]:
        """``SIZE`` (binary mode is already set)."""
        answer = self._command("SIZE", path)
        if isinstance(answer, Fault):
            return answer
        parts = answer.value.split()
        if len(parts) == 2 and parts[0] == "213" and parts[1].isdigit():
            return Done(int(parts[1]))
        return self._die(Fault("error", "ftpd answered SIZE with something not understood"))

    def list(self, path: str) -> Result[Listing]:
        """``MLSD``: names, types and sizes; the folder's own ``cdir`` line is skipped; at most ``MAX_ENTRIES`` entries."""
        opened = self._transfer("MLSD", path)
        if isinstance(opened, Fault):
            return opened
        data = opened.value
        entries: list[Entry] = []
        pending = b""
        truncated = False
        try:
            while not truncated:
                chunk = self._recv(data)
                if not chunk:
                    break
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    entry = _parse_facts(raw.decode("utf-8").strip("\r"), with_name=True)
                    if entry is None:
                        continue
                    if len(entries) >= MAX_ENTRIES:
                        truncated = True
                        break
                    entries.append(entry)
        except (OSError, EOFError, UnicodeError) as exc:
            return self._failure("MLSD", exc)
        if pending and not truncated:  # the data ended in the middle of a line: a shorter list is not the folder's list
            return self._die(Fault("short", "ftpd ended the listing in the middle of an entry"))
        if truncated:  # ftpd's 226 would still be coming; close instead of sending anything (fact 7)
            self.hard_close()
            return Done(Listing(tuple(entries), True))
        return self._finish_transfer(data, "MLSD", Listing(tuple(entries)))

    # --- reading -----------------------------------------------------------------------------------------------------
    def read_all(self, path: str, *, limit: int) -> Result[bytes]:
        """``SIZE`` then ``RETR`` the whole file; the length received must equal the size announced, or no bytes are returned."""
        announced = self.size(path)
        if isinstance(announced, Fault):
            return announced
        if announced.value > limit:
            return Fault("too_big", f"the file is {announced.value} bytes, over the limit of {limit}", size=announced.value)
        opened = self._transfer("RETR", path)
        if isinstance(opened, Fault):
            return opened
        data = opened.value
        body = bytearray()
        try:
            while True:
                chunk = self._recv(data)
                if not chunk:
                    break
                body += chunk
                if len(body) > announced.value:
                    break
        except (OSError, EOFError) as exc:
            return self._failure("RETR", exc)
        if len(body) != announced.value:
            return self._die(Fault("short", f"ftpd sent {len(body)} of {announced.value} bytes", size=len(body)))
        return self._finish_transfer(data, "RETR", bytes(body))

    # --- writing -----------------------------------------------------------------------------------------------------
    def store(self, path: str, data: bytes) -> Result[None]:
        """``STOR`` ``data`` to ``path``. ftpd empties the target when it opens it. ``Done`` means only that ftpd said 226."""
        opened = self._transfer("STOR", path)
        if isinstance(opened, Fault):
            return opened
        sock = opened.value
        view = memoryview(data)
        try:
            for start in range(0, len(view), CHUNK):
                if self.remaining() <= 0:
                    return self._die(Fault("deadline", "the call ran out of time during STOR"))
                sock.settimeout(max(0.05, self._left(WAIT_S)))
                sock.sendall(view[start:start + CHUNK])
        except (OSError, EOFError) as exc:
            return self._failure("STOR", exc)
        return self._finish_transfer(sock, "STOR", None)

    # --- changing ----------------------------------------------------------------------------------------------------
    def mkdir(self, path: str) -> Result[None]:
        """``MKD``; any 2xx is success (257, or 250 in v3.2.1)."""
        return self._void("MKD", path)

    def rmdir(self, path: str) -> Result[None]:
        """``RMD``; ftpd answers ``550`` for a folder that is not empty."""
        return self._void("RMD", path)

    def delete(self, path: str) -> Result[None]:
        """``DELE`` a file."""
        return self._void("DELE", path)

    def rename_raw(self, source: str, target: str) -> Result[None]:
        """``RNFR`` then ``RNTO``, with no look: ftpd deletes whatever is at ``target`` first, so callers look before.

        ``effect_unknown`` is set only when ``RNTO`` was sent and its answer did not come.
        """
        first = self._void("RNFR", source, ok="3")
        if isinstance(first, Fault):
            return Fault(first.kind, first.text, first.code, effect_unknown=False)
        return self._void("RNTO", target)

    def _void(self, verb: str, arg: str, ok: str = "2") -> Result[None]:
        answer = self._command(verb, arg)
        if isinstance(answer, Fault):
            return answer
        if not answer.value.startswith(ok):  # a reply that is no refusal: the command may have run
            return self._die(Fault("error", f"ftpd answered {verb} with something not understood", effect_unknown=verb in CHANGES_NAMES))
        return Done(None)

    # --- transfers ---------------------------------------------------------------------------------------------------
    def _transfer(self, verb: str, path: str) -> Result[socket.socket]:
        assert verb in VERBS, verb
        if (fault := self._check()) is not None:
            return fault
        self._arm(WAIT_S)
        try:
            conn = self._ftp.transfercmd(f"{verb} {path}")
        except (ftplib.error_perm, ftplib.error_temp, ValueError, UnicodeError) as exc:
            return self._failure(verb, exc)
        except (TimeoutError, ConnectionRefusedError):
            return self._die(Fault("data_port", "the data connection to ftpd could not be made (is its data port blocked?)"))
        except (OSError, EOFError, ftplib.Error) as exc:
            return self._failure(verb, exc)
        self._data = conn
        return Done(conn)

    def _recv(self, sock: socket.socket) -> bytes:
        if self.remaining() <= 0:
            raise TimeoutError("deadline")
        sock.settimeout(max(0.05, self._left(WAIT_S)))
        return sock.recv(CHUNK)

    def _finish_transfer(self, sock: socket.socket, verb: str, value: T) -> Result[T]:
        try:
            sock.close()
        except OSError:
            pass
        self._data = None
        self._arm(WAIT_S)
        try:
            self._ftp.voidresp()
        except (ftplib.Error, OSError, EOFError, UnicodeError) as exc:
            return self._failure(verb, exc, sent_change=verb == "STOR")
        return Done(value)


def _parse_facts(line: str, *, with_name: bool) -> Entry | None:
    """One ``facts SP name`` line (``MLSD``) or the facts part of an ``MLST`` line; None for ``cdir`` / ``pdir`` / noise."""
    facts_text, sep, name = line.partition(" ")
    if with_name and not sep:
        return None
    facts = {}
    for item in facts_text.split(";"):
        key, eq, val = item.partition("=")
        if eq:
            facts[key.lower()] = val
    kind = facts.get("type", "").lower()
    if kind in ("cdir", "pdir") or kind not in ("file", "dir"):
        return None
    size = facts.get("size")
    return Entry(name, kind == "dir", int(size) if size is not None and size.isdigit() else None)
