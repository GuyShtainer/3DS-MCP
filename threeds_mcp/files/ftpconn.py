"""One FTP connection to the console's ftpd (FTP-PLAN sections 2, 3.4, 4.4). Blocking; the async layer runs it in a thread.

ftpd has no fences and its ``226`` proves nothing, so this module only moves bytes and names; the Mac's checks, the put's
temporary name and the read-back belong to the callers. What it promises:

- **Typed results.** Every operation returns :class:`Done` (with a ``value``), :class:`Absent` (``stat`` only: ftpd said "No such
  file or directory" to ``MLST``) or :class:`Fault`. No exception leaves the module; ``UnicodeDecodeError`` (a name on the card),
  ``ValueError`` (ftplib's answer to a line break in a path) and ``ConfigError`` (an unreadable ``[ftp]`` login) become faults.
- **No secrets in any text.** A fault's text is ours, never ftpd's words and never an exception's text; the password is read,
  sent and forgotten, and no attribute, ``repr`` or text carries it.
- **One deadline.** ``open`` fixes the end time; every socket wait is the smaller of ``WAIT_S`` and what is left, and a changing
  command waits at most ``CHANGE_WAIT_S``. A transfer checks the deadline between its reads and writes. A job's connection
  (``total_s=None``) has no end time: instead every wait after the login may last ``SILENCE_S``, and that much silence is a fault.
- **Streaming.** :meth:`FtpConn.fetch` and :meth:`FtpConn.store_from` hold one ``CHUNK`` at a time. Their ``stop`` is asked
  before each piece; a stop closes **both** connections (no ``ABOR``), so the caller opens a new one.
- **A fixed set of verbs** (:data:`VERBS`): no ``SITE`` (it changes ftpd's own login), no ``ABOR``, no ``NLST``.
- **One look.** It sends nothing before the whole banner ``220 Hello!``; a listener that stays silent is :data:`SILENT`.

A fault of a changing command whose answer never came has ``effect_unknown`` true: the command was sent and may have been done.
After any fault the connection is dead (``alive`` is false); a caller that wants to find out opens another one.
"""

from __future__ import annotations

import ftplib
import math
import re
import select
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from threeds_mcp.config import ConfigError, read_ftp_login
from threeds_mcp.files.paths import key, strip_unprintable

FTPD_PORT = 5000
BANNER = "220 Hello!"
CONNECT_S = 1.5
BANNER_S = 1.5
WAIT_S = 5.0
CHANGE_WAIT_S = 3.0
DEFAULT_TOTAL_S = 30.0
SILENCE_S = 20.0  # a connection with no total limit: this much silence is a fault
MAX_ENTRIES = 500
CHUNK = 64 * 1024
VERBS = frozenset({
    "USER", "PASS", "FEAT", "TYPE", "OPTS", "PASV", "MLST", "MLSD", "SIZE", "RETR", "STOR", "MKD", "RMD", "DELE", "RNFR",
    "RNTO", "QUIT", "REST",
})  # fmt: skip
CHANGING = frozenset({"MKD", "RMD", "DELE", "RNFR", "RNTO"})
CHANGES_NAMES = frozenset({"MKD", "RMD", "DELE", "RNTO"})  # a sent one may have been done; RNFR only names the source
ABSENT_TEXT = "No such file or directory"
# ftpd's two 426 texts that are about the data connection (master, ftpSession.cpp); every other 426 to STOR is the card's answer
LINK_426 = ("Data connection failed", "Connection broken during transfer")
ABORTED_426 = "Transfer aborted"  # the answer to an abort
NO_SPACE = "No space left on device"  # strerror's words: only they say the card is full
TITLE_WORD = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{32}|[0-9A-Fa-f]{16})(?![0-9A-Fa-f])")
WORDS_MAX = 100

# Fault kinds. ``unreachable``: no connection; ``silent``: connected, no banner (FBI's Receive screen); ``not_ftpd``: another
# greeting or no MLST; ``login``: 430 or 530; ``lost``: the connection ended or an answer never came; ``error``: ftpd answered
# with an error number; ``deadline``: no time left; ``data_port``: the data connection could not be made; ``unsafe``: a path
# ftp cannot carry; ``too_big``: a read over its limit; ``short``: a read whose length is not the one ftpd announced;
# ``config``: the login settings cannot be read; ``stopped``: the caller's ``stop`` said so; ``local``: the caller's ``sink``
# or ``source`` raised ``OSError``.
SILENT = "silent"
STOPPED = "stopped"
LOCAL = "local"

T = TypeVar("T")


class _Replies:
    """The control connection's reply reader, in place of ``ftplib``'s buffered file (FTPFIX m1, m3). It keeps its own bytes, so
    :meth:`pending` can tell an extra line from the answer to the next command, and every line has its own time limit (``cap``, set by
    the caller) that never runs past the connection's one deadline: a server that sends one byte at a time cannot stretch a call."""

    def __init__(self, sock: socket.socket, left: Callable[[], float], clock: Callable[[], float]) -> None:
        self._sock, self._left, self._clock = sock, left, clock
        self._buf = bytearray()
        self.cap = BANNER_S

    def pending(self) -> bool:
        """True when bytes wait that no command asked for (kept here, or readable on the socket, or the peer has closed)."""
        if self._buf:
            return True
        try:
            look = select.poll()  # not select.select: that raises for a socket numbered 1,024 or more, which read as an unasked line
            look.register(self._sock, select.POLLIN)
            return bool(look.poll(0))
        except (OSError, ValueError):
            return True

    def readline(self, size: int = -1) -> str:
        line_end = self._clock() + self.cap
        while b"\n" not in self._buf and (size < 0 or len(self._buf) < size):
            wait = min(line_end - self._clock(), self._left())
            if wait <= 0:
                raise TimeoutError("reply line took too long")
            self._sock.settimeout(max(0.05, wait))
            chunk = self._sock.recv(4096)
            if not chunk:
                break
            self._buf += chunk
        cut = self._buf.find(b"\n") + 1 or len(self._buf)
        if size >= 0:
            cut = min(cut, size)
        line, self._buf = bytes(self._buf[:cut]), self._buf[cut:]
        return line.decode("utf-8")

    def close(self) -> None:
        self._buf.clear()


@dataclass(frozen=True)
class Entry:
    """One name from ``MLST`` or ``MLSD``. ``name`` is raw (never cleaned); ``size`` is None for a folder."""

    name: str
    is_dir: bool
    size: int | None = None
    modify: str | None = field(default=None, compare=False)  # ftpd's ``Modify`` fact as sent (the card's time of the last write), None when it gives none


@dataclass(frozen=True)
class Listing:
    """``MLSD`` result: at most ``MAX_ENTRIES`` entries; ``truncated`` when more existed (the connection is then closed)."""

    entries: tuple[Entry, ...]
    truncated: bool = False
    unread: int = 0  # lines of the listing that could not be read (no type, a type that is neither file nor folder): they are not in ``entries``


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
    words: str = field(default="", compare=False)  # ftpd's own words of a 426 that is not the link's, cleaned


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
        self._no_limit = deadline == math.inf
        self._clock = clock
        self._data: socket.socket | None = None
        self._replies: _Replies | None = None
        self.alive = True
        self.last_fault: Fault | None = None  # what killed the connection

    def __repr__(self) -> str:
        return f"<FtpConn alive={self.alive} left={self.remaining():.1f}s>"

    # --- opening -----------------------------------------------------------------------------------------------------
    @classmethod
    def open(
        cls,
        host: str,
        port: int = FTPD_PORT,
        *,
        total_s: float | None = DEFAULT_TOTAL_S,
        login: tuple[str, str] | None | str = "config",
        console_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Result[FtpConn]:
        """Look at the port, log in and prepare the session (``FEAT``, ``TYPE I``, ``OPTS MLST``).

        ``login="config"`` reads ``[ftp]`` of ``console.toml`` (or the two environment variables); a tuple is used as given;
        None logs in anonymously. ``total_s=None``: no total limit, only silence is a fault.
        """
        deadline = math.inf if total_s is None else clock() + total_s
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
        except UnicodeError:  # a badly formed name in the settings (never put the name in a text)
            return self._die(Fault("config", "the console's address in the settings cannot be used as a name; check the address in console.toml"))
        except (TimeoutError, OSError):
            return self._die(Fault("unreachable", "nothing answered on the FTP port"))
        ftp.af = ftp.sock.family
        ftp.host, ftp.port = host, port
        ftp.sock.settimeout(max(0.05, min(BANNER_S, self._left(BANNER_S))))
        self._replies = _Replies(ftp.sock, self.remaining, self._clock)
        self._replies.cap = max(0.05, self._left(BANNER_S))
        ftp.file = self._replies  # type: ignore[assignment]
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
        for verb, arg in (("FEAT", ""), ("TYPE", "I"), ("OPTS", "MLST type;size;modify;")):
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

    def _wait(self, cap: float) -> float:
        """The longest one wait may last: ``cap``, or ``SILENCE_S`` on a connection with no total limit."""
        return SILENCE_S if self._no_limit else cap

    def _arm(self, cap: float) -> None:
        if self._replies is not None:
            self._replies.cap = max(0.05, self._left(cap))  # one time limit per reply line, never past the deadline
        if self._ftp.sock is not None:
            self._ftp.sock.settimeout(max(0.05, self._left(cap)))
        self._ftp.timeout = max(0.05, self._left(cap))

    # --- fault handling ----------------------------------------------------------------------------------------------
    def _die(self, fault: Fault) -> Fault:
        self.last_fault = fault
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
            code, said = _code(exc), _tail(exc)[4:]
            if code == 451 or (code == 426 and said in LINK_426):  # ftpd's data connection failed: a drop like any other
                return self._die(Fault("lost", f"ftpd answered {code} to {verb}: the data connection broke", code, effect_unknown=unknown))
            words = TITLE_WORD.sub("<id>", strip_unprintable(said))[:WORDS_MAX] if code == 426 else ""
            return self._die(Fault("error", f"ftpd answered {code or 'an error'} to {verb}", code, effect_unknown=unknown, words=words))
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
        if self._replies is not None and self._replies.pending():  # a line nobody asked for must never be taken as the next answer (m1)
            return self._die(Fault("lost", "ftpd sent a reply that no command asked for; the connection was dropped"))
        return None

    def _refusal_instead(self, exc: BaseException) -> BaseException:
        """A send that broke: ftpd may have said why on the control connection (426: the card is full). Else ``exc``."""
        if self._ftp.sock is None:
            return exc
        try:
            self._ftp.sock.settimeout(2.0)
            self._ftp.voidresp()
        except (ftplib.error_perm, ftplib.error_temp) as refusal:
            return refusal
        except (ftplib.Error, OSError, EOFError, ValueError, UnicodeError):
            pass
        return exc

    def _command(self, verb: str, arg: str = "") -> Result[str]:
        """Send one verb of the fixed set and return the whole reply text."""
        assert verb in VERBS, verb
        if (fault := self._check()) is not None:
            return fault
        self._arm(self._wait(CHANGE_WAIT_S if verb in CHANGING else WAIT_S))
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
        self._arm(self._wait(WAIT_S))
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
                    last = path.rstrip("/").rsplit("/", 1)[-1]
                    if entry.name and path != "/" and key(entry.name) not in (key(path), key(last)):  # m2: the answer must be about this name
                        return self._die(Fault("error", "ftpd answered MLST about another name than the one asked"))
                    return Done(Entry(last, entry.is_dir, entry.size, entry.modify))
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

    def list(self, path: str, *, limit: int | None = MAX_ENTRIES) -> Result[Listing]:
        """``MLSD``: names, types and sizes; the folder's own ``cdir`` line is skipped; at most ``limit`` entries (None: all)."""
        opened = self._transfer("MLSD", path)
        if isinstance(opened, Fault):
            return opened
        data = opened.value
        entries: list[Entry] = []
        pending = b""
        truncated = False
        unread = 0
        try:
            while not truncated:
                chunk = self._recv(data)
                if not chunk:
                    break
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    text = raw.decode("utf-8").strip("\r")
                    entry = _parse_facts(text, with_name=True)
                    if entry is None:
                        unread += 1 if _unreadable(text) else 0
                        continue
                    if limit is not None and len(entries) >= limit:
                        truncated = True
                        break
                    entries.append(entry)
        except (OSError, EOFError, UnicodeError) as exc:
            return self._failure("MLSD", exc)
        if pending and not truncated:  # the data ended in the middle of a line: a shorter list is not the folder's list
            return self._die(Fault("short", "ftpd ended the listing in the middle of an entry"))
        if truncated:  # ftpd's 226 would still be coming; close instead of sending anything (fact 7)
            self.hard_close()
            return Done(Listing(tuple(entries), True, unread))
        return self._finish_transfer(data, "MLSD", Listing(tuple(entries), False, unread))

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

    def fetch(self, path: str, sink: Callable[[bytes], None], *, start: int = 0, stop: Callable[[], bool]) -> Result[int]:
        """``RETR`` from byte ``start`` into ``sink``, at most ``CHUNK`` bytes a call. The value is the bytes received.

        ``Done`` does not mean the file is whole: the caller compares the length with the size on the card. ``stop`` true: a
        ``stopped`` fault, both connections closed. A refused ``REST`` or ``RETR`` is an ``error`` fault. ``sink`` raising
        ``OSError``: a ``local`` fault.
        """
        if stop():
            return self._die(Fault(STOPPED, "stopped; the connection to ftpd was closed"))
        opened = self._transfer("RETR", path, rest=start)
        if isinstance(opened, Fault):
            return opened
        data = opened.value
        received = 0
        try:
            while True:
                if stop():
                    return self._die(Fault(STOPPED, "stopped; the connection to ftpd was closed"))
                chunk = self._recv(data)
                if not chunk:
                    break
                try:
                    sink(chunk)
                except OSError:
                    return self._die(Fault(LOCAL, "the bytes could not be written on the Mac"))
                received += len(chunk)
        except (OSError, EOFError) as exc:
            return self._failure("RETR", exc)
        return self._finish_transfer(data, "RETR", received)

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
                sock.settimeout(max(0.05, self._left(self._wait(WAIT_S))))
                sock.sendall(view[start:start + CHUNK])
        except (OSError, EOFError) as exc:
            return self._failure("STOR", exc)
        return self._finish_transfer(sock, "STOR", None)

    def store_from(self, path: str, source: Callable[[int], bytes], *, stop: Callable[[], bool]) -> Result[int]:
        """``STOR`` what ``source(CHUNK)`` gives until it gives nothing. The value is the bytes sent.

        As :meth:`store`, ``Done`` means only that ftpd said 226. ``stop`` true: a ``stopped`` fault, both connections closed,
        and the file on the card is cut short. ``source`` raising ``OSError``: a ``local`` fault.
        """
        if stop():
            return self._die(Fault(STOPPED, "stopped; the connection to ftpd was closed"))
        opened = self._transfer("STOR", path)
        if isinstance(opened, Fault):
            return opened
        sock = opened.value
        sent = 0
        try:
            while True:
                if stop():
                    return self._die(Fault(STOPPED, "stopped; the connection to ftpd was closed"))
                try:
                    piece = source(CHUNK)
                except OSError:
                    return self._die(Fault(LOCAL, "the file on the Mac could not be read"))
                if not piece:
                    break
                if self.remaining() <= 0:
                    return self._die(Fault("deadline", "the call ran out of time during STOR"))
                sock.settimeout(max(0.05, self._left(self._wait(WAIT_S))))
                sock.sendall(piece)
                sent += len(piece)
        except (OSError, EOFError) as exc:
            return self._failure("STOR", self._refusal_instead(exc))
        return self._finish_transfer(sock, "STOR", sent)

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
    def _transfer(self, verb: str, path: str, *, rest: int = 0) -> Result[socket.socket]:
        """``PASV``, the data connection (to the console's own address, whatever the answer names), then the verb. A fault of the control
        connection is ``lost`` or its ftpd error; only a data connection that cannot be made is ``data_port`` (FTPFIX m12).
        ``rest``: ``REST`` goes directly before the verb, because any other command resets ftpd's position."""
        assert verb in VERBS, verb
        if (fault := self._check()) is not None:
            return fault
        self._arm(self._wait(WAIT_S))
        try:
            _, port = ftplib.parse227(self._ftp.sendcmd("PASV"))
        except (ftplib.Error, OSError, EOFError, ValueError, UnicodeError) as exc:
            return self._failure("PASV", exc)
        try:
            conn = socket.create_connection((self._ftp.host, port), timeout=max(0.05, self._left(WAIT_S)))
        except (TimeoutError, OSError):
            return self._die(Fault("data_port", "the data connection to ftpd could not be made (is its data port blocked?)"))
        self._data = conn
        if rest:
            self._arm(self._wait(WAIT_S))
            try:
                reply = self._ftp.sendcmd(f"REST {rest}")
                if not reply.startswith("350"):
                    raise ftplib.error_reply(reply)
            except (ftplib.Error, OSError, EOFError, ValueError, UnicodeError) as exc:
                return self._failure("REST", exc)
        self._arm(self._wait(WAIT_S))
        try:
            reply = self._ftp.sendcmd(f"{verb} {path}")
            if not reply.startswith("1"):
                raise ftplib.error_reply(reply)
        except (ftplib.Error, OSError, EOFError, ValueError, UnicodeError) as exc:
            return self._failure(verb, exc)
        return Done(conn)

    def _recv(self, sock: socket.socket) -> bytes:
        if self.remaining() <= 0:
            raise TimeoutError("deadline")
        sock.settimeout(max(0.05, self._left(self._wait(WAIT_S))))
        return sock.recv(CHUNK)

    def _finish_transfer(self, sock: socket.socket, verb: str, value: T) -> Result[T]:
        try:
            sock.close()
        except OSError:
            pass
        self._data = None
        self._arm(self._wait(WAIT_S))
        try:
            self._ftp.voidresp()
        except (ftplib.Error, OSError, EOFError, UnicodeError) as exc:
            return self._failure(verb, exc, sent_change=verb == "STOR")
        return Done(value)


def _unreadable(line: str) -> bool:
    """True for a listing line that is not blank, not the folder's own ``cdir`` / ``pdir`` line and was not read as an entry."""
    if not line.strip():
        return False
    facts_text = line.partition(" ")[0]
    kinds = {item.partition("=")[2].lower() for item in facts_text.split(";") if item.partition("=")[0].lower() == "type"}
    return not kinds & {"cdir", "pdir"}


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
    return Entry(name, kind == "dir", int(size) if size is not None and size.isdigit() else None, facts.get("modify"))
