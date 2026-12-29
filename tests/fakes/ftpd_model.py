"""A loopback model of the ftpd homebrew FTP server (mtheall/ftpd, commit 8cd5e109), written from `FTP-PLAN.md` section 2.

Real sockets on 127.0.0.1, ONE thread for every client (like ftpd's own loop), a dict as the card. Default behaviour:

- the banner is ``220 Hello!``; ``FEAT`` lists ``MLST``; no login unless ``login`` is set (a wrong one answers 430);
- ``STOR`` empties the target when it opens it, before it checks that a data connection exists: a ``STOR`` answered 503
  has already cut the file; ``226`` follows any orderly end of data, so it proves nothing;
- ``RNTO`` onto an existing file deletes it first (and removes an existing empty folder);
- ``MLST`` / ``MLSD`` give type and size; ``MLSD`` starts with the folder's own ``Type=cdir`` line; the ``MLST`` fact line
  starts with a space; ``SIZE`` is 504 in text mode and ``550 Not a file`` for a folder;
- a missing name answers ``550`` to ``MLST`` / ``SIZE`` but ``450`` to ``RNFR`` / ``RETR``; a ``STOR`` that cannot open its
  file is 450 too; ``RMD`` of a folder that is not empty and ``MKD`` of an existing name give ``550 <line number> <text>``;
- a command sent during a transfer gets ``503`` and the connection is closed;
- after a lost control connection the transfer goes on (an old session lives on and may write its tail late).

Switches (all keyword arguments):

``silent``                the listener accepts and never says a word (FBI's Receive screen); ``bytes_received`` counts what it was sent
``login=(user, password)`` required; anything else answers ``login_code`` (default 430)
``cut_at=(verb, when[, match])`` once: ``when`` is ``"before"`` (control closed, nothing done), ``"after"`` (done, no reply,
                          control closed) or ``"data"`` (a ``STOR``: control closed after ``cut_bytes`` arrived and the file
                          saved short, the rest held until :meth:`release_tail`; a ``RETR`` or ``MLSD``: half the bytes, then an orderly
                          close and ``226``; or ``"drop"`` for a ``RETR``: half the bytes, then the control connection is reset too).
                          ``match`` is a substring or a predicate of the argument
``rest``                  how ``REST`` behaves: ``"8cd5e109"`` (default), ``"v321"`` (the default with ``v321``; an offset above
                          2 GiB says 350 and the ``RETR`` then 450), ``"off"`` (502), ``"350_then_450"``. In every mode any other
                          command after ``REST`` resets the position
``swap_on_connect``       ``{n: {path: bytes}}``: those files hold other bytes from the n-th connection on
``fail_at=[(verb, code[, match])]`` each answers ``<code> <text>`` once, with no effect
``full_at=n``             the card takes n bytes of a ``STOR``: the file is left that long and the answer is 426
                          "No space left on device"
``stor_replies=(...)``    what each ``STOR`` in turn ends with instead of "226 OK" (None keeps it)
``lose_tail``             a ``STOR`` ends with ``226`` but its last 256 KiB (or all of a smaller file) never reaches the file
``refuse_reconnect``      the second and every later connection is closed on accept
``late_command=(verb, delay_s[, match])`` once: the command is received, answered with nothing, and takes effect ``delay_s`` later
``on_command(verb, arg)`` called for every command line before its verb runs (and before any switch looks at it), on the server's thread, so a test
                          can change ``files`` between two steps (a stranger's file appearing); it may be set after construction
``v321``                  release 3.2.1: ``MKD`` answers 250, ``SIZE`` has no 504 in text mode

A listing has no limit of names. :class:`FtpdProcess` runs the fake in a process of its own (for a test that measures the client's memory).

Where the fake had to guess (ftpd's source gives only the number): the text of ``DELE`` on a missing name, the exact ``MLST``
layout, the line numbers in ``550`` answers, ``RNTO`` onto a non-empty folder,
and a ``REST`` offset past the end of the file (an empty transfer). Each is marked ``guess`` below.
"""

from __future__ import annotations

import hashlib
import multiprocessing
import random
import selectors
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from multiprocessing.connection import Connection

BANNER = "220 Hello!"
TAIL_BYTES = 256 * 1024
REST_V321_MAX = 2**31 - 1  # v3.2.1 seeks with a signed 32-bit number
REST_MODES = ("v321", "8cd5e109", "off", "350_then_450")
FAKE_MTIME = "20261229120000"  # every file's ``Modify`` fact unless a test sets ``mtimes[path]``
PATH_VERBS = frozenset({"MLST", "MLSD", "SIZE", "RETR", "STOR", "MKD", "RMD", "DELE", "RNFR", "RNTO"})

Match = str | Callable[[str], bool] | None


def _matches(match: Match, arg: str) -> bool:
    if match is None:
        return True
    return match(arg) if callable(match) else match in arg


@dataclass
class _Rule:
    verb: str
    when: str | int | float
    match: Match = None
    used: bool = False


@dataclass
class _Xfer:
    kind: str  # "retr" | "stor" | "list"
    path: str
    payload: bytes = b""
    out: bytearray = field(default_factory=bytearray)
    received: bytearray = field(default_factory=bytearray)
    cut: bool = False  # the control connection was cut mid-STOR: the tail is held
    done_sent: bool = False


class _Session:
    def __init__(self, server: ModelFtpd, ctl: socket.socket) -> None:
        self.server = server
        self.ctl: socket.socket | None = ctl
        self.rbuf = b""
        self.wbuf = bytearray()
        self.authed = server.login is None
        self.user: str | None = None
        self.rnfr: str | None = None
        self.text_mode = False
        self.pasv: socket.socket | None = None
        self.data: socket.socket | None = None
        self.xfer: _Xfer | None = None
        self.close_after_flush = False
        self.rest = 0  # the position REST set; only the very next command may use it
        self.restart = 0  # that position, as the command being run sees it

    # --- output -----------------------------------------------------------------------------------------------------
    def reply(self, text: str) -> None:
        if self.ctl is None:
            return
        self.wbuf += (text + "\r\n").encode("utf-8", "surrogateescape")

    def flush(self) -> None:
        if self.ctl is not None and self.wbuf:
            try:
                sent = self.ctl.send(self.wbuf)
                del self.wbuf[:sent]
            except BlockingIOError:
                pass
            except OSError:
                self.drop_ctl()
        if self.data is not None and self.xfer is not None and self.xfer.out:
            try:
                sent = self.data.send(self.xfer.out)
                del self.xfer.out[:sent]
            except BlockingIOError:
                pass
            except OSError:
                self.end_data(orderly=False)
                return
        if self.xfer is not None and self.data is not None and self.xfer.kind in ("retr", "list") and not self.xfer.out:
            self.finish_send()
        if self.close_after_flush and not self.wbuf:
            self.drop_ctl()

    def finish_send(self) -> None:
        xfer = self.xfer
        assert xfer is not None
        self.close_data()
        self.close_pasv()
        self.xfer = None
        if xfer.cut:
            self.drop_ctl()
            return
        self.reply("226 OK")

    # --- teardown ---------------------------------------------------------------------------------------------------
    def drop_ctl(self, hard: bool = True) -> None:
        if self.ctl is None:
            return
        self.server.unregister(self.ctl)
        if hard:
            self.server.reset(self.ctl)
        else:
            self.ctl.close()
        self.ctl = None
        self.wbuf.clear()
        # fact 17: a running transfer goes on after the control connection ends
        if self.xfer is None:
            self.close_data()
            self.close_pasv()

    def close_pasv(self) -> None:
        if self.pasv is not None:
            self.server.unregister(self.pasv)
            self.pasv.close()
            self.pasv = None

    def close_data(self) -> None:
        if self.data is not None:
            self.server.unregister(self.data)
            self.data.close()
            self.data = None

    def end_data(self, orderly: bool) -> None:
        """The data connection ended (peer closed it, or it broke). Finish a STOR the way ftpd does."""
        xfer = self.xfer
        self.close_data()
        self.close_pasv()
        self.xfer = None
        if xfer is None:
            return
        if xfer.kind == "stor":
            self.server.finish_store(xfer, hold=xfer.cut)
            said = self.server.stor_replies.pop(0) if self.server.stor_replies else None
            if self.ctl is not None and orderly:
                self.reply(said or "226 OK")
            elif self.ctl is not None:  # ftpd's words: the card's (strerror) when it is full, else the link's
                full = self.server.full_at is not None and len(xfer.received) >= self.server.full_at
                self.reply(said or ("426 No space left on device" if full else "426 Connection broken during transfer"))

    # --- input ------------------------------------------------------------------------------------------------------
    def on_ctl(self) -> None:
        assert self.ctl is not None
        try:
            chunk = self.ctl.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.drop_ctl(hard=False)
            return
        self.server.bytes_received += len(chunk)
        self.rbuf += chunk
        while self.ctl is not None and b"\n" in self.rbuf:
            raw, _, self.rbuf = self.rbuf.partition(b"\n")
            self.command(raw.decode("utf-8", "surrogateescape").strip())

    def on_pasv(self) -> None:
        assert self.pasv is not None
        try:
            conn, _ = self.pasv.accept()
        except BlockingIOError:
            return
        conn.setblocking(False)
        self.close_data()
        self.data = conn
        self.server.register(conn, self.on_data_event)
        if self.xfer is not None:
            self.start_xfer()

    def on_data_event(self) -> None:
        if self.data is None or self.xfer is None or self.xfer.kind != "stor":
            return
        try:
            chunk = self.data.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.end_data(orderly=True)
            return
        self.xfer.received += chunk
        if self.server.full_at is not None and len(self.xfer.received) >= self.server.full_at:
            del self.xfer.received[self.server.full_at:]
            self.end_data(orderly=False)
            return
        cut = self.server.cut_bytes
        if self.server.take_rule(self.server.cut_rule, "STOR", self.xfer.path, "data") and len(self.xfer.received) >= cut:
            self.cut_store(cut)

    def cut_store(self, cut: int) -> None:
        """Control connection lost mid-STOR: the file is saved short; the rest of the data is held for later."""
        xfer = self.xfer
        assert xfer is not None
        self.server.cut_rule.used = True
        xfer.cut = True
        self.server.files[xfer.path] = bytes(xfer.received[:cut])
        self.drop_ctl()

    # --- commands ---------------------------------------------------------------------------------------------------
    def command(self, line: str) -> None:
        server = self.server
        verb, _, arg = line.partition(" ")
        verb = verb.upper()
        server.commands.append(line)
        server.verbs.append(verb)
        if server.on_command is not None:
            server.on_command(verb, arg)
        if self.xfer is not None:  # fact 7
            if self.xfer.kind == "stor":
                saved = self.ctl
                self.ctl = None  # the aborted transfer says nothing more
                self.end_data(orderly=False)
                self.ctl = saved
            else:
                self.xfer = None
                self.close_data()
            self.reply("503 Bad sequence of commands")
            self.close_after_flush = True
            return
        late = server.late_rule
        if late is not None and not late.used and late.verb == verb and _matches(late.match, arg):
            late.used = True
            delay = float(late.when)
            server.timers.append((time.monotonic() + delay, lambda v=verb, a=arg: self.execute_silently(v, a)))
            return
        cut = server.cut_rule
        if cut is not None and not cut.used and cut.verb == verb and cut.when in ("before", "after") and _matches(cut.match, arg):
            cut.used = True
            if cut.when == "before":
                self.drop_ctl()
                return
            self.execute(verb, arg)
            self.wbuf.clear()
            self.drop_ctl()
            return
        for rule in server.fail_rules:
            if not rule.used and rule.verb == verb and _matches(rule.match, arg):
                rule.used = True
                self.reply(f"{rule.when} {server.error_text(int(rule.when))}")
                return
        self.execute(verb, arg)

    def execute_silently(self, verb: str, arg: str) -> None:
        """A late command: it takes effect, and nobody is told."""
        self.execute(verb, arg)
        self.wbuf.clear()

    def execute(self, verb: str, arg: str) -> None:
        server = self.server
        if not self.authed and verb not in ("USER", "PASS", "QUIT", "FEAT"):
            self.reply("530 Not logged in")
            return
        handler = getattr(self, "do_" + verb.lower(), None)
        if handler is None:
            self.reply("502 Command not implemented")
            return
        self.restart, self.rest = self.rest, 0
        with server.lock:
            handler(arg)

    def do_user(self, arg: str) -> None:
        if self.server.login is None:
            self.reply("230 OK")
            return
        self.user = arg
        self.reply("331 Need password")

    def do_pass(self, arg: str) -> None:
        if self.server.login is not None and (self.user, arg) == self.server.login:
            self.authed = True
            self.reply("230 OK")
        else:
            self.reply(f"{self.server.login_code} Invalid username or password")

    def do_quit(self, arg: str) -> None:
        self.reply("221 Goodbye")
        self.close_after_flush = True

    def do_feat(self, arg: str) -> None:
        self.reply("211-Features\r\n MLST Type*;Size*;Modify*;\r\n UTF8\r\n211 End")

    def do_type(self, arg: str) -> None:
        self.text_mode = arg.strip().upper().startswith("A")
        self.reply("200 OK")

    def do_opts(self, arg: str) -> None:
        self.reply(f"200 {arg}")

    def do_site(self, arg: str) -> None:  # fact 2: SITE changes user, password and port; the fake only accepts it
        self.reply("200 OK")

    def do_rest(self, arg: str) -> None:
        if self.server.rest == "off":
            self.reply("502 Command not implemented")
        elif not arg.strip().isdigit():
            self.reply("504 Invalid argument")
        else:
            self.rest = int(arg)
            self.reply("350 OK")

    def do_pasv(self, arg: str) -> None:
        self.close_pasv()
        listener = socket.create_server(("127.0.0.1", 0), backlog=4)
        listener.setblocking(False)
        self.pasv = listener
        self.server.register(listener, self.on_pasv)
        port = listener.getsockname()[1]
        self.reply(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})")

    def do_mlst(self, arg: str) -> None:
        path = self.server.norm(arg or "/")
        kind = self.server.kind_of(path)
        if kind is None:
            self.reply("550 No such file or directory")
            return
        self.reply(f"250-Listing\r\n {self.server.facts(path, kind)} {path}\r\n250 End")  # guess: layout

    def do_size(self, arg: str) -> None:
        if self.text_mode and not self.server.v321:
            self.reply("504 SIZE not allowed in ASCII mode")
            return
        path = self.server.norm(arg)
        kind = self.server.kind_of(path)
        if kind is None:
            self.reply("550 No such file or directory")
        elif kind == "dir":
            self.reply("550 Not a file")
        else:
            self.reply(f"213 {len(self.server.files[path])}")

    def do_mlsd(self, arg: str) -> None:
        path = self.server.norm(arg or "/")
        if self.server.kind_of(path) != "dir":
            self.reply("550 Not a directory")
            return
        if self.pasv is None:
            self.reply("503 Bad sequence of commands")
            return
        lines = [f"Type=cdir; {path}"]
        for name in self.server.children(path):
            full = path.rstrip("/") + "/" + name
            lines.append(f"{self.server.facts(full, self.server.kind_of(full) or 'file')} {name}")
        payload = ("".join(line + "\r\n" for line in lines)).encode("utf-8", "surrogateescape")
        cut = self.server.cut_rule
        if cut is not None and not cut.used and cut.verb == "MLSD" and cut.when == "data" and _matches(cut.match, arg):
            cut.used = True
            payload = payload[: len(payload) // 2]  # half the bytes, then an orderly close and 226, as RETR has
        self.xfer = _Xfer("list", path, payload=payload)
        self.reply("150 Ready")
        if self.data is not None:
            self.start_xfer()

    def do_retr(self, arg: str) -> None:
        path = self.server.norm(arg)
        if self.server.kind_of(path) != "file":
            self.reply("450 No such file or directory")
            return
        if self.pasv is None:
            self.reply("503 Bad sequence of commands")
            return
        mode = self.server.rest
        if self.restart and (mode == "350_then_450" or (mode == "v321" and self.restart > REST_V321_MAX)):
            self.reply("450 Failed to seek")
            return
        payload = self.server.files[path][self.restart :]
        dropped = False
        cut = self.server.cut_rule
        if cut is not None and not cut.used and cut.verb == "RETR" and cut.when in ("data", "drop") and _matches(cut.match, arg):
            cut.used = True
            payload = payload[: len(payload) // 2]
            dropped = cut.when == "drop"
        self.xfer = _Xfer("retr", path, payload=payload, cut=dropped)
        self.reply("150 Ready")
        if self.data is not None:
            self.start_xfer()

    def do_stor(self, arg: str) -> None:
        path = self.server.norm(arg)
        parent = path.rsplit("/", 1)[0] or "/"
        if self.server.kind_of(parent) != "dir" or self.server.kind_of(path) == "dir":
            self.reply("450 Failed to open file")
            return
        self.server.files[path] = b""  # fact 9: emptied at open, before the data connection is checked
        if self.pasv is None:
            self.reply("503 Bad sequence of commands")
            return
        self.xfer = _Xfer("stor", path)
        self.reply("150 Ready")
        if self.data is not None:
            self.start_xfer()

    def do_mkd(self, arg: str) -> None:
        server = self.server
        path = server.norm(arg)
        parent = path.rsplit("/", 1)[0] or "/"
        if server.kind_of(path) is not None:
            self.reply(f"550 {server.line_number()} File exists")  # guess: line number
        elif server.kind_of(parent) != "dir":
            self.reply("550 No such file or directory")
        else:
            server.dirs.add(path)
            self.reply(f"250 {path}" if server.v321 else f'257 "{path}" created')

    def do_rmd(self, arg: str) -> None:
        server = self.server
        path = server.norm(arg)
        if server.kind_of(path) != "dir":
            self.reply("550 No such file or directory")
        elif server.children(path):
            self.reply(f"550 {server.line_number()} Directory not empty")  # fact 16
        else:
            server.dirs.discard(path)
            self.reply("250 OK")

    def do_dele(self, arg: str) -> None:
        server = self.server
        path = server.norm(arg)
        if server.kind_of(path) == "file":
            del server.files[path]
            self.reply("250 OK")
        else:
            self.reply("550 No such file or directory")  # guess: text

    def do_rnfr(self, arg: str) -> None:
        path = self.server.norm(arg)
        if self.server.kind_of(path) is None:
            self.reply("450 No such file or directory")
            return
        self.rnfr = path
        self.reply("350 Ready")

    def do_rnto(self, arg: str) -> None:
        server = self.server
        source, self.rnfr = self.rnfr, None
        if source is None:
            self.reply("503 Bad sequence of commands")
            return
        target = server.norm(arg)
        parent = target.rsplit("/", 1)[0] or "/"
        if server.kind_of(parent) != "dir" or server.kind_of(source) is None:
            self.reply("550 No such file or directory")
            return
        existing = server.kind_of(target)
        if existing == "dir" and server.children(target):
            self.reply(f"550 {server.line_number()} Directory not empty")  # guess
            return
        if existing == "file":  # fact 8: delete, then rename
            del server.files[target]
        elif existing == "dir":
            server.dirs.discard(target)
        server.move(source, target)
        self.reply("250 OK")

    # --- transfers --------------------------------------------------------------------------------------------------
    def start_xfer(self) -> None:
        xfer = self.xfer
        assert xfer is not None
        if xfer.kind in ("retr", "list"):
            xfer.out += xfer.payload


class ModelFtpd:
    """The server. Use as a context manager or call :meth:`close`; ``port`` is the listening port on 127.0.0.1."""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        dirs: set[str] | None = None,
        *,
        silent: bool = False,
        login: tuple[str, str] | None = None,
        login_code: int = 430,
        cut_at: tuple | None = None,
        cut_bytes: int = 100_000,
        fail_at: list[tuple] | tuple = (),
        lose_tail: bool = False,
        refuse_reconnect: bool = False,
        late_command: tuple | None = None,
        v321: bool = False,
        on_command: Callable[[str, str], None] | None = None,
        rest: str | None = None,
        swap_on_connect: dict[int, dict[str, bytes]] | None = None,
        full_at: int | None = None,
        stor_replies: tuple[str | None, ...] = (),
    ) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.mtimes: dict[str, str] = {}  # path -> ``Modify`` fact, for a test that changes a file without changing its size
        self.dirs: set[str] = {"/", *(dirs or set())}
        for path in self.files:  # every parent of a given file exists
            parent = path.rsplit("/", 1)[0]
            while parent:
                self.dirs.add(parent)
                parent = parent.rsplit("/", 1)[0]
        self.silent = silent
        self.login = login
        self.login_code = login_code
        self.cut_rule = _Rule(*cut_at) if cut_at else None
        self.cut_bytes = cut_bytes
        self.fail_rules = [_Rule(*rule) for rule in fail_at]
        self.lose_tail = lose_tail
        self.full_at = full_at
        self.stor_replies = list(stor_replies)  # what each STOR in turn ends with instead of "226 OK"; None keeps it
        self.refuse_reconnect = refuse_reconnect
        self.late_rule = _Rule(*late_command) if late_command else None
        self.v321 = v321
        self.rest = rest or ("v321" if v321 else "8cd5e109")
        assert self.rest in REST_MODES, self.rest
        self.swap_on_connect = swap_on_connect or {}
        self.on_command = on_command
        self.commands: list[str] = []  # every command line, with its argument
        self.verbs: list[str] = []
        self.connections = 0
        self.bytes_received = 0
        self.timers: list[tuple[float, Callable[[], None]]] = []
        self.held_tails: list[_Xfer] = []
        self.lock = threading.RLock()
        self._line = 100
        self._sessions: list[_Session] = []
        self._handlers: dict[socket.socket, Callable[[], None]] = {}
        self._selector = selectors.DefaultSelector()
        self._stop = threading.Event()
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=16)
        self.listener.setblocking(False)
        self.port: int = self.listener.getsockname()[1]
        self.register(self.listener, self._accept)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # --- test API ---------------------------------------------------------------------------------------------------
    def __enter__(self) -> ModelFtpd:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        for session in list(self._sessions):
            session.xfer = None
            session.drop_ctl()
            session.close_data()
            session.close_pasv()
        self.listener.close()
        self._selector.close()

    def path_commands(self) -> list[str]:
        """The commands received that name a path (fence rows assert this list is empty)."""
        return [line for line in self.commands if line.partition(" ")[0].upper() in PATH_VERBS and line.partition(" ")[2]]

    def release_tail(self) -> None:
        """The old session writes the rest of its data now (fact 17)."""
        with self.lock:
            for xfer in self.held_tails:
                self.files[xfer.path] = self._saved(bytes(xfer.received))
            self.held_tails.clear()

    # --- card helpers (called under the lock) -------------------------------------------------------------------------
    @staticmethod
    def norm(arg: str) -> str:
        parts = [part for part in arg.strip().split("/") if part not in ("", ".")]
        return "/" + "/".join(parts)

    def kind_of(self, path: str) -> str | None:
        if path in self.files:
            return "file"
        return "dir" if path in self.dirs else None

    def children(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        names = {
            full[len(prefix):].split("/", 1)[0]
            for full in (*self.files, *self.dirs)
            if full != path and full.startswith(prefix)
        }  # fmt: skip
        return sorted(names)

    def facts(self, path: str, kind: str) -> str:
        if kind == "dir":
            return "Type=dir;"
        return f"Type=file;Size={len(self.files[path])};Modify={self.mtimes.get(path, FAKE_MTIME)};"

    def move(self, source: str, target: str) -> None:
        if source in self.files:
            self.files[target] = self.files.pop(source)
            return
        prefix = source + "/"
        for path in [p for p in self.files if p.startswith(prefix)]:
            self.files[target + path[len(source):]] = self.files.pop(path)
        for path in [d for d in self.dirs if d == source or d.startswith(prefix)]:
            self.dirs.discard(path)
            self.dirs.add(target + path[len(source):])

    def line_number(self) -> int:
        self._line += 1
        return self._line

    @staticmethod
    def error_text(code: int) -> str:
        return "No such file or directory" if code in (450, 550) else "Error"

    def take_rule(self, rule: _Rule | None, verb: str, arg: str, when: str) -> bool:
        return rule is not None and not rule.used and rule.verb == verb and rule.when == when and _matches(rule.match, arg)

    def _saved(self, data: bytes) -> bytes:
        return data[: len(data) - min(len(data), TAIL_BYTES)] if self.lose_tail else data

    def finish_store(self, xfer: _Xfer, *, hold: bool) -> None:
        with self.lock:
            if hold:
                self.held_tails.append(xfer)
            else:
                self.files[xfer.path] = self._saved(bytes(xfer.received))

    # --- the loop ---------------------------------------------------------------------------------------------------
    def register(self, sock: socket.socket, handler: Callable[[], None]) -> None:
        self._handlers[sock] = handler
        self._selector.register(sock, selectors.EVENT_READ)

    def unregister(self, sock: socket.socket) -> None:
        self._handlers.pop(sock, None)
        try:
            self._selector.unregister(sock)
        except (KeyError, ValueError):
            pass

    @staticmethod
    def reset(sock: socket.socket) -> None:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        except OSError:
            pass
        sock.close()

    def _accept(self) -> None:
        try:
            conn, _ = self.listener.accept()
        except (BlockingIOError, OSError):
            return
        self.connections += 1
        with self.lock:
            self.files.update(self.swap_on_connect.get(self.connections, {}))
        if self.refuse_reconnect and self.connections > 1:
            self.reset(conn)
            return
        conn.setblocking(False)
        if self.silent:
            session = _Session(self, conn)
            session.authed = True
            self._sessions.append(session)
            self.register(conn, lambda s=session: self._swallow(s))
            return
        session = _Session(self, conn)
        self._sessions.append(session)
        self.register(conn, session.on_ctl)
        session.reply(BANNER)

    def _swallow(self, session: _Session) -> None:
        assert session.ctl is not None
        try:
            chunk = session.ctl.recv(65536)
        except (BlockingIOError, OSError):
            return
        if not chunk:
            session.drop_ctl(hard=False)
            return
        self.bytes_received += len(chunk)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                events = self._selector.select(0.01)
            except (OSError, ValueError):
                return
            for key, _ in events:
                handler = self._handlers.get(key.fileobj)  # type: ignore[arg-type]
                if handler is not None:
                    handler()
            now = time.monotonic()
            due = [item for item in self.timers if item[0] <= now]
            self.timers = [item for item in self.timers if item[0] > now]
            for _, action in due:
                action()
            for session in list(self._sessions):
                session.flush()
            self._sessions = [s for s in self._sessions if s.ctl is not None or s.xfer is not None or s.wbuf]


# --- the fake in its own process ------------------------------------------------------------------------------------------
def made_bytes(seed: int, size: int) -> bytes:
    """``size`` bytes that any process makes the same from ``seed``."""
    return random.Random(seed).randbytes(size)


def _serve(pipe: Connection, made: dict[str, tuple[int, int]], dirs: set[str]) -> None:
    with ModelFtpd({path: made_bytes(*spec) for path, spec in made.items()}, dirs) as fake:
        pipe.send(fake.port)
        while (path := pipe.recv()) is not None:  # a path: answer the SHA-256 of that file (None when absent)
            with fake.lock:
                data = fake.files.get(path)
            pipe.send(None if data is None else hashlib.sha256(data).hexdigest())


class FtpdProcess:
    """The fake in a spawned process. ``made`` is ``{path: (seed, size)}``; ``port`` and :meth:`sha256` are all a test gets."""

    def __init__(self, made: dict[str, tuple[int, int]], dirs: set[str] | None = None) -> None:
        context = multiprocessing.get_context("spawn")
        self._pipe, child = context.Pipe()
        self._process = context.Process(target=_serve, args=(child, made, dirs or set()), daemon=True)
        self._process.start()
        child.close()
        assert self._pipe.poll(60), "the fake ftpd process did not start"
        self.port: int = self._pipe.recv()

    def sha256(self, path: str) -> str | None:
        self._pipe.send(path)
        assert self._pipe.poll(60), "the fake ftpd process does not answer"
        return self._pipe.recv()

    def __enter__(self) -> FtpdProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        self._pipe.send(None)
        self._process.join(10)
        if self._process.is_alive():  # only the process this object started
            self._process.terminate()
